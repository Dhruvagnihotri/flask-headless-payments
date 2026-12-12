"""
flask_headless_payments.routes.payments
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Payment API routes.

Every JSON error uses the body from ``errors.error_body``:
``{"error", "code", "message", "retryable", ...}``.
"""

import hashlib
import inspect
import logging
import os
import time
from functools import wraps
from typing import Iterable, Optional
from urllib.parse import urlparse

import stripe
from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity

from flask_headless_payments.errors import error_response, stripe_error_response
from flask_headless_payments.mixins.subscription import subscription_contract_fields
from flask_headless_payments.stripe_compat import (
    LIVE_SUBSCRIPTION_STATUSES,
    as_plain,
    metadata_user_id,
    object_id,
    price_interval,
    request_options,
    subscription_price,
)

logger = logging.getLogger(__name__)

#: Kept for backward compatibility. /cancel and /upgrade no longer use a
#: time-bucketed key (it swallowed legitimate repeats such as
#: pro -> business -> pro within ten minutes).
_IDEMPOTENCY_WINDOW_SECONDS = 600

_VALID_INTERVALS = ('month', 'year')
_VALID_UI_MODES = ('hosted', 'embedded')

#: Subscription statuses that already bill the customer (or will once paid).
#: A second Checkout on top of any of these starts a second subscription.
_BILLABLE_STATUSES = (*LIVE_SUBSCRIPTION_STATUSES, 'unpaid', 'incomplete')

#: Stripe metadata limits: 50 keys, 40 char keys, 500 char values.
_CLIENT_METADATA_PREFIX = 'client_'
_MAX_CLIENT_METADATA_KEYS = 10


def _build_idempotency_key(action: str, user_id, *parts, window: Optional[int] = None) -> str:
    """
    Deterministic Stripe idempotency key for a user action.

    ``window`` (seconds) adds a time bucket. Used for customer creation
    (no window) and kept for callers of the 0.3.0 pre-release API.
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


class _RejectedRedirect(Exception):
    def __init__(self, field, origin):
        super().__init__(field)
        self.field = field
        self.origin = origin


def safe_redirect_url(url, config, field: str = 'redirect') -> Optional[str]:
    """Return ``url`` if its origin is allowed, else None (caller uses the default).

    Stripe sends the customer to these URLs after Checkout or the portal, so
    an unchecked value is an open redirect on a trusted payment flow. A
    rejected URL is logged with its origin; with
    ``PAYMENTSVC_REJECT_INVALID_REDIRECTS`` it raises instead (the route
    answers 400 ``invalid_redirect``).
    """
    if url in (None, ''):
        return None
    origin = _origin(url)
    allowed = allowed_redirect_origins(config)
    if origin and origin in allowed:
        return url.strip()
    logger.warning(
        f"Rejected client {field} with origin {origin!r}: not in the allowed redirect origins "
        f"{sorted(allowed)} (set PAYMENTSVC_ALLOWED_REDIRECT_ORIGINS); using the configured default"
    )
    if config.get('PAYMENTSVC_REJECT_INVALID_REDIRECTS'):
        raise _RejectedRedirect(field, origin)
    return None


# Backward-compatible name (0.3.0 pre-release); see errors.stripe_error_response.
_stripe_error_response = stripe_error_response


def _client_metadata(raw) -> dict:
    """Client-supplied metadata, namespaced so it can never set a trusted key
    (user_id, plan_name, app, ...). Non-scalar values are dropped."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, value in raw.items():
        if len(out) >= _MAX_CLIENT_METADATA_KEYS:
            break
        if not isinstance(key, str) or not key or len(key) > 40 - len(_CLIENT_METADATA_PREFIX):
            continue
        if isinstance(value, bool):
            value = 'true' if value else 'false'
        elif isinstance(value, (int, float, str)):
            value = str(value)
        else:
            continue
        out[f"{_CLIENT_METADATA_PREFIX}{key}"] = value[:200]
    return out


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
    current_user_loader=None,
):
    """
    Create payment blueprint with all routes.

    Args:
        trial_days_resolver: optional ``fn(user, plan_name, billing_interval,
            default_days) -> Optional[int]`` returning the trial length for a
            checkout (``0`` or ``None`` means no trial). It replaces the
            built-in one-trial-per-user rule; ``default_days`` is the plan's
            (or PAYMENTSVC_DEFAULT_TRIAL_DAYS) length.
        checkout_guard: optional ``fn(user, plan_name, billing_interval)``
            called before any Stripe call on ``/checkout`` and ``/upgrade``.
            Return ``None`` to continue or ``(body_dict, status_code)`` to
            reject (for example a blocked account).
        current_user_loader: optional ``fn() -> user or None`` used instead
            of flask-jwt-extended to find the signed-in user.
    """

    bp = Blueprint(blueprint_name, __name__)

    def _db():
        from flask_headless_payments.extensions import get_db
        return get_db()

    def _rollback():
        try:
            _db().session.rollback()
        except Exception as e:  # pragma: no cover - defensive
            logger.error(f"Session rollback failed: {e}")

    def _auth_required(fn):
        """jwt_required() by default; with a current_user_loader the loader
        decides (the route answers 401 when it returns None)."""
        if current_user_loader is None:
            return jwt_required()(fn)

        @wraps(fn)
        def wrapper(*args, **kwargs):
            return fn(*args, **kwargs)
        return wrapper

    def _current_user():
        """The signed-in user. JWT identity may be a primary key or an email."""
        if current_user_loader is not None:
            return current_user_loader()
        identity = get_jwt_identity()
        if identity is None:
            return None
        if isinstance(identity, str) and '@' in identity:
            return user_model.query.filter_by(email=identity).first()
        return user_model.query.get(identity)

    def _no_user():
        if current_user_loader is not None:
            return error_response('unauthorized', 'Sign in to continue', 401)
        return error_response('user_not_found', 'User not found', 404)

    def _json_body() -> dict:
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    def _has_live_subscription(user) -> bool:
        return bool(getattr(user, 'stripe_subscription_id', None)) and \
            getattr(user, 'plan_status', None) in LIVE_SUBSCRIPTION_STATUSES

    def _has_billable_subscription(user) -> bool:
        return bool(getattr(user, 'stripe_subscription_id', None)) and \
            getattr(user, 'plan_status', None) in _BILLABLE_STATUSES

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

    def _request_idempotency_key(action, user, *parts) -> Optional[str]:
        """Per-request Stripe idempotency key.

        A client ``Idempotency-Key`` header makes retries of the same HTTP
        call safe; without one, the retry decorator generates a fresh key
        per call and reuses it across its own attempts. There is
        deliberately no time-bucketed key: that turned a legitimate repeat
        (pro -> business -> pro) into a cached no-op at Stripe.
        """
        client_key = request.headers.get('Idempotency-Key')
        if not client_key:
            return None
        return _build_idempotency_key(action, user.id, client_key[:200], *parts)

    def _had_trial_or_subscription(user) -> bool:
        if getattr(user, 'trial_start', None) or getattr(user, 'trial_end', None):
            return True
        ledger = getattr(webhook_manager, 'subscription_event_model', None)
        if ledger is None:
            return False
        try:
            return ledger.query.filter_by(user_id=user.id).first() is not None
        except Exception as e:  # pragma: no cover - custom ledger shape
            logger.debug(f"Subscription ledger lookup failed: {e}")
            _rollback()
            return False

    def _resolve_trial_days(user, plan_name, interval, requested):
        """Server-owned trial length.

        Plan ``trial_days`` or PAYMENTSVC_DEFAULT_TRIAL_DAYS, then:
        * a ``trial_days_resolver`` decides (it sees that default);
        * otherwise, with PAYMENTSVC_ONE_TRIAL_PER_USER (default on), no trial
          for a user who already had one (trial_start / trial_end set) or
          whose ledger shows an earlier subscription.
        Client input is ignored unless PAYMENTSVC_ALLOW_CLIENT_TRIAL_DAYS,
        and even then it can only shorten the result.
        """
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
        elif days and config.get('PAYMENTSVC_ONE_TRIAL_PER_USER', True) and _had_trial_or_subscription(user):
            logger.info(f"No trial for user {user.id}: already had a trial or a subscription")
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

    def _resolve_promotion_code(code: str) -> Optional[str]:
        page = as_plain(stripe.PromotionCode.list(code=code, active=True, limit=1,
                                                  **request_options(config)))
        for promo in (page or {}).get('data') or []:
            if isinstance(promo, dict) and promo.get('id'):
                return promo['id']
        return None

    @bp.route('/plans', methods=['GET'])
    def get_plans():
        """Public plan list: display fields only (no Stripe price ids by default)."""
        try:
            plans = plan_manager.public_plans(
                extra_fields=_as_list(config.get('PAYMENTSVC_PUBLIC_PLAN_FIELDS')),
                expose_price_ids=bool(config.get('PAYMENTSVC_PLANS_EXPOSE_PRICE_IDS')),
            )
            return jsonify({'plans': plans}), 200
        except Exception as e:
            logger.exception(f"Error getting plans: {e}")
            return error_response('internal_error', 'Failed to retrieve plans', 500, retryable=True)

    @bp.route('/subscription', methods=['GET'])
    @_auth_required
    def get_subscription():
        """Get current user's subscription."""
        try:
            user = _current_user()
            if not user:
                return _no_user()

            to_dict = getattr(user, 'to_subscription_dict', None)
            if not callable(to_dict):
                return error_response('unsupported_user_model', 'User model does not support subscriptions', 400)
            try:
                accepts_pm = 'plan_manager' in inspect.signature(to_dict).parameters
            except (TypeError, ValueError):
                accepts_pm = False
            data = to_dict(plan_manager=plan_manager) if accepts_pm else to_dict()
            for key, value in subscription_contract_fields(user, plan_manager).items():
                data.setdefault(key, value)
            return jsonify({'subscription': data}), 200

        except Exception as e:
            _rollback()
            logger.exception(f"Error getting subscription: {e}")
            return error_response('internal_error', 'Failed to retrieve subscription', 500, retryable=True)

    @bp.route('/checkout', methods=['POST'])
    @_auth_required
    def create_checkout():
        """Create a Stripe Checkout session.

        Body::

            {"plan": "pro", "billing_interval": "month" | "year",
             "ui_mode": "hosted" | "embedded",
             "success_url": ..., "cancel_url": ..., "return_url": ...,
             "promo_code": "SPRING", "allow_promotion_codes": bool,
             "metadata": {...}}

        Recurring plans open a subscription Checkout; plans configured with
        ``mode: 'payment'`` open a one-time payment Checkout (no trial, no
        duplicate-subscription block). Hosted mode answers
        ``{session_id, url}``; embedded mode ``{session_id, client_secret}``.
        ``trial_days`` from the client is ignored by default.
        """
        try:
            user = _current_user()
            if not user:
                return _no_user()

            data = _json_body()
            plan_name = data.get('plan')
            if not plan_name or not isinstance(plan_name, str):
                return error_response('invalid_request', 'Plan name is required', 400)
            if not plan_manager.plan_exists(plan_name):
                return error_response('invalid_plan', 'Invalid plan', 400)

            one_time = plan_manager.is_one_time_plan(plan_name)
            mode = 'payment' if one_time else 'subscription'

            ui_mode = data.get('ui_mode') or 'hosted'
            if ui_mode not in _VALID_UI_MODES:
                return error_response('invalid_request', 'ui_mode must be "hosted" or "embedded"', 400)

            if one_time:
                interval = None
                price_id = plan_manager.get_price_id(plan_name, 'month')
                if not price_id:
                    return error_response('no_price', 'Plan has no price ID', 400, error='Plan has no price ID')
            else:
                interval = data.get('billing_interval') or data.get('interval') or 'month'
                if interval not in _VALID_INTERVALS:
                    return error_response('invalid_interval', 'Invalid billing interval', 400)
                price_id = plan_manager.get_price_id(plan_name, interval)
                if not price_id:
                    message = 'Plan has no price ID' if interval == 'month' else f'Plan has no {interval}ly price'
                    return error_response('no_price', message, 400)

                if config.get('PAYMENTSVC_BLOCK_DUPLICATE_SUBSCRIPTIONS', True) and _has_billable_subscription(user):
                    # A second Checkout would start a second, independently
                    # billed subscription. Plan changes go through /upgrade or
                    # the portal.
                    message = 'You already have an active subscription. Change plans from billing settings.'
                    return error_response(
                        'already_subscribed', message, 409,
                        plan=getattr(user, 'plan_name', None),
                        plan_status=getattr(user, 'plan_status', None),
                    )

            guarded = _run_checkout_guard(user, plan_name, interval)
            if guarded is not None:
                return guarded

            trial_days = 0 if one_time else _resolve_trial_days(user, plan_name, interval, data.get('trial_days'))
            try:
                success_url = safe_redirect_url(data.get('success_url'), config, 'success_url')
                cancel_url = safe_redirect_url(data.get('cancel_url'), config, 'cancel_url')
                return_url = safe_redirect_url(data.get('return_url'), config, 'return_url')
            except _RejectedRedirect as e:
                return error_response('invalid_redirect', f'{e.field} is not on an allowed origin', 400,
                                      field=e.field)

            discounts = None
            promo_code = data.get('promo_code')
            if promo_code not in (None, ''):
                if not isinstance(promo_code, str):
                    return error_response('invalid_request', 'promo_code must be a string', 400)
                promo_id = _resolve_promotion_code(promo_code.strip())
                if not promo_id:
                    return error_response('invalid_promo_code', 'That promotion code is not valid', 400)
                discounts = [{'promotion_code': promo_id}]
            allow_codes = data.get('allow_promotion_codes')
            allow_codes = _as_bool(allow_codes, default=bool(config.get('PAYMENTSVC_ALLOW_PROMOTION_CODES')))

            app_id = config.get('PAYMENTSVC_APP_ID')
            had_customer = bool(getattr(user, 'stripe_customer_id', None))

            # Get or create Stripe customer. Per-user idempotency key, scoped
            # to this app, so a double-click does not create two customers.
            customer_id = subscription_manager.get_or_create_customer(
                user_id=user.id,
                email=user.email,
                name=getattr(user, 'first_name', None),
                idempotency_key=_build_idempotency_key(
                    'customer', app_id or blueprint_name, user.id, user.email),
            )
            if hasattr(user, 'stripe_customer_id') and user.stripe_customer_id != customer_id:
                user.stripe_customer_id = customer_id
                _db().session.commit()

            # Client metadata first, so trusted keys always win.
            metadata = _client_metadata(data.get('metadata'))
            metadata.update({'user_id': str(user.id), 'plan_name': plan_name})
            if interval:
                metadata['billing_interval'] = interval
            if app_id:
                metadata['app'] = str(app_id)

            if mode == 'subscription' and had_customer and config.get('PAYMENTSVC_EXPIRE_OPEN_CHECKOUTS', True):
                checkout_manager.expire_open_subscription_sessions(customer_id, user.id, app_id)

            # No Stripe idempotency key on the session itself: success/cancel
            # URLs differ per page and Stripe rejects a reused key with
            # different params. An extra unused session is harmless.
            def _create(cust_id):
                kwargs = dict(
                    customer_id=cust_id,
                    price_id=price_id,
                    trial_days=trial_days,
                    metadata=metadata,
                    success_url=success_url,
                    cancel_url=cancel_url,
                )
                if mode != 'subscription':
                    kwargs['mode'] = mode
                if ui_mode == 'embedded':
                    kwargs['ui_mode'] = 'embedded'
                    kwargs['return_url'] = return_url or success_url
                if discounts:
                    kwargs['discounts'] = discounts
                elif allow_codes:
                    kwargs['allow_promotion_codes'] = True
                return checkout_manager.create_checkout_session(**kwargs)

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
            if ui_mode == 'embedded':
                return jsonify({'session_id': session.get('id'),
                                'client_secret': session.get('client_secret')}), 200
            return jsonify({'session_id': session.get('id'), 'url': session.get('url')}), 200

        except stripe.error.StripeError as e:
            _rollback()
            logger.error(f"Stripe error creating checkout: {e}")
            return stripe_error_response(e)
        except Exception as e:
            _rollback()
            logger.exception(f"Error creating checkout: {e}")
            return error_response('internal_error', 'Failed to create checkout session', 500,
                                  error='Failed to create checkout session', retryable=True)

    @bp.route('/checkout/status', methods=['GET'])
    @_auth_required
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
                return _no_user()

            session_id = request.args.get('session_id')
            plan_status = getattr(user, 'plan_status', None)
            plan_name = getattr(user, 'plan_name', None) or 'free'
            access = _access_type(user)
            has_subscription = _has_live_subscription(user)

            status, ready, message = None, False, ''

            session = None
            if session_id:
                try:
                    session = as_plain(stripe.checkout.Session.retrieve(session_id, **request_options(config)))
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
                    return error_response('forbidden', 'Session does not belong to current user', 403)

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
            return error_response('internal_error', 'Failed to check status', 500, retryable=True)

    @bp.route('/portal', methods=['POST'])
    @_auth_required
    def create_portal():
        """Create a Stripe Customer Portal session. Optional body ``{"return_url": ...}``."""
        try:
            user = _current_user()
            if not user:
                return _no_user()

            if not getattr(user, 'stripe_customer_id', None):
                return error_response('no_customer', 'No billing account found', 400)

            try:
                return_url = safe_redirect_url(_json_body().get('return_url'), config, 'return_url')
            except _RejectedRedirect as e:
                return error_response('invalid_redirect', f'{e.field} is not on an allowed origin', 400,
                                      field=e.field)
            session = as_plain(checkout_manager.create_portal_session(
                customer_id=user.stripe_customer_id,
                return_url=return_url,
            ))
            return jsonify({'url': session.get('url')}), 200

        except stripe.error.StripeError as e:
            _rollback()
            logger.error(f"Stripe error creating portal session: {e}")
            return stripe_error_response(e)
        except Exception as e:
            _rollback()
            logger.exception(f"Error creating portal session: {e}")
            return error_response('internal_error', 'Failed to create portal session', 500, retryable=True)

    @bp.route('/cancel', methods=['POST'])
    @_auth_required
    def cancel_subscription():
        """Cancel the user's subscription (at period end by default)."""
        try:
            user = _current_user()
            if not user:
                return _no_user()

            if not _has_billable_subscription(user):
                return error_response('no_subscription', 'No active subscription found', 400)

            # "false" (string) used to be truthy here and cancel at period
            # end when the client asked for an immediate cancel.
            at_period_end = _as_bool(_json_body().get('at_period_end'), default=True)
            sub_id = user.stripe_subscription_id
            prev_status = getattr(user, 'plan_status', None)
            prev_plan = getattr(user, 'plan_name', None)

            subscription = as_plain(subscription_manager.cancel_subscription(
                subscription_id=sub_id,
                at_period_end=at_period_end,
                idempotency_key=_request_idempotency_key('cancel', user, sub_id, at_period_end),
            ))

            subscription_manager.update_user_subscription(user.id, subscription, commit=False)
            if subscription.get('status') in ('canceled', 'incomplete_expired'):
                # Immediate cancel: mirror customer.subscription.deleted so
                # the user is not left pointing at a dead subscription until
                # the webhook arrives, and record the deleted subscription id so
                # the incoming webhook still fires post-commit callbacks.
                user.plan_status = 'canceled'
                user.stripe_subscription_id = None
                if hasattr(user, 'subscription_metadata'):
                    meta = dict(getattr(user, 'subscription_metadata', None) or {})
                    meta['_paymentsvc_pending_delete'] = {
                        'sub_id': sub_id,
                        'prev_plan_status': prev_status,
                        'prev_plan_name': prev_plan,
                    }
                    user.subscription_metadata = meta
            _db().session.commit()

            return jsonify({
                'message': 'Subscription canceled successfully',
                'cancel_at_period_end': bool(getattr(user, 'cancel_at_period_end', False)),
                'status': subscription.get('status'),
            }), 200

        except stripe.error.StripeError as e:
            _rollback()
            logger.error(f"Stripe error canceling subscription: {e}")
            return stripe_error_response(e)
        except Exception as e:
            _rollback()
            logger.exception(f"Error canceling subscription: {e}")
            return error_response('internal_error', 'Failed to cancel subscription', 500, retryable=True)

    @bp.route('/upgrade', methods=['POST'])
    @_auth_required
    def upgrade_plan():
        """Change the subscription's plan. Body ``{"plan": ..., "billing_interval": ...}``.

        Without ``billing_interval`` the subscription keeps its current
        interval (before 0.3.0 it silently moved yearly subscribers to the
        monthly price). A proration payment that fails or needs 3-D Secure
        answers 402 (``payment_failed`` / ``requires_action``) and leaves
        the plan unchanged.
        """
        try:
            user = _current_user()
            if not user:
                return _no_user()

            if not _has_live_subscription(user):
                return error_response('no_subscription', 'No active subscription found', 400)

            data = _json_body()
            new_plan = data.get('plan')
            if not new_plan or not isinstance(new_plan, str):
                return error_response('invalid_request', 'New plan is required', 400)
            if not plan_manager.plan_exists(new_plan):
                return error_response('invalid_plan', 'Invalid plan', 400)
            if plan_manager.is_one_time_plan(new_plan):
                return error_response('invalid_plan', 'One-time plans are bought through /checkout', 400)

            sub_id = user.stripe_subscription_id
            interval = data.get('billing_interval') or data.get('interval')
            if not interval:
                current = subscription_manager.retrieve_subscription(sub_id)
                price = subscription_price(current) or {}
                interval = price_interval(price) or plan_manager.interval_for_price_id(object_id(price)) or 'month'
            if interval not in _VALID_INTERVALS:
                return error_response('invalid_interval', 'Invalid billing interval', 400)

            new_price_id = plan_manager.get_price_id(new_plan, interval)
            if not new_price_id:
                message = 'Plan has no price ID' if interval == 'month' else f'Plan has no {interval}ly price'
                return error_response('no_price', message, 400)

            guarded = _run_checkout_guard(user, new_plan, interval)
            if guarded is not None:
                return guarded

            subscription = as_plain(subscription_manager.update_subscription(
                subscription_id=sub_id,
                new_price_id=new_price_id,
                idempotency_key=_request_idempotency_key('upgrade', user, sub_id, new_price_id),
            ))

            problem = subscription_manager.upgrade_payment_problem(subscription)
            if problem is not None:
                logger.warning(
                    f"Plan change to {new_plan} for user {user.id} not applied: {problem['code']} "
                    f"(invoice {problem.get('invoice_id')})"
                )
                if problem['code'] == 'requires_action':
                    message = 'Your bank needs you to confirm this payment.'
                else:
                    message = 'The payment for this plan change failed. Your plan was not changed.'
                return error_response(
                    problem['code'], message, 402,
                    client_secret=problem.get('client_secret'),
                    hosted_invoice_url=problem.get('hosted_invoice_url'),
                    invoice_id=problem.get('invoice_id'),
                )

            # plan_name comes from the subscription Stripe returned (price
            # metadata or the plan config), not from the request body. When
            # PAYMENTSVC_PLAN_FROM_PRICE_CONFIG is False and the price carries
            # no plan_name metadata, update_user_subscription leaves
            # user.plan_name unchanged, so report the requested new_plan.
            resolved_plan, _, _ = subscription_manager.resolve_plan(subscription)
            subscription_manager.update_user_subscription(user.id, subscription)
            fresh = user_model.query.get(user.id) or user

            return jsonify({
                'message': 'Subscription updated successfully',
                'new_plan': (getattr(fresh, 'plan_name', None) if resolved_plan else None) or new_plan,
                'billing_interval': interval,
                'status': subscription.get('status'),
            }), 200

        except stripe.error.StripeError as e:
            _rollback()
            logger.error(f"Stripe error upgrading subscription: {e}")
            return stripe_error_response(e)
        except Exception as e:
            _rollback()
            logger.exception(f"Error upgrading subscription: {e}")
            return error_response('internal_error', 'Failed to upgrade subscription', 500, retryable=True)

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
            return error_response('webhook_not_configured', 'Webhook not configured', 500)

        event = webhook_manager.verify_webhook(payload, sig_header, secret)
        if not event:
            return error_response('invalid_signature', 'Invalid signature', 400)

        if webhook_manager.process_event(event):
            return jsonify({'status': 'success'}), 200
        return error_response('webhook_processing_failed', 'Failed to process event', 500, retryable=True)

    return bp
