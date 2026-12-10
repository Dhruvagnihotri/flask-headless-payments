"""
flask_headless_payments.routes.payments
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Payment API routes.
"""

import hashlib
import logging
import os
import time
from typing import Iterable, Optional
from urllib.parse import urlparse

import stripe
from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity

from flask_headless_payments.stripe_compat import (
    LIVE_SUBSCRIPTION_STATUSES,
    as_plain,
    metadata_user_id,
    object_id,
)

logger = logging.getLogger(__name__)

#: Window used to dedupe double-clicks on state-changing actions. Stripe
#: replays an idempotency key's cached response for 24h, so a key that is
#: stable for a whole day turns "cancel, reactivate in the portal, cancel
#: again" into a silent no-op on the second cancel. Bucketing the key keeps
#: double-click protection without that trap.
_IDEMPOTENCY_WINDOW_SECONDS = 600

_VALID_INTERVALS = ('month', 'year')


def _build_idempotency_key(action: str, user_id, *parts, window: Optional[int] = None) -> str:
    """
    Deterministic Stripe idempotency key for state-changing user actions.

    ``window`` (seconds) adds a time bucket so the same logical action can be
    repeated later on purpose.
    """
    bucket = [str(int(time.time() // window))] if window else []
    raw = '|'.join([action, str(user_id), *(str(p) for p in parts), *bucket])
    digest = hashlib.sha256(raw.encode()).hexdigest()[:32]
    return f"paymentsvc_{action}_{digest}"


def _as_bool(value, default=True) -> bool:
    """Parse a JSON boolean that clients sometimes send as a string."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in ('false', '0', 'no', 'off', '')
    return default


def _origin(url) -> Optional[str]:
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def _as_list(value) -> list:
    if not value:
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(',') if v.strip()]
    if isinstance(value, (list, tuple, set)):
        return [v for v in value if isinstance(v, str)]
    return []


def allowed_redirect_origins(config) -> set:
    """Origins the client may send as success/cancel/return URLs.

    ``PAYMENTSVC_ALLOWED_REDIRECT_ORIGINS`` when set; otherwise derived from
    the configured default URLs, explicit (non wildcard) CORS origins, and
    flask-headless-auth's redirect allowlists, so existing apps need no new
    config.
    """
    explicit = _as_list(config.get('PAYMENTSVC_ALLOWED_REDIRECT_ORIGINS'))
    sources: Iterable = explicit or [
        config.get('PAYMENTSVC_SUCCESS_URL'),
        config.get('PAYMENTSVC_CANCEL_URL'),
        config.get('PAYMENTSVC_RETURN_URL'),
        config.get('FRONTEND_URL'),
        *_as_list(config.get('PAYMENTSVC_CORS_ORIGINS')),
        *_as_list(config.get('AUTHSVC_CORS_ORIGINS')),
        *_as_list(config.get('AUTHSVC_ALLOWED_REDIRECT_URLS')),
        *_as_list(config.get('AUTHSVC_ALLOWED_REDIRECT_ORIGINS')),
    ]
    return {o for o in (_origin(s) for s in sources) if o}


def safe_redirect_url(url, config) -> Optional[str]:
    """Return ``url`` if its origin is allowed, else None (caller uses the default).

    Stripe sends the customer to these URLs after Checkout or the portal, so
    an unchecked value is an open redirect on a trusted payment flow.
    """
    if url in (None, ''):
        return None
    origin = _origin(url)
    if origin and origin in allowed_redirect_origins(config):
        return url.strip()
    logger.warning(f"Dropped disallowed redirect URL (origin {origin!r}); using configured default")
    return None


def _stripe_error_response(e):
    """JSON response for a Stripe error without leaking internal details.

    Card errors carry a customer-safe ``user_message``. Connectivity, rate
    limit and circuit-open errors are a provider outage (503, retryable),
    not a bad request.
    """
    if isinstance(e, (stripe.error.APIConnectionError, stripe.error.RateLimitError, stripe.error.APIError)):
        return jsonify({'error': 'Payment provider temporarily unavailable', 'retryable': True}), 503
    if isinstance(e, stripe.error.CardError):
        return jsonify({'error': getattr(e, 'user_message', None) or 'Your card was declined'}), 402
    return jsonify({'error': getattr(e, 'user_message', None) or 'Payment provider error'}), 400


def create_payment_blueprint(
    user_model,
    customer_model,
    payment_model,
    webhook_event_model,
    subscription_manager,
    checkout_manager,
    webhook_manager,
    plan_manager,
    config,
    blueprint_name='paymentsvc',
    webhook_secret=None,
    trial_days_resolver=None,
    checkout_guard=None,
):
    """
    Create payment blueprint with all routes.

    Args:
        trial_days_resolver: optional ``fn(user, plan_name, billing_interval,
            default_days) -> Optional[int]`` returning the trial length for a
            checkout (``0`` or ``None`` means no trial). Use it for
            eligibility rules such as "one trial per account".
        checkout_guard: optional ``fn(user, plan_name, billing_interval)``
            called before any Stripe call on ``/checkout`` and ``/upgrade``.
            Return ``None`` to continue or ``(body_dict, status_code)`` to
            reject (for example a blocked account).
    """

    bp = Blueprint(blueprint_name, __name__)

    # Configure Stripe
    stripe.api_key = config.get('STRIPE_API_KEY')

    def _db():
        from flask_headless_payments.extensions import get_db
        return get_db()

    def _rollback():
        try:
            _db().session.rollback()
        except Exception as e:  # pragma: no cover - defensive
            logger.error(f"Session rollback failed: {e}")

    def _current_user():
        """User for the JWT identity, which may be a primary key or an email."""
        identity = get_jwt_identity()
        if identity is None:
            return None
        if isinstance(identity, str) and '@' in identity:
            return user_model.query.filter_by(email=identity).first()
        return user_model.query.get(identity)

    def _json_body() -> dict:
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    def _has_live_subscription(user) -> bool:
        return bool(getattr(user, 'stripe_subscription_id', None)) and \
            getattr(user, 'plan_status', None) in LIVE_SUBSCRIPTION_STATUSES

    def _access_type(user) -> str:
        fn = getattr(user, 'access_type', None)
        if callable(fn):
            return fn()
        status = getattr(user, 'plan_status', None)
        if status == 'trialing':
            return 'trial'
        if status == 'active':
            if getattr(user, 'stripe_subscription_id', None):
                return 'subscription'
            return 'non_recurring' if (getattr(user, 'plan_name', None) or 'free') != 'free' else 'none'
        return 'none'

    def _resolve_trial_days(user, plan_name, interval, requested):
        """Server-owned trial length. Client input is ignored unless the app
        opts in with PAYMENTSVC_ALLOW_CLIENT_TRIAL_DAYS, and even then it can
        only shorten the server's value. Before 0.3.0 any signed-in user
        could POST {"trial_days": 730}."""
        plan_days = plan_manager.get_trial_days(plan_name)
        default_days = plan_days if plan_days is not None else config.get('PAYMENTSVC_DEFAULT_TRIAL_DAYS')
        try:
            days = int(default_days or 0)
        except (TypeError, ValueError):
            days = 0

        if trial_days_resolver is not None:
            resolved = trial_days_resolver(user, plan_name, interval, days)
            try:
                days = int(resolved or 0)
            except (TypeError, ValueError):
                logger.warning(f"trial_days_resolver returned {resolved!r}; using no trial")
                days = 0

        if requested is not None and config.get('PAYMENTSVC_ALLOW_CLIENT_TRIAL_DAYS'):
            try:
                days = min(days, max(0, int(requested)))
            except (TypeError, ValueError):
                pass
        elif requested is not None:
            logger.info(f"Ignoring client-supplied trial_days={requested!r} for user {user.id}")
        return max(0, days)

    def _run_checkout_guard(user, plan_name, interval):
        if checkout_guard is None:
            return None
        rejection = checkout_guard(user, plan_name, interval)
        if rejection is None:
            return None
        body, status = rejection
        return jsonify(body), status

    @bp.route('/plans', methods=['GET'])
    def get_plans():
        """Get all available plans."""
        try:
            plans = plan_manager.get_all_plans()
            return jsonify({'plans': plans}), 200
        except Exception as e:
            logger.error(f"Error getting plans: {e}")
            return jsonify({'error': 'Failed to retrieve plans'}), 500

    @bp.route('/subscription', methods=['GET'])
    @jwt_required()
    def get_subscription():
        """Get current user's subscription."""
        try:
            user = _current_user()
            if not user:
                return jsonify({'error': 'User not found'}), 404

            if not hasattr(user, 'to_subscription_dict'):
                return jsonify({'error': 'User model does not support subscriptions'}), 400

            return jsonify({'subscription': user.to_subscription_dict()}), 200

        except Exception as e:
            _rollback()
            logger.error(f"Error getting subscription: {e}")
            return jsonify({'error': 'Failed to retrieve subscription'}), 500

    @bp.route('/checkout', methods=['POST'])
    @jwt_required()
    def create_checkout():
        """Create a Stripe Checkout session.

        Body: ``{"plan": "pro", "billing_interval": "month"|"year",
        "success_url": ..., "cancel_url": ...}``. ``trial_days`` from the
        client is ignored by default (see _resolve_trial_days).
        """
        try:
            user = _current_user()
            if not user:
                return jsonify({'error': 'User not found'}), 404

            data = _json_body()
            plan_name = data.get('plan')
            if not plan_name or not isinstance(plan_name, str):
                return jsonify({'error': 'Plan name is required'}), 400
            if not plan_manager.plan_exists(plan_name):
                return jsonify({'error': 'Invalid plan'}), 400

            interval = data.get('billing_interval') or data.get('interval') or 'month'
            if interval not in _VALID_INTERVALS:
                return jsonify({'error': 'Invalid billing interval'}), 400

            price_id = plan_manager.get_price_id(plan_name, interval)
            if not price_id:
                return jsonify({'error': 'Plan has no price ID' if interval == 'month'
                                else f'Plan has no {interval}ly price'}), 400

            if config.get('PAYMENTSVC_BLOCK_DUPLICATE_SUBSCRIPTIONS', True) and _has_live_subscription(user):
                # A second Checkout would start a second, independently billed
                # subscription. Plan changes go through /upgrade or the portal.
                return jsonify({
                    'error': 'already_subscribed',
                    'message': 'You already have an active subscription. Change plans from billing settings.',
                    'plan': getattr(user, 'plan_name', None),
                    'plan_status': getattr(user, 'plan_status', None),
                }), 409

            guarded = _run_checkout_guard(user, plan_name, interval)
            if guarded is not None:
                return guarded

            trial_days = _resolve_trial_days(user, plan_name, interval, data.get('trial_days'))
            success_url = safe_redirect_url(data.get('success_url'), config)
            cancel_url = safe_redirect_url(data.get('cancel_url'), config)

            # Get or create Stripe customer. Per-user idempotency key, so a
            # double-click does not create two customers.
            customer_id = subscription_manager.get_or_create_customer(
                user_id=user.id,
                email=user.email,
                name=getattr(user, 'first_name', None),
                idempotency_key=_build_idempotency_key('customer', user.id, user.email),
            )
            if hasattr(user, 'stripe_customer_id') and user.stripe_customer_id != customer_id:
                user.stripe_customer_id = customer_id
                _db().session.commit()

            metadata = {'user_id': str(user.id), 'plan_name': plan_name, 'billing_interval': interval}

            # No Stripe idempotency key on the session itself: success/cancel
            # URLs differ per page and Stripe rejects a reused key with
            # different params. An extra unused session is harmless.
            def _create(cust_id):
                return checkout_manager.create_checkout_session(
                    customer_id=cust_id,
                    price_id=price_id,
                    trial_days=trial_days,
                    metadata=metadata,
                    success_url=success_url,
                    cancel_url=cancel_url,
                )

            try:
                session = _create(customer_id)
            except stripe.error.InvalidRequestError as e:
                # The stored customer id belongs to a different Stripe account
                # (key rotation / account switch). Self-heal once.
                if getattr(e, 'code', None) == 'resource_missing' and getattr(e, 'param', None) == 'customer':
                    logger.warning(f"Stale Stripe customer {customer_id} for user {user.id}; recreating")
                    customer_id = subscription_manager.recreate_stale_customer(
                        user_id=user.id, email=user.email, name=getattr(user, 'first_name', None),
                    )
                    session = _create(customer_id)
                else:
                    raise

            session = as_plain(session)
            return jsonify({'session_id': session.get('id'), 'url': session.get('url')}), 200

        except stripe.error.StripeError as e:
            _rollback()
            logger.error(f"Stripe error creating checkout: {e}")
            return _stripe_error_response(e)
        except Exception as e:
            _rollback()
            logger.exception(f"Error creating checkout: {e}")
            return jsonify({'error': 'Failed to create checkout session'}), 500

    @bp.route('/checkout/status', methods=['GET'])
    @jwt_required()
    def checkout_status():
        """
        Status of a checkout or subscription activation, for polling after
        the Stripe redirect.

        Returns:
            {
                "status": "none" | "pending" | "processing" | "active" | "trialing"
                          | "complete" | "open" | "expired" | <stripe status>,
                "plan": "free" | "pro" | ...,
                "plan_status": <raw>,
                "ready": bool,
                "message": str,
                "has_subscription": bool,   # live recurring subscription
                "access_type": "subscription" | "trial" | "non_recurring" | "past_due" | "none",
                "is_recurring": bool
            }
        """
        try:
            user = _current_user()
            if not user:
                return jsonify({'error': 'User not found'}), 404

            session_id = request.args.get('session_id')
            plan_status = getattr(user, 'plan_status', None)
            plan_name = getattr(user, 'plan_name', None) or 'free'
            access = _access_type(user)
            has_subscription = _has_live_subscription(user)

            status, ready, message = None, False, ''

            session = None
            if session_id:
                try:
                    session = as_plain(stripe.checkout.Session.retrieve(session_id))
                except stripe.error.StripeError as e:
                    logger.warning(f"Could not retrieve checkout session: {e}")
                    session = None
                    status, ready, message = 'pending', False, 'Verifying payment...'

            if session is not None:
                # Ownership: the session id is in the success URL, so anyone
                # who sees it could otherwise probe another user's payment.
                # Require a positive match on customer OR on our metadata.
                session_customer = object_id(session.get('customer'))
                user_customer = getattr(user, 'stripe_customer_id', None)
                session_uid = metadata_user_id(session)
                owns = (session_customer and user_customer and session_customer == user_customer) or \
                    (session_uid is not None and str(session_uid) == str(user.id))
                if not owns:
                    logger.warning(
                        f"Session ownership mismatch: user={user.id} customer={user_customer} "
                        f"session.customer={session_customer} session.user_id={session_uid}"
                    )
                    return jsonify({'error': 'Session does not belong to current user'}), 403

                session_status = session.get('status')
                session_sub = object_id(session.get('subscription'))
                if session_status != 'complete':
                    status, ready, message = session_status or 'pending', False, f"Checkout {session_status}"
                elif session.get('mode') == 'subscription' or session_sub:
                    if session_sub and getattr(user, 'stripe_subscription_id', None) == session_sub \
                            and plan_status in ('active', 'trialing') and plan_name != 'free':
                        status, ready = plan_status, True
                        message = f"Your {plan_name} subscription is active"
                    else:
                        status, ready, message = 'processing', False, 'Payment received, activating subscription...'
                else:
                    paid = session.get('payment_status') in ('paid', 'no_payment_required')
                    status = 'complete' if paid else 'processing'
                    ready = paid
                    message = 'Payment completed' if paid else 'Confirming payment...'

            elif status is None:
                if plan_status in ('active', 'trialing') and plan_name != 'free':
                    status, ready = plan_status, True
                    if access in ('subscription', 'trial') and has_subscription:
                        message = f"Your {plan_name} subscription is active"
                    elif access == 'trial':
                        message = f"Your {plan_name} trial is active"
                    else:
                        message = f"Your {plan_name} access is active"
                elif plan_status in ('active', 'trialing'):
                    # Status set but the app's callback has not assigned the plan yet.
                    status, ready, message = 'processing', False, 'Activating your subscription...'
                elif getattr(user, 'stripe_subscription_id', None) and plan_status:
                    status = plan_status
                    ready = plan_status not in ('incomplete', 'incomplete_expired', 'past_due')
                    message = f"Subscription status: {plan_status}"
                else:
                    status, ready, message = 'none', True, 'No active subscription'

            return jsonify({
                'status': status,
                'plan': plan_name,
                'plan_status': plan_status,
                'ready': ready,
                'message': message,
                'has_subscription': has_subscription,
                'access_type': access,
                'is_recurring': has_subscription,
            }), 200

        except Exception as e:
            _rollback()
            logger.exception(f"Error checking checkout status: {e}")
            return jsonify({'error': 'Failed to check status'}), 500

    @bp.route('/portal', methods=['POST'])
    @jwt_required()
    def create_portal():
        """Create a Stripe Customer Portal session. Optional body ``{"return_url": ...}``."""
        try:
            user = _current_user()
            if not user:
                return jsonify({'error': 'User not found'}), 404

            if not getattr(user, 'stripe_customer_id', None):
                return jsonify({
                    'error': 'No billing account found',
                    'code': 'no_customer',
                }), 400

            return_url = safe_redirect_url(_json_body().get('return_url'), config)
            session = as_plain(checkout_manager.create_portal_session(
                customer_id=user.stripe_customer_id,
                return_url=return_url,
            ))
            return jsonify({'url': session.get('url')}), 200

        except stripe.error.StripeError as e:
            _rollback()
            logger.error(f"Stripe error creating portal session: {e}")
            return _stripe_error_response(e)
        except Exception as e:
            _rollback()
            logger.exception(f"Error creating portal session: {e}")
            return jsonify({'error': 'Failed to create portal session'}), 500

    @bp.route('/cancel', methods=['POST'])
    @jwt_required()
    def cancel_subscription():
        """Cancel the user's subscription (at period end by default)."""
        try:
            user = _current_user()
            if not user:
                return jsonify({'error': 'User not found'}), 404

            if not _has_live_subscription(user):
                return jsonify({'error': 'No active subscription found'}), 400

            # "false" (string) used to be truthy here and cancel at period
            # end when the client asked for an immediate cancel.
            at_period_end = _as_bool(_json_body().get('at_period_end'), default=True)
            sub_id = user.stripe_subscription_id

            subscription = as_plain(subscription_manager.cancel_subscription(
                subscription_id=sub_id,
                at_period_end=at_period_end,
                idempotency_key=_build_idempotency_key(
                    'cancel', user.id, sub_id, at_period_end, window=_IDEMPOTENCY_WINDOW_SECONDS
                ),
            ))

            subscription_manager.update_user_subscription(user.id, subscription, commit=False)
            if subscription.get('status') in ('canceled', 'incomplete_expired'):
                # Immediate cancel: mirror customer.subscription.deleted so
                # the user is not left pointing at a dead subscription until
                # the webhook arrives.
                user.plan_status = 'canceled'
                user.stripe_subscription_id = None
            _db().session.commit()

            return jsonify({
                'message': 'Subscription canceled successfully',
                'cancel_at_period_end': bool(getattr(user, 'cancel_at_period_end', False)),
                'status': subscription.get('status'),
            }), 200

        except stripe.error.StripeError as e:
            _rollback()
            logger.error(f"Stripe error canceling subscription: {e}")
            return _stripe_error_response(e)
        except Exception as e:
            _rollback()
            logger.exception(f"Error canceling subscription: {e}")
            return jsonify({'error': 'Failed to cancel subscription'}), 500

    @bp.route('/upgrade', methods=['POST'])
    @jwt_required()
    def upgrade_plan():
        """Change the subscription's plan. Body ``{"plan": ..., "billing_interval": ...}``."""
        try:
            user = _current_user()
            if not user:
                return jsonify({'error': 'User not found'}), 404

            if not _has_live_subscription(user):
                return jsonify({'error': 'No active subscription found'}), 400

            data = _json_body()
            new_plan = data.get('plan')
            if not new_plan or not isinstance(new_plan, str):
                return jsonify({'error': 'New plan is required'}), 400
            if not plan_manager.plan_exists(new_plan):
                return jsonify({'error': 'Invalid plan'}), 400

            interval = data.get('billing_interval') or data.get('interval') or 'month'
            if interval not in _VALID_INTERVALS:
                return jsonify({'error': 'Invalid billing interval'}), 400

            new_price_id = plan_manager.get_price_id(new_plan, interval)
            if not new_price_id:
                return jsonify({'error': 'Plan has no price ID'}), 400

            guarded = _run_checkout_guard(user, new_plan, interval)
            if guarded is not None:
                return guarded

            sub_id = user.stripe_subscription_id
            subscription = subscription_manager.update_subscription(
                subscription_id=sub_id,
                new_price_id=new_price_id,
                idempotency_key=_build_idempotency_key(
                    'upgrade', user.id, sub_id, new_price_id, window=_IDEMPOTENCY_WINDOW_SECONDS
                ),
            )

            user.plan_name = new_plan
            subscription_manager.update_user_subscription(user.id, subscription)

            return jsonify({
                'message': 'Subscription updated successfully',
                'new_plan': new_plan,
            }), 200

        except stripe.error.StripeError as e:
            _rollback()
            logger.error(f"Stripe error upgrading subscription: {e}")
            return _stripe_error_response(e)
        except Exception as e:
            _rollback()
            logger.exception(f"Error upgrading subscription: {e}")
            return jsonify({'error': 'Failed to upgrade subscription'}), 500

    @bp.route('/webhook', methods=['POST'])
    def webhook():
        """Handle Stripe webhook events."""
        payload = request.get_data()
        sig_header = request.headers.get('Stripe-Signature')

        # Webhook secret resolution, most specific first:
        # instance param, STRIPE_WEBHOOK_SECRET_<BLUEPRINT> (config, env),
        # STRIPE_WEBHOOK_SECRET (config, env).
        app_specific_key = f'STRIPE_WEBHOOK_SECRET_{blueprint_name.upper()}'
        secret = (
            webhook_secret or
            config.get(app_specific_key) or
            os.environ.get(app_specific_key) or
            config.get('STRIPE_WEBHOOK_SECRET') or
            os.environ.get('STRIPE_WEBHOOK_SECRET')
        )

        if not secret:
            logger.error(
                f"Webhook secret not configured. Tried: webhook_secret param, "
                f"{app_specific_key} and STRIPE_WEBHOOK_SECRET (config and environment)"
            )
            return jsonify({'error': 'Webhook not configured'}), 500

        event = webhook_manager.verify_webhook(payload, sig_header, secret)
        if not event:
            return jsonify({'error': 'Invalid signature'}), 400

        if webhook_manager.process_event(event):
            return jsonify({'status': 'success'}), 200
        return jsonify({'error': 'Failed to process event'}), 500

    return bp
