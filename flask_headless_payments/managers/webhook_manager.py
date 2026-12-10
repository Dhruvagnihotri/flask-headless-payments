"""
flask_headless_payments.managers.webhook_manager
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Webhook event handling.

Every event goes through one transaction: an idempotency claim on the
webhook_event row, the default (or custom) handler, then a single commit.
Post-commit callbacks run afterwards for app business logic.

Payloads are normalized with ``stripe_compat.normalize_event_object`` before
handlers or callbacks see them, so classic and flexible billing
(``2025-03-31+``) shapes look the same downstream. The raw payload is what
gets stored on the webhook_event row.
"""

import time
import logging
from datetime import datetime, timedelta
from typing import Dict, Any, Callable, Optional

import stripe
from sqlalchemy.exc import IntegrityError, OperationalError

from flask_headless_payments.stripe_compat import (
    LIVE_SUBSCRIPTION_STATUSES,
    as_plain,
    from_stripe_ts,
    invoice_kind,
    invoice_payment_intent_id,
    invoice_period_end,
    invoice_subscription_id,
    json_safe,
    metadata_user_id,
    normalize_event_object,
    normalize_subscription,
    object_id,
    payment_intent_invoice_id,
    subscription_price_ids,
)

logger = logging.getLogger(__name__)

# Backward-compatible aliases (these helpers used to live here).
_json_safe = json_safe


def _as_plain_dict(obj):
    return as_plain(obj)


#: Descriptions this package writes itself. A row carrying one of these can
#: be upgraded to a more specific description from a later event; anything
#: else was written by the app or by Stripe and is left alone.
_GENERIC_DESCRIPTIONS = (
    None,
    '',
    'Subscription update',
    'Subscription invoice payment',
    'Subscription invoice payment failed',
    'Invoice payment',
    'Invoice payment failed',
)

#: How far back to look for a one-time Payment row that an invoice without a
#: resolvable PaymentIntent should be attached to.
_ONE_TIME_MATCH_WINDOW = timedelta(minutes=15)

# MySQL: 1213 deadlock, 1205 lock wait timeout, 2006 server gone away,
# 2013 lost connection. PostgreSQL: deadlock / serialization failure.
_RETRYABLE_DB_MARKERS = (
    '1213', '1205', '2006', '2013',
    'deadlock', 'lock wait timeout', 'server has gone away',
    'lost connection', 'could not serialize',
)


def _is_retryable_db_error(exc: Exception) -> bool:
    orig = getattr(exc, 'orig', None)
    code = None
    args = getattr(orig, 'args', None)
    if args and isinstance(args[0], int):
        code = args[0]
    if code in (1213, 1205, 2006, 2013):
        return True
    text = str(exc).lower()
    return any(marker in text for marker in _RETRYABLE_DB_MARKERS)


class WebhookManager:
    """Manages Stripe webhook events with proper transaction handling."""

    def __init__(self, db, user_model, webhook_event_model, subscription_manager,
                 payment_model=None, subscription_event_model=None,
                 plan_manager=None, config=None):
        """
        Initialize webhook manager.

        Args:
            db: SQLAlchemy database instance
            user_model: User model class
            webhook_event_model: WebhookEvent model class
            subscription_manager: SubscriptionManager instance
            payment_model: Payment model class (optional; without it payment
                handlers log and skip instead of recording a Payment row)
            subscription_event_model: SubscriptionEvent model class (optional;
                without it subscription handlers still update the user, they
                just skip the history row)
            plan_manager: PlanManager (optional). Used to recognize this
                app's own Stripe prices before linking a user from metadata.
            config: app config mapping (optional) for webhook behavior flags.
        """
        self.db = db
        self.user_model = user_model
        self.webhook_event_model = webhook_event_model
        self.subscription_manager = subscription_manager
        self.payment_model = payment_model
        self.subscription_event_model = subscription_event_model
        self.plan_manager = plan_manager
        self.config = config if config is not None else {}
        self.event_handlers = {}
        self.post_commit_callbacks = {}  # For business logic after successful commit

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def verify_webhook(self, payload: bytes, sig_header: str, webhook_secret: str) -> Optional[Dict[str, Any]]:
        """
        Verify webhook signature and construct event.

        Returns:
            The Stripe event, or None if the payload or signature is invalid.
        """
        if not sig_header:
            logger.error("Webhook rejected: missing Stripe-Signature header")
            return None
        try:
            return stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
        except ValueError as e:
            logger.error(f"Invalid payload: {e}")
            return None
        except stripe.error.SignatureVerificationError as e:
            logger.error(f"Invalid signature: {e}")
            return None

    def register_handler(self, event_type: str, handler: Callable):
        """
        Register a custom handler for an event type (replaces the default).

        IMPORTANT: Handlers should NOT commit the transaction.
        The webhook manager handles the commit after all processing is done.

        Args:
            event_type: Stripe event type (e.g., 'customer.subscription.created')
            handler: Handler function that takes (event_data, db, user_model, commit=False)
        """
        self.event_handlers[event_type] = handler
        logger.info(f"Registered custom handler for {event_type}")

    def register_post_commit_callback(self, event_type: str, callback: Callable,
                                      subscription_invoices_only: bool = False):
        """
        Register a callback that runs AFTER successful webhook processing and commit.

        The callback receives ``(event_data, user_model, user)``. ``event_data``
        is normalized: classic keys such as ``payment_intent``, ``subscription``,
        ``current_period_end`` and ``cancel_at_period_end`` are filled in for
        flexible billing payloads too.

        Args:
            event_type: Stripe event type
            callback: Callback function(event_data, user_model, user)
            subscription_invoices_only: for ``invoice.*`` events, skip this
                callback when the invoice is positively identified as a
                one-time (non-subscription) invoice. Use it for renewal logic
                (quota resets, expiry extension, dunning) so a one-time
                purchase that generates an invoice is never treated as a
                renewal or a failed renewal. Default False keeps the
                historical "every invoice" behavior.
        """
        registered = callback
        if subscription_invoices_only:
            def registered(event_data, user_model, user, _cb=callback):
                if invoice_kind(event_data) == 'one_time':
                    logger.info(
                        f"Skipping subscription-only callback {getattr(_cb, '__name__', _cb)!r} "
                        f"for one-time invoice {event_data.get('id')!r}"
                    )
                    return None
                return _cb(event_data, user_model, user)
            registered.__wrapped__ = callback
            registered.__name__ = getattr(callback, '__name__', 'callback')

        self.post_commit_callbacks.setdefault(event_type, []).append(registered)
        logger.info(f"Registered post-commit callback for {event_type}")

    # ------------------------------------------------------------------
    # Processing
    # ------------------------------------------------------------------

    def process_event(self, event: Dict[str, Any], _max_deadlock_retries: int = 3) -> bool:
        """
        Process a webhook event, retrying on transient DB errors.

        Stripe fires several events within a second of one checkout
        (checkout.session.completed, customer.subscription.created,
        invoice.*, payment_intent.*). Concurrent inserts against the unique
        stripe_event_id index can deadlock or hit lock wait timeouts under
        InnoDB; those are retried here instead of relying on Stripe's
        redelivery schedule. Lost connections are retried too.
        """
        event = as_plain(event)
        for attempt in range(_max_deadlock_retries):
            try:
                return self._process_event_once(event)
            except OperationalError as e:
                self._safe_rollback()
                if not _is_retryable_db_error(e) or attempt == _max_deadlock_retries - 1:
                    logger.error(
                        f"Failed to process event {event.get('id')} after "
                        f"{attempt + 1} attempt(s): {e}"
                    )
                    self._log_webhook_error(
                        event.get('id'), event.get('type'),
                        self._raw_object(event), str(e),
                    )
                    return False
                logger.warning(
                    f"Transient DB error processing event {event.get('id')}, "
                    f"retrying (attempt {attempt + 2}/{_max_deadlock_retries}): {e}"
                )
                time.sleep(0.1 * (attempt + 1))
        return False

    @staticmethod
    def _raw_object(event: Dict[str, Any]) -> Dict[str, Any]:
        return json_safe(((event.get('data') or {}).get('object')) or {})

    def _safe_rollback(self):
        try:
            self.db.session.rollback()
        except Exception as e:  # pragma: no cover - defensive
            logger.error(f"Session rollback failed: {e}")

    def _already_processed(self, event_id: str) -> bool:
        try:
            row = self.webhook_event_model.query.filter_by(stripe_event_id=event_id).first()
            return bool(row is not None and row.processed)
        except Exception:
            self._safe_rollback()
            return False

    def _process_event_once(self, event: Dict[str, Any]) -> bool:
        """
        Process a webhook event in a single transaction. One attempt; see
        process_event() for the retry wrapper callers should use.
        """
        event = as_plain(event)
        event_id = event['id']
        event_type = event['type']
        raw_object = self._raw_object(event)
        event_data = normalize_event_object(event_type, raw_object)
        affected_user = None

        # Idempotency claim. SELECT ... FOR UPDATE on an existing row blocks
        # a concurrent redelivery of the same event until we finish.
        existing = self.webhook_event_model.query.filter_by(
            stripe_event_id=event_id
        ).with_for_update().first()
        if existing is not None:
            if existing.processed:
                self.db.session.commit()
                logger.info(
                    f"Skipping duplicate webhook event {event_id} "
                    f"({event_type}), already processed at {existing.processed_at}"
                )
                return True
            logger.warning(f"Re-processing previously failed webhook event {event_id} ({event_type})")

        try:
            if existing is None:
                webhook_event = self.webhook_event_model(
                    stripe_event_id=event_id,
                    event_type=event_type,
                    data=raw_object,
                    received_at=datetime.utcnow(),
                )
                self.db.session.add(webhook_event)
                # Claim the event id BEFORE running handlers. When no row
                # existed there was nothing to lock, so two workers could both
                # run every handler (and their Stripe API calls) and only find
                # out at commit. Flushing the insert makes the loser block on
                # the unique index and fail here instead.
                self.db.session.flush()
            else:
                webhook_event = existing
                webhook_event.event_type = event_type
                webhook_event.data = raw_object
                webhook_event.error = None

            if event_type in self.event_handlers:
                self.event_handlers[event_type](event_data, self.db, self.user_model, commit=False)
            else:
                affected_user = self._handle_default_event(event_type, event_data, commit=False)

            webhook_event.processed = True
            webhook_event.processed_at = datetime.utcnow()
            self.db.session.commit()

        except IntegrityError as e:
            self._safe_rollback()
            if self._already_processed(event_id):
                logger.info(f"Event {event_id} ({event_type}) was processed concurrently by another worker")
                return True
            logger.error(f"Integrity error processing event {event_id}: {e}")
            self._log_webhook_error(event_id, event_type, raw_object, str(e))
            return False

        except OperationalError:
            # Let process_event() decide whether to retry.
            self._safe_rollback()
            raise

        except Exception as e:
            self._safe_rollback()
            logger.exception(f"Failed to process event {event_id}: {e}")
            self._log_webhook_error(event_id, event_type, raw_object, str(e))
            return False

        logger.info(f"Successfully processed event {event_id} of type {event_type}")
        self._run_post_commit_callbacks(event_type, event_data, affected_user)
        return True

    def _run_post_commit_callbacks(self, event_type: str, event_data: Dict[str, Any], user: Any):
        """
        Run post-commit callbacks for business logic.

        Each callback is isolated: a failure is logged, the session is rolled
        back so the next callback (and the next request on this worker) does
        not inherit a poisoned transaction, and the remaining callbacks still run.
        """
        callbacks = self.post_commit_callbacks.get(event_type)
        if not callbacks:
            return
        event_data = normalize_event_object(event_type, event_data)
        for callback in callbacks:
            try:
                callback(event_data, self.user_model, user)
            except Exception as e:
                logger.exception(f"Post-commit callback failed for {event_type}: {e}")
                self._safe_rollback()

    def _log_webhook_error(self, event_id: str, event_type: str, event_data: Dict[str, Any], error: str):
        """
        Record a processing error in its own transaction (upsert-shaped, so a
        retry of a previously errored event updates the row instead of
        violating the unique constraint). Never overwrites a row another
        worker has already marked processed.
        """
        if not event_id:
            return
        try:
            existing = self.webhook_event_model.query.filter_by(
                stripe_event_id=event_id
            ).with_for_update().first()
            if existing is not None:
                if existing.processed:
                    logger.info(
                        f"Skipping error-log upsert for event {event_id}: "
                        f"another worker already processed it successfully"
                    )
                    self.db.session.commit()
                    return
                existing.error = error
                existing.processed = False
            else:
                self.db.session.add(self.webhook_event_model(
                    stripe_event_id=event_id,
                    event_type=event_type or 'unknown',
                    data=json_safe(event_data or {}),
                    received_at=datetime.utcnow(),
                    processed=False,
                    error=error,
                ))
            self.db.session.commit()
        except Exception as log_error:
            logger.error(f"Failed to log webhook error: {log_error}")
            self._safe_rollback()

    def _handle_default_event(self, event_type: str, event_data: Dict[str, Any], commit: bool = False) -> Optional[Any]:
        """
        Dispatch to the default handler for an event type.

        Returns the affected user (or None) for post-commit callbacks.
        """
        event_data = normalize_event_object(event_type, event_data)
        handler = {
            'checkout.session.completed': self._handle_checkout_completed,
            'customer.subscription.created': self._handle_subscription_created,
            'customer.subscription.updated': self._handle_subscription_updated,
            'customer.subscription.deleted': self._handle_subscription_deleted,
            'invoice.payment_succeeded': self._handle_invoice_paid,
            'payment_intent.succeeded': self._handle_payment_intent_succeeded,
            'invoice.payment_failed': self._handle_invoice_failed,
        }.get(event_type)
        if handler is None:
            logger.info(f"No default handler for event type: {event_type}")
            return None
        return handler(event_data, commit=commit)

    # ------------------------------------------------------------------
    # User resolution
    # ------------------------------------------------------------------

    def _user_by_customer(self, customer_id) -> Optional[Any]:
        customer_id = object_id(customer_id)
        if not customer_id or not hasattr(self.user_model, 'stripe_customer_id'):
            return None
        return self.user_model.query.filter_by(stripe_customer_id=customer_id).first()

    def _user_by_id(self, raw_user_id) -> Optional[Any]:
        if raw_user_id in (None, ''):
            return None
        try:
            return self.user_model.query.get(int(raw_user_id))
        except (TypeError, ValueError):
            logger.warning(f"metadata.user_id={raw_user_id!r} is not a valid id - ignoring")
            return None

    def _is_own_subscription(self, subscription: Dict[str, Any]) -> bool:
        """True when a subscription uses at least one price from this app's plans.

        Stripe accounts are sometimes shared between apps, and another app's
        objects carry their own ``metadata.user_id`` values. Linking on
        metadata alone could attach someone else's subscription to our user
        with the same numeric id, so metadata linking requires price ownership.
        """
        known = self.plan_manager.all_price_ids() if self.plan_manager is not None else set()
        if not known:
            return False
        return bool(subscription_price_ids(subscription) & known)

    def _link_user_from_metadata(self, stripe_object: Dict[str, Any], subscription: Dict[str, Any]) -> Optional[Any]:
        """
        Resolve and bind a user for a subscription whose customer is not on file.

        Covers out-of-order delivery and checkouts created outside
        ``/checkout`` (for example a customer created by Checkout itself):
        ``customer.subscription.*`` can arrive before anything has stored
        ``stripe_customer_id``. Only binds when the subscription is on one of
        our prices and the user has no different customer id already.
        """
        customer_id = object_id(stripe_object.get('customer')) or object_id(subscription.get('customer'))
        raw_uid = metadata_user_id(stripe_object) or metadata_user_id(subscription)
        if not customer_id or not raw_uid or not hasattr(self.user_model, 'stripe_customer_id'):
            return None
        if not self._is_own_subscription(subscription):
            logger.info(
                f"Not linking customer {customer_id} to user {raw_uid!r} from metadata: "
                f"subscription {subscription.get('id')!r} has no price from the configured plans"
            )
            return None
        user = self._user_by_id(raw_uid)
        if user is None:
            return None
        if user.stripe_customer_id and user.stripe_customer_id != customer_id:
            logger.warning(
                f"Not linking customer {customer_id} to user {user.id}: user already has "
                f"customer {user.stripe_customer_id}"
            )
            return None
        if not user.stripe_customer_id:
            user.stripe_customer_id = customer_id
            logger.info(f"Linked Stripe customer {customer_id} to user {user.id} from subscription metadata")
        return user

    def _resolve_payment_user(self, stripe_object: Dict[str, Any]) -> Optional[Any]:
        """
        Resolve the User a PaymentIntent/Invoice belongs to.

        Customer chain first, then ``metadata.user_id`` on the object or on
        its subscription details (subscription invoices carry the
        subscription's metadata there). Returns None if neither resolves;
        callers must handle that (see _upsert_payment_record).
        """
        user = self._user_by_customer(stripe_object.get('customer'))
        if user:
            return user
        return self._user_by_id(metadata_user_id(stripe_object))

    # ------------------------------------------------------------------
    # Checkout and subscriptions
    # ------------------------------------------------------------------

    def _maybe_refetch_subscription(self, subscription: Dict[str, Any]) -> Dict[str, Any]:
        """Optionally replace an event payload with the live subscription.

        Stripe does not guarantee event order. With
        ``PAYMENTSVC_WEBHOOK_REFETCH_SUBSCRIPTIONS`` enabled every
        subscription event applies the subscription's current state from the
        API, so a late, stale ``customer.subscription.updated`` can never
        roll the user back. Off by default (one API call per event).
        """
        if not self.config.get('PAYMENTSVC_WEBHOOK_REFETCH_SUBSCRIPTIONS'):
            return subscription
        sub_id = subscription.get('id')
        if not sub_id:
            return subscription
        try:
            return normalize_subscription(stripe.Subscription.retrieve(sub_id))
        except stripe.error.StripeError as e:
            logger.warning(f"Could not refetch subscription {sub_id}, using event payload: {e}")
            return subscription

    def _ledger_says_canceled(self, user, subscription_id) -> bool:
        if not self.subscription_event_model or not subscription_id:
            return False
        try:
            return self.subscription_event_model.query.filter_by(
                user_id=user.id,
                stripe_subscription_id=subscription_id,
                event_type='canceled',
            ).first() is not None
        except Exception as e:  # pragma: no cover - custom ledger without these columns
            logger.debug(f"Subscription ledger lookup failed: {e}")
            return False

    def _should_apply_subscription(self, user, subscription: Dict[str, Any]) -> bool:
        """Guard the user's current-state fields against stale or foreign events.

        * A different subscription of the same customer that is no longer
          live (an old canceled one, an abandoned incomplete checkout) must
          not overwrite the user's current live subscription.
        * A subscription already recorded as canceled must not be revived by
          a late ``updated`` event that still says active.
        """
        incoming_id = subscription.get('id')
        incoming_status = subscription.get('status')
        current_id = getattr(user, 'stripe_subscription_id', None)

        if current_id and incoming_id and current_id != incoming_id \
                and incoming_status not in LIVE_SUBSCRIPTION_STATUSES:
            logger.info(
                f"Ignoring {incoming_status!r} event for subscription {incoming_id} on user "
                f"{user.id}: current subscription is {current_id}"
            )
            return False

        if incoming_status in LIVE_SUBSCRIPTION_STATUSES and self._ledger_says_canceled(user, incoming_id):
            logger.warning(
                f"Ignoring out-of-order {incoming_status!r} event for subscription {incoming_id} "
                f"on user {user.id}: it was already recorded as canceled"
            )
            return False
        return True

    def _snapshot(self, user, event_type, subscription_id, commit=False):
        return self._record_subscription_event(
            user=user,
            event_type=event_type,
            stripe_subscription_id=subscription_id,
            plan_name=getattr(user, 'plan_name', None),
            plan_status=getattr(user, 'plan_status', None),
            current_period_start=getattr(user, 'current_period_start', None),
            current_period_end=getattr(user, 'current_period_end', None),
            cancel_at_period_end=getattr(user, 'cancel_at_period_end', None),
            commit=commit,
        )

    def _handle_checkout_completed(self, session: Dict[str, Any], commit: bool = False) -> Optional[Any]:
        """
        Handle checkout.session.completed.

        Only subscription-mode sessions change subscription state here; a
        ``mode='payment'`` session is left to the app's callbacks (and to
        ``payment_intent.succeeded`` for the Payment row).
        """
        subscription_id = object_id(session.get('subscription'))
        if not subscription_id:
            return None

        subscription = normalize_subscription(stripe.Subscription.retrieve(subscription_id))
        user = self._user_by_customer(session.get('customer'))
        if user is None:
            user = self._link_user_from_metadata(session, subscription)
        if user and self._should_apply_subscription(user, subscription):
            self.subscription_manager.update_user_subscription(user.id, subscription, commit=commit)
        return user

    def _resolve_subscription_user(self, subscription: Dict[str, Any]) -> Optional[Any]:
        user = self._user_by_customer(subscription.get('customer'))
        if user is None:
            user = self._link_user_from_metadata(subscription, subscription)
        return user

    def _handle_subscription_created(self, subscription: Dict[str, Any], commit: bool = False) -> Optional[Any]:
        return self._apply_subscription_event(subscription, 'created', commit=commit)

    def _handle_subscription_updated(self, subscription: Dict[str, Any], commit: bool = False) -> Optional[Any]:
        return self._apply_subscription_event(subscription, 'updated', commit=commit)

    def _apply_subscription_event(self, subscription: Dict[str, Any], ledger_type: str,
                                  commit: bool = False) -> Optional[Any]:
        subscription = normalize_subscription(subscription)
        user = self._resolve_subscription_user(subscription)
        if not user:
            return None
        subscription = self._maybe_refetch_subscription(subscription)
        # Pre-update state for post-commit callbacks, so they can detect
        # transitions (trial -> active, cancel scheduled or undone).
        # Underscore attributes are not persisted by SQLAlchemy.
        user._prev_plan_status = getattr(user, 'plan_status', None)
        user._prev_cancel_at_period_end = bool(getattr(user, 'cancel_at_period_end', False))
        if self._should_apply_subscription(user, subscription):
            self.subscription_manager.update_user_subscription(user.id, subscription, commit=False)
            self._snapshot(user, ledger_type, subscription.get('id'), commit=commit)
            return user
        else:
            # Keep the history accurate for the subscription the event was
            # about, without touching the user's current-state fields.
            self._record_subscription_event(
                user=user,
                event_type=ledger_type,
                stripe_subscription_id=subscription.get('id'),
                plan_name=getattr(user, 'plan_name', None),
                plan_status=subscription.get('status'),
                current_period_start=from_stripe_ts(subscription.get('current_period_start')),
                current_period_end=from_stripe_ts(subscription.get('current_period_end')),
                cancel_at_period_end=subscription.get('cancel_at_period_end'),
                commit=commit,
            )
        # Ignored (stale or foreign) event: return no user, so post-commit
        # callbacks that guard on `if not user` do not apply it either.
        if commit:
            self.db.session.commit()
        return None

    def _handle_subscription_deleted(self, subscription: Dict[str, Any], commit: bool = False) -> Optional[Any]:
        """
        Handle customer.subscription.deleted.

        When the deleted subscription is not the user's current one (the
        customer already moved to a new subscription), the user's state is
        left alone and only the ledger records the cancellation.
        """
        subscription = normalize_subscription(subscription)
        user = self._resolve_subscription_user(subscription)
        if not user:
            return None

        deleted_id = subscription.get('id')
        current_id = getattr(user, 'stripe_subscription_id', None)
        # Stash the pre-cancel status BEFORE it is overwritten, so callbacks
        # can classify churn (trial vs paid). Underscore attributes are not
        # persisted by SQLAlchemy.
        user._prev_plan_status = user.plan_status

        if deleted_id and current_id != deleted_id:
            # Either the customer already moved to another subscription, or
            # no subscription is linked at all (canceled immediately through
            # /cancel, then maybe bought a one-time pass). Either way this
            # deletion must not touch the user's current access.
            logger.info(
                f"Subscription {deleted_id} deleted for user {user.id}, but the current "
                f"subscription is {current_id!r}; leaving current state untouched"
            )
            self._record_subscription_event(
                user=user, event_type='canceled', stripe_subscription_id=deleted_id,
                plan_name=user.plan_name, plan_status='canceled', commit=commit,
            )
            return None

        self.subscription_manager.update_user_subscription(user.id, subscription, commit=False)
        user.plan_status = 'canceled'
        self._snapshot(user, 'canceled', deleted_id, commit=False)
        user.stripe_subscription_id = None
        if commit:
            self.db.session.commit()
        return user

    def _record_subscription_event(self, *, user, event_type, stripe_subscription_id,
                                   plan_name=None, plan_status=None,
                                   current_period_start=None, current_period_end=None,
                                   cancel_at_period_end=None, commit=False):
        """
        Append a row to the subscription history ledger, if configured.

        A plain INSERT: redelivery of the same Stripe event is already
        prevented by the idempotency claim in _process_event_once, and
        distinct events describing overlapping state are each supposed to
        get a row.
        """
        if not self.subscription_event_model:
            return None

        event = self.subscription_event_model(
            user_id=user.id,
            stripe_subscription_id=stripe_subscription_id,
            event_type=event_type,
            plan_name=plan_name,
            plan_status=plan_status,
            current_period_start=current_period_start,
            current_period_end=current_period_end,
            cancel_at_period_end=cancel_at_period_end,
        )
        self.db.session.add(event)
        if commit:
            self.db.session.commit()
        logger.info(
            f"Recorded subscription event: user={user.id} type={event_type} "
            f"subscription={stripe_subscription_id!r} plan={plan_name!r} status={plan_status!r}"
        )
        return event

    # ------------------------------------------------------------------
    # Payments
    # ------------------------------------------------------------------

    def _upsert_payment_record(self, *, user, payment_intent_id, invoice_id, amount, currency,
                               status, payment_method=None, receipt_url=None, description=None,
                               commit=False):
        """
        Get-or-create a Payment row.

        One real payment fires both ``invoice.payment_succeeded`` and
        ``payment_intent.succeeded``, in either order, and under flexible
        billing the invoice may not name its PaymentIntent at all. So a row
        is matched by PaymentIntent id first and by invoice id second, always
        (before 0.3.0 the invoice id was only consulted when the event had no
        PaymentIntent, which duplicated rows whenever the invoice event
        arrived first).

        Updating an existing row:
        * a failed attempt that is retried and succeeds with a NEW
          PaymentIntent gets the new id (``failed -> succeeded``);
        * a late failure never downgrades a row that already succeeded;
        * a more specific description replaces only this package's own
          generic descriptions, never one the app or Stripe wrote.
        """
        if not self.payment_model:
            logger.info(
                f"No payment_model configured; skipping Payment record for "
                f"payment_intent={payment_intent_id!r} invoice={invoice_id!r}"
            )
            return None

        existing = self._find_payment(payment_intent_id=payment_intent_id, invoice_id=invoice_id)

        if existing is not None:
            prev_status = existing.status
            if prev_status == 'succeeded' and status == 'failed':
                logger.info(
                    f"Keeping succeeded Payment {getattr(existing, 'id', None)}: ignoring late failure "
                    f"for payment_intent={payment_intent_id!r} invoice={invoice_id!r}"
                )
            else:
                existing.status = status

            current_pi = getattr(existing, 'stripe_payment_intent_id', None)
            if payment_intent_id and current_pi != payment_intent_id:
                if not current_pi or (prev_status == 'failed' and status == 'succeeded'):
                    existing.stripe_payment_intent_id = payment_intent_id
            if invoice_id and not getattr(existing, 'stripe_invoice_id', None):
                existing.stripe_invoice_id = invoice_id
            if receipt_url:
                existing.receipt_url = receipt_url
            if payment_method and not getattr(existing, 'payment_method', None):
                existing.payment_method = payment_method
            if amount and not getattr(existing, 'amount', None):
                existing.amount = amount
            current_desc = getattr(existing, 'description', None)
            if description and current_desc != description and current_desc in _GENERIC_DESCRIPTIONS:
                # Fill an empty description with anything; replace one of our
                # own generic descriptions only with a specific one.
                if not current_desc or description not in _GENERIC_DESCRIPTIONS:
                    existing.description = description
            if commit:
                self.db.session.commit()
            return existing

        # user_id is NOT NULL on every Payment model in use. A customerless
        # one-time checkout with no metadata.user_id legitimately resolves no
        # user; skip the audit row rather than crash the webhook (the access
        # grant itself is handled by the app's checkout callback).
        if user is None:
            logger.warning(
                f"Skipping Payment record for payment_intent={payment_intent_id!r} "
                f"invoice={invoice_id!r}: no user could be resolved"
            )
            return None

        payment = self.payment_model(
            stripe_payment_intent_id=payment_intent_id,
            stripe_invoice_id=invoice_id,
            user_id=user.id,
            amount=amount or 0,
            currency=currency or 'usd',
            status=status,
            payment_method=payment_method,
            receipt_url=receipt_url,
            description=description,
        )
        self.db.session.add(payment)
        if commit:
            self.db.session.commit()
        logger.info(
            f"Recorded payment: payment_intent={payment_intent_id!r} "
            f"invoice={invoice_id!r} amount={amount} {currency} status={status}"
        )
        return payment

    def _find_payment(self, *, payment_intent_id=None, invoice_id=None):
        if not self.payment_model:
            return None
        query = self.payment_model.query
        if payment_intent_id:
            row = query.filter_by(stripe_payment_intent_id=payment_intent_id).first()
            if row is not None:
                return row
        if invoice_id:
            return query.filter_by(stripe_invoice_id=invoice_id).first()
        return None

    def _lookup_invoice_payment_intent(self, invoice_id: str) -> Optional[str]:
        """Ask Stripe which PaymentIntent paid an invoice (flexible billing).

        Webhook payloads do not include ``invoice.payments`` unless expanded,
        so for a one-time invoice this is the only exact way to tie the
        invoice to the Payment row created from ``payment_intent.succeeded``.
        Best effort: returns None on any error or on stripe-python versions
        without the InvoicePayment resource.
        """
        resource = getattr(stripe, 'InvoicePayment', None)
        if resource is None or not invoice_id or not stripe.api_key:
            return None
        try:
            page = as_plain(resource.list(invoice=invoice_id, limit=5))
        except Exception as e:
            logger.info(f"InvoicePayment lookup for {invoice_id} failed: {e}")
            return None
        fallback = None
        for entry in (page or {}).get('data') or []:
            payment = (entry or {}).get('payment') or {}
            pi_id = object_id(payment.get('payment_intent')) or object_id(entry.get('payment_intent'))
            if not pi_id:
                continue
            if entry.get('status') == 'paid' or entry.get('is_default'):
                return pi_id
            fallback = fallback or pi_id
        return fallback

    def _invoice_pi_for_dedupe(self, invoice: Dict[str, Any]) -> Optional[str]:
        """PaymentIntent for a subscription invoice, asking Stripe when the
        flexible-billing payload omits it. Without this, a renewal whose
        PaymentIntent carries no ``order_reference`` produced two rows (one
        keyed by PI, one by invoice). Skipped for $0 invoices (no PI exists)."""
        pi_id = invoice_payment_intent_id(invoice)
        if pi_id or not (invoice.get('amount_paid') or invoice.get('amount_due')):
            return pi_id
        if self._find_payment(invoice_id=invoice.get('id')) is not None:
            return None  # already recorded; the invoice id match is enough
        return self._lookup_invoice_payment_intent(invoice.get('id'))

    def _recent_unlinked_payment(self, user, amount, currency):
        """Most recent Payment for this user with this amount, a PaymentIntent and
        no invoice yet, created within the match window. Last-resort match
        for a one-time invoice whose PaymentIntent cannot be resolved."""
        model = self.payment_model
        if user is None or not model or not amount or not hasattr(model, 'created_at'):
            return None
        cutoff = datetime.utcnow() - _ONE_TIME_MATCH_WINDOW
        query = model.query.filter(
            model.user_id == user.id,
            model.stripe_invoice_id.is_(None),
            model.stripe_payment_intent_id.isnot(None),
            model.amount == amount,
            model.created_at >= cutoff,
        )
        if currency and hasattr(model, 'currency'):
            query = query.filter(model.currency == currency)
        return query.order_by(model.id.desc()).first()

    def _attach_one_time_invoice(self, user, invoice: Dict[str, Any], status: str, commit: bool = False):
        """
        Record a one-time invoice against the existing one-time Payment row.

        A one-time purchase with invoice creation enabled fires
        ``payment_intent.succeeded`` (which records the Payment) and
        ``invoice.payment_succeeded``. Before 0.3.0 the invoice event
        inserted a second row described as a subscription payment. Now the
        invoice id and hosted URL are attached to the existing row, and no
        row is created from the invoice alone: if the PaymentIntent event has
        not arrived yet it will create the row, and if it cannot be tied back
        we prefer a missing receipt link over a duplicate charge in the
        user's history.
        """
        if not self.payment_model:
            return None
        invoice_id = invoice.get('id')
        pi_id = invoice_payment_intent_id(invoice) or self._lookup_invoice_payment_intent(invoice_id)
        amount = invoice.get('amount_paid') if status == 'succeeded' else invoice.get('amount_due')
        currency = invoice.get('currency')

        row = self._find_payment(payment_intent_id=pi_id, invoice_id=invoice_id)
        if row is None and not pi_id:
            row = self._recent_unlinked_payment(user, amount, currency)

        if row is None:
            if pi_id and user is not None:
                # We know the exact PaymentIntent: create the row keyed by it
                # so payment_intent.succeeded finds it instead of duplicating.
                return self._upsert_payment_record(
                    user=user, payment_intent_id=pi_id, invoice_id=invoice_id,
                    amount=amount, currency=currency, status=status,
                    receipt_url=invoice.get('hosted_invoice_url'),
                    description=invoice.get('description') or (
                        'Invoice payment' if status == 'succeeded' else 'Invoice payment failed'),
                    commit=commit,
                )
            logger.info(
                f"One-time invoice {invoice_id} ({status}) has no matching Payment yet; "
                f"not creating a subscription-invoice row"
            )
            return None

        if invoice_id and not getattr(row, 'stripe_invoice_id', None):
            row.stripe_invoice_id = invoice_id
        if pi_id and not getattr(row, 'stripe_payment_intent_id', None):
            row.stripe_payment_intent_id = pi_id
        receipt = invoice.get('hosted_invoice_url')
        if receipt and not getattr(row, 'receipt_url', None):
            row.receipt_url = receipt
        if status == 'succeeded' and row.status == 'failed':
            row.status = 'succeeded'
        elif status == 'failed' and row.status not in ('succeeded',):
            row.status = 'failed'
        if commit:
            self.db.session.commit()
        return row

    def _sync_period_from_invoice(self, user, invoice: Dict[str, Any]):
        """Move ``current_period_end`` forward from a paid subscription invoice.

        ``invoice.payment_succeeded`` for a renewal can arrive before the
        matching ``customer.subscription.updated``. Only applies to the
        user's current subscription and only ever extends the period.
        """
        if user is None or not hasattr(user, 'current_period_end'):
            return
        sub_id = invoice_subscription_id(invoice)
        if not sub_id or getattr(user, 'stripe_subscription_id', None) != sub_id:
            return
        if not invoice.get('amount_paid'):
            return
        period_end = invoice_period_end(invoice)
        if period_end and (user.current_period_end is None or period_end > user.current_period_end):
            user.current_period_end = period_end

    def _handle_invoice_paid(self, invoice: Dict[str, Any], commit: bool = False) -> Optional[Any]:
        """
        Handle invoice.payment_succeeded.

        Subscription invoices (first invoice, renewals, prorations) record a
        Payment row and may move the billing period forward. One-time
        invoices only enrich the existing one-time Payment (see
        _attach_one_time_invoice); post-commit callbacks registered with
        ``subscription_invoices_only=True`` are skipped for them.
        """
        user = self._resolve_payment_user(invoice)
        kind = invoice_kind(invoice)

        if kind == 'one_time':
            self._attach_one_time_invoice(user, invoice, 'succeeded', commit=False)
            logger.info(f"One-time invoice {invoice.get('id')} paid (billing_reason={invoice.get('billing_reason')!r})")
        else:
            self._upsert_payment_record(
                user=user,
                payment_intent_id=self._invoice_pi_for_dedupe(invoice),
                invoice_id=invoice.get('id'),
                amount=invoice.get('amount_paid'),
                currency=invoice.get('currency'),
                status='succeeded',
                receipt_url=invoice.get('hosted_invoice_url'),
                description=invoice.get('description') or 'Subscription invoice payment',
                commit=False,
            )
            self._sync_period_from_invoice(user, invoice)
            logger.info(f"Invoice {invoice.get('id')} paid successfully")

        if commit:
            self.db.session.commit()
        return user

    def _handle_payment_intent_succeeded(self, payment_intent: Dict[str, Any], commit: bool = False) -> Optional[Any]:
        """
        Handle payment_intent.succeeded: the canonical event for a completed
        one-time payment. Also fires for subscription payments, which the
        PaymentIntent-then-invoice matching in _upsert_payment_record dedupes.
        """
        user = self._resolve_payment_user(payment_intent)

        self._upsert_payment_record(
            user=user,
            payment_intent_id=payment_intent.get('id'),
            invoice_id=payment_intent_invoice_id(payment_intent),
            amount=payment_intent.get('amount_received') or payment_intent.get('amount'),
            currency=payment_intent.get('currency'),
            status='succeeded',
            description=payment_intent.get('description'),
            commit=commit,
        )

        logger.info(f"PaymentIntent {payment_intent.get('id')} succeeded")
        return user

    def _handle_invoice_failed(self, invoice: Dict[str, Any], commit: bool = False) -> Optional[Any]:
        """
        Handle invoice.payment_failed.

        For one-time invoices nothing is described as a subscription
        failure; an existing one-time Payment is marked failed only if it
        had not already succeeded.
        """
        user = self._resolve_payment_user(invoice)
        kind = invoice_kind(invoice)

        if kind == 'one_time':
            self._attach_one_time_invoice(user, invoice, 'failed', commit=False)
        else:
            self._upsert_payment_record(
                user=user,
                payment_intent_id=self._invoice_pi_for_dedupe(invoice),
                invoice_id=invoice.get('id'),
                amount=invoice.get('amount_due'),
                currency=invoice.get('currency'),
                status='failed',
                description=invoice.get('description') or 'Subscription invoice payment failed',
                commit=False,
            )

        if commit:
            self.db.session.commit()
        logger.warning(f"Invoice {invoice.get('id')} payment failed (kind={kind})")
        return user
