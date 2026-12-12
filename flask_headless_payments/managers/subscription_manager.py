"""
flask_headless_payments.managers.subscription_manager
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Production-grade subscription manager with full extensibility
(hooks, events, retry/circuit-breaker, idempotency). The only
subscription manager in the package (see managers/__init__.py).
"""

import stripe
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from sqlalchemy.exc import SQLAlchemyError


def _from_stripe_ts(ts):
    """
    Convert a Stripe Unix timestamp to a naive UTC datetime.

    Stripe always sends timestamps in UTC. `datetime.fromtimestamp(ts)`
    (no tz) returns local time, which silently drifts when the server
    runs in a non-UTC timezone: period boundaries flip a day, trial_end
    appears in the past, etc. We convert via UTC and then strip tzinfo
    to keep the column type compatible with existing naive-DateTime
    schemas (the value itself is now UTC).
    """
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)

from flask_headless_payments.utils.retry import retry_with_backoff, with_circuit_breaker
from flask_headless_payments.stripe_compat import (
    as_plain,
    normalize_subscription,
    object_id,
    price_interval,
    request_options,
)
from flask_headless_payments.utils.monitoring import track_operation
from flask_headless_payments.extensibility import get_hook_manager, get_event_manager

logger = logging.getLogger(__name__)


def _json_safe(obj):
    """Recursively replace any Decimal in a (possibly nested) dict/list
    with str. See webhook_manager._json_safe for the full "Object of
    type Decimal is not JSON serializable" story (same stripe-python
    version drift, confirmed in production 2026-09-06)."""
    from decimal import Decimal
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def _as_plain_dict(obj):
    """Normalize a Stripe API object to a plain dict.

    Callers pass either a raw StripeObject (e.g. straight from
    stripe.Subscription.retrieve()/.modify()/.delete(), as
    routes/payments.py and webhook_manager.py both do) or an
    already-converted dict. Newer stripe-python releases dropped
    StripeObject's dict-compatible `.get()` (confirmed in production
    2026-09-06: every subscription sync crashed with "'get' is a dict
    method, but a Subscription is not a dict"), so this must run before
    any `.get()` call below. `.to_dict()` recursively converts nested
    StripeObjects/ListObjects too; _json_safe then handles the Decimal
    fields `.to_dict()` leaves behind.
    """
    if hasattr(obj, 'to_dict'):
        obj = obj.to_dict()
    return _json_safe(obj)


class SubscriptionManager:
    """
    Production-grade subscription manager with extensibility.
    
    Features:
    - ✅ Automatic retry with circuit breaker
    - ✅ Transaction handling with rollback
    - ✅ Idempotency support
    - ✅ Hook system for custom logic
    - ✅ Event system for notifications
    - ✅ Comprehensive error handling
    - ✅ Operation tracking
    
    Extension points:
    - Hooks: before_/after_ operations
    - Events: Published on state changes
    - Customizable via inheritance
    """
    
    def __init__(self, db, user_model, customer_model, payment_model, idempotency_manager=None,
                 config=None, plan_manager=None):
        """
        Initialize subscription manager.
        
        Args:
            db: SQLAlchemy database instance
            user_model: User model class
            customer_model: Customer model class
            payment_model: Payment model class
            idempotency_manager: IdempotencyManager instance (optional)
            config: app config (optional) for the Stripe key/version sent
                per request and PAYMENTSVC_APP_ID
            plan_manager: PlanManager (optional), used to map a price id to
                a plan when the price has no ``plan_name`` metadata
        """
        self.db = db
        self.user_model = user_model
        self.customer_model = customer_model
        self.payment_model = payment_model
        self.idempotency_manager = idempotency_manager
        self.config = config if config is not None else {}
        self.plan_manager = plan_manager
        
        # Get extension managers
        self.hook_manager = get_hook_manager()
        self.event_manager = get_event_manager()
    
    @property
    def stripe_opts(self) -> Dict[str, str]:
        """Per-request Stripe ``api_key`` / ``stripe_version``."""
        return request_options(self.config)

    def _customer_metadata(self, user_id) -> Dict[str, str]:
        meta = {'user_id': str(user_id)}
        app_id = self.config.get('PAYMENTSVC_APP_ID')
        if app_id:
            meta['app'] = str(app_id)
        return meta

    @track_operation('get_or_create_customer')
    @retry_with_backoff(max_retries=3)
    @with_circuit_breaker
    def get_or_create_customer(
        self,
        user_id: int,
        email: str,
        name: Optional[str] = None,
        idempotency_key: Optional[str] = None
    ) -> str:
        """
        Get existing Stripe customer or create new one.
        
        Extension points:
        - Hook: before_customer_create
        - Hook: after_customer_create
        - Hook: customer_create_failed
        - Event: customer.created
        
        Args:
            user_id: User ID
            email: Customer email
            name: Customer name (optional)
            idempotency_key: Idempotency key (optional)
            
        Returns:
            str: Stripe customer ID
            
        Raises:
            stripe.error.StripeError: If Stripe API fails
            SQLAlchemyError: If database operation fails
        """
        try:
            # Check idempotency first
            if self.idempotency_manager and idempotency_key:
                is_duplicate, cached_result = self.idempotency_manager.is_duplicate(idempotency_key)
                if is_duplicate and cached_result:
                    logger.info(f"Returning cached customer for user {user_id}")
                    return cached_result.get('customer_id')

            # Prefer user_model.stripe_customer_id (SubscriptionMixin) over
            # a separate Customer row when the field is present (see
            # core.py's skip_customer logic for why). `user` gets reused
            # below when creating a new customer, so this isn't wasted
            # even on the cold path.
            user = self.user_model.query.get(user_id)
            uses_user_field = user is not None and hasattr(user, 'stripe_customer_id')

            if uses_user_field:
                if user.stripe_customer_id:
                    logger.info(f"Found existing customer {user.stripe_customer_id} for user {user_id} (via user_model)")
                    return user.stripe_customer_id
            else:
                # Fallback: no stripe_customer_id on user_model, use the
                # separate Customer table as before.
                customer = self.customer_model.query.filter_by(user_id=user_id).first()
                if customer:
                    logger.info(f"Found existing customer {customer.stripe_customer_id} for user {user_id}")
                    return customer.stripe_customer_id

            # HOOK: before_customer_create
            self.hook_manager.trigger(
                'before_customer_create',
                user_id=user_id,
                email=email,
                name=name
            )
            
            # Create new customer in Stripe
            stripe_customer = stripe.Customer.create(
                email=email,
                name=name,
                metadata=self._customer_metadata(user_id),
                idempotency_key=idempotency_key,
                **self.stripe_opts,
            )
            
            # Save to database with transaction
            try:
                if uses_user_field:
                    user.stripe_customer_id = stripe_customer.id
                else:
                    customer = self.customer_model(
                        stripe_customer_id=stripe_customer.id,
                        user_id=user_id,
                        email=email,
                        name=name
                    )
                    self.db.session.add(customer)
                self.db.session.commit()  # Customer creation needs immediate commit for Stripe consistency
                
                # Save idempotency result
                if self.idempotency_manager and idempotency_key:
                    self.idempotency_manager.save_result(
                        idempotency_key,
                        {'customer_id': stripe_customer.id},
                        user_id
                    )
                
                # HOOK: after_customer_create
                self.hook_manager.trigger(
                    'after_customer_create',
                    user_id=user_id,
                    customer_id=stripe_customer.id
                )
                
                # EVENT: customer.created
                self.event_manager.publish(
                    'customer.created',
                    {
                        'user_id': user_id,
                        'customer_id': stripe_customer.id,
                        'email': email
                    }
                )
                
                logger.info(f"Created Stripe customer {stripe_customer.id} for user {user_id}")
                return stripe_customer.id
                
            except SQLAlchemyError as e:
                self.db.session.rollback()
                
                # HOOK: customer_create_failed
                self.hook_manager.trigger(
                    'customer_create_failed',
                    user_id=user_id,
                    error=str(e),
                    stripe_customer_id=stripe_customer.id
                )
                
                logger.error(f"Database error creating customer: {e}")
                # Self-healing: callers pass an idempotency_key, so a
                # retry of the same /checkout request will replay
                # Stripe's cached Customer response (same customer.id)
                # and we'll bind it to our DB on the second attempt.
                # No manual cleanup required as long as the caller retries.
                logger.warning(
                    f"Stripe customer {stripe_customer.id} created but DB save failed; "
                    f"will be re-bound on next retry via idempotency key"
                )
                raise
            
        except stripe.error.StripeError as e:
            # HOOK: customer_create_failed
            self.hook_manager.trigger(
                'customer_create_failed',
                user_id=user_id,
                error=str(e)
            )
            
            logger.error(f"Stripe error creating customer: {e}")
            raise
        except Exception as e:
            logger.error(f"Unexpected error creating customer: {e}")
            raise

    def recreate_stale_customer(self, user_id: int, email: str, name: Optional[str] = None) -> str:
        """
        Force-create a fresh Stripe customer and overwrite the stored
        record, for when Stripe rejects a customer_id we have on file
        with resource_missing ("No such customer").

        This happens whenever STRIPE_SECRET_KEY switches to a different
        Stripe account than the one a customer_id was originally created
        under. get_or_create_customer's DB-first lookup (above) has no
        way to know the stored id is now foreign to the active account
        until Stripe rejects it downstream. Confirmed in production
        2026-09-06: switching pdfcourt from a retired Stripe account to a
        new one broke checkout for every user who'd ever started a
        checkout under the old account, with a 400 "No such customer"
        that looked like a real bug until traced to this cause.

        Unlike get_or_create_customer, this always calls the Stripe API
        (no idempotency_key dedup); it should only run after Stripe
        has already told us the existing id is invalid, so there's
        nothing valid to replay.
        """
        stripe_customer = stripe.Customer.create(
            email=email,
            name=name,
            metadata=self._customer_metadata(user_id),
            **self.stripe_opts,
        )

        user = self.user_model.query.get(user_id)
        if user is not None and hasattr(user, 'stripe_customer_id'):
            user.stripe_customer_id = stripe_customer.id
        else:
            customer = self.customer_model.query.filter_by(user_id=user_id).first()
            if customer:
                customer.stripe_customer_id = stripe_customer.id
            else:
                customer = self.customer_model(
                    stripe_customer_id=stripe_customer.id,
                    user_id=user_id,
                    email=email,
                    name=name,
                )
                self.db.session.add(customer)
        try:
            self.db.session.commit()
        except Exception:
            self.db.session.rollback()
            raise
        logger.warning(
            f"Recreated stale Stripe customer for user {user_id}: {stripe_customer.id}"
        )
        return stripe_customer.id

    @track_operation('create_subscription')
    @retry_with_backoff(max_retries=3)
    @with_circuit_breaker
    def create_subscription(
        self,
        customer_id: str,
        price_id: str,
        trial_days: Optional[int] = None,
        metadata: Optional[Dict] = None,
        idempotency_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Create a new subscription.
        
        Extension points:
        - Hook: before_subscription_create
        - Hook: after_subscription_create
        - Hook: subscription_create_failed
        - Event: subscription.created
        
        Args:
            customer_id: Stripe customer ID
            price_id: Stripe price ID
            trial_days: Trial period in days (optional)
            metadata: Additional metadata (optional)
            idempotency_key: Idempotency key (optional)
            
        Returns:
            dict: Subscription object
            
        Raises:
            stripe.error.StripeError: If Stripe API fails
        """
        try:
            # HOOK: before_subscription_create
            self.hook_manager.trigger(
                'before_subscription_create',
                customer_id=customer_id,
                price_id=price_id,
                trial_days=trial_days
            )
            
            subscription_params = {
                'customer': customer_id,
                'items': [{'price': price_id}],
                'payment_behavior': 'default_incomplete',
                'expand': ['latest_invoice.payment_intent'],
            }
            
            if trial_days:
                subscription_params['trial_period_days'] = trial_days
            
            if metadata:
                subscription_params['metadata'] = metadata
            
            if idempotency_key:
                subscription_params['idempotency_key'] = idempotency_key
            
            subscription = stripe.Subscription.create(**subscription_params, **self.stripe_opts)
            
            # HOOK: after_subscription_create
            self.hook_manager.trigger(
                'after_subscription_create',
                subscription_id=subscription.id,
                customer_id=customer_id
            )
            
            # EVENT: subscription.created
            self.event_manager.publish(
                'subscription.created',
                {
                    'subscription_id': subscription.id,
                    'customer_id': customer_id,
                    'price_id': price_id,
                    'trial_days': trial_days
                }
            )
            
            logger.info(f"Created subscription {subscription.id} for customer {customer_id}")
            return subscription
            
        except stripe.error.StripeError as e:
            # HOOK: subscription_create_failed
            self.hook_manager.trigger(
                'subscription_create_failed',
                customer_id=customer_id,
                error=str(e)
            )
            
            logger.error(f"Stripe error creating subscription: {e}")
            raise
    
    @track_operation('update_user_subscription')
    def update_user_subscription(self, user_id: int, subscription_data: Dict[str, Any], commit: bool = True) -> None:
        """
        Update user's subscription information.
        
        Extension points:
        - Event: subscription.updated
        
        Args:
            user_id: User ID
            subscription_data: Subscription data from Stripe
            commit: Whether to commit the transaction (default True).
                    Set to False when called from webhook handler to allow
                    batching multiple operations in a single transaction.
            
        Raises:
            SQLAlchemyError: If database operation fails
        """
        # normalize_subscription backfills current_period_* from items[] and
        # folds flexible billing's cancel_at into cancel_at_period_end, so
        # this one write path is correct for both Stripe API shapes.
        subscription_data = normalize_subscription(subscription_data)
        try:
            user = self.user_model.query.get(user_id)
            if not user:
                logger.error(f"User {user_id} not found")
                return

            # Update subscription fields
            user.stripe_subscription_id = subscription_data.get('id')
            user.plan_status = subscription_data.get('status')
            user.cancel_at_period_end = bool(subscription_data.get('cancel_at_period_end', False))

            # Update period dates (Stripe sends UTC seconds; convert via UTC
            # so non-UTC servers don't drift the boundary).
            if subscription_data.get('current_period_start'):
                user.current_period_start = _from_stripe_ts(subscription_data['current_period_start'])
            if subscription_data.get('current_period_end'):
                user.current_period_end = _from_stripe_ts(subscription_data['current_period_end'])

            # Update trial dates
            if subscription_data.get('trial_start'):
                user.trial_start = _from_stripe_ts(subscription_data['trial_start'])
            if subscription_data.get('trial_end'):
                user.trial_end = _from_stripe_ts(subscription_data['trial_end'])

            resolved_plan, price, interval = self.resolve_plan(subscription_data)
            if resolved_plan:
                user.plan_name = resolved_plan
            self._record_price(user, price, interval)
            
            # Only commit if requested (allows batching in webhook handler)
            if commit:
                self.db.session.commit()
            
            # EVENT: subscription.updated
            self.event_manager.publish(
                'subscription.updated',
                {
                    'user_id': user_id,
                    'subscription_id': subscription_data.get('id'),
                    'status': subscription_data.get('status')
                }
            )
            
            logger.info(f"Updated subscription for user {user_id}")
            
        except SQLAlchemyError as e:
            if commit:
                self.db.session.rollback()
            logger.error(f"Database error updating subscription: {e}")
            raise
        except Exception as e:
            if commit:
                self.db.session.rollback()
            logger.error(f"Unexpected error updating subscription: {e}")
            raise
    
    def resolve_plan(self, subscription_data: Dict[str, Any]):
        """``(plan_name, price, interval)`` for a subscription payload.

        The plan comes from the price's ``plan_name`` metadata (every item is
        checked, so an add-on listed first does not hide the base plan) and,
        when no price carries it, from the plan config via
        ``PlanManager.plan_for_price_id``. Before 0.3.0 only the metadata was
        read, so a plan change in the Customer Portal to a price without that
        metadata never updated ``plan_name``.
        """
        items = ((subscription_data.get('items') or {}).get('data')) or []
        first_price = None
        config_plan = None
        config_price = None
        # PAYMENTSVC_PLAN_FROM_PRICE_CONFIG=False restores the 0.2.x rule
        # (price metadata only) for apps whose callbacks assign plan_name.
        use_config = self.plan_manager is not None and bool(
            self.config.get('PAYMENTSVC_PLAN_FROM_PRICE_CONFIG', True))
        for item in items:
            if not isinstance(item, dict):
                continue
            price = item.get('price') or item.get('plan') or {}
            if isinstance(price, str):
                price = {'id': price}
            if not isinstance(price, dict):
                continue
            if first_price is None:
                first_price = price
            price_meta = price.get('metadata') or {}
            meta_plan = price_meta.get('plan_name') if isinstance(price_meta, dict) else None
            if meta_plan:
                return meta_plan, price, self._interval_for(price)
            if config_plan is None and use_config:
                config_plan = self.plan_manager.plan_for_price_id(object_id(price))
                if config_plan:
                    config_price = price
        price = config_price or first_price
        return config_plan, price, self._interval_for(price)

    def _interval_for(self, price) -> Optional[str]:
        if not price:
            return None
        interval = price_interval(price)
        if not interval and self.plan_manager is not None:
            interval = self.plan_manager.interval_for_price_id(object_id(price))
        return interval

    @staticmethod
    def _record_price(user, price, interval):
        """Remember the price and interval under subscription_metadata['paymentsvc'].

        Reuses the mixin's existing JSON column (no schema change). Other
        keys in that column belong to the app and are kept as they are.
        """
        if not price or not hasattr(user, 'subscription_metadata'):
            return
        current = getattr(user, 'subscription_metadata', None)
        if current is not None and not isinstance(current, dict):
            return
        from flask_headless_payments.mixins.subscription import PAYMENTSVC_METADATA_KEY
        recorded = {'price_id': object_id(price), 'billing_interval': interval}
        if (current or {}).get(PAYMENTSVC_METADATA_KEY) == recorded:
            return
        updated = dict(current or {})
        updated[PAYMENTSVC_METADATA_KEY] = recorded
        # A new dict object, so SQLAlchemy sees the JSON change.
        user.subscription_metadata = updated

    def retrieve_subscription(self, subscription_id: str, expand=None) -> Dict[str, Any]:
        """The live subscription as a normalized plain dict."""
        kwargs = dict(self.stripe_opts)
        if expand:
            kwargs['expand'] = list(expand)
        return normalize_subscription(stripe.Subscription.retrieve(subscription_id, **kwargs))

    @track_operation('cancel_subscription')
    @retry_with_backoff(max_retries=3)
    @with_circuit_breaker
    def cancel_subscription(
        self,
        subscription_id: str,
        at_period_end: bool = True,
        idempotency_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Cancel a subscription.
        
        Extension points:
        - Hook: before_subscription_cancel
        - Hook: after_subscription_cancel
        - Event: subscription.cancelled
        
        Args:
            subscription_id: Stripe subscription ID
            at_period_end: Cancel at period end (True) or immediately (False)
            idempotency_key: Idempotency key (optional)
            
        Returns:
            dict: Canceled subscription object
            
        Raises:
            stripe.error.StripeError: If Stripe API fails
        """
        try:
            # HOOK: before_subscription_cancel
            self.hook_manager.trigger(
                'before_subscription_cancel',
                subscription_id=subscription_id,
                at_period_end=at_period_end
            )
            
            if at_period_end:
                subscription = stripe.Subscription.modify(
                    subscription_id,
                    cancel_at_period_end=True,
                    idempotency_key=idempotency_key,
                    **self.stripe_opts,
                )
                logger.info(f"Subscription {subscription_id} will cancel at period end")
            else:
                subscription = stripe.Subscription.delete(
                    subscription_id,
                    idempotency_key=idempotency_key,
                    **self.stripe_opts,
                )
                logger.info(f"Subscription {subscription_id} canceled immediately")
            
            # HOOK: after_subscription_cancel
            self.hook_manager.trigger(
                'after_subscription_cancel',
                subscription_id=subscription_id
            )
            
            # EVENT: subscription.cancelled
            self.event_manager.publish(
                'subscription.cancelled',
                {
                    'subscription_id': subscription_id,
                    'at_period_end': at_period_end
                }
            )
            
            return subscription
            
        except stripe.error.StripeError as e:
            logger.error(f"Stripe error canceling subscription: {e}")
            raise
    
    @track_operation('update_subscription')
    @retry_with_backoff(max_retries=3)
    @with_circuit_breaker
    def update_subscription(
        self,
        subscription_id: str,
        new_price_id: str,
        idempotency_key: Optional[str] = None,
        proration_behavior: Optional[str] = None,
        payment_behavior: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Update subscription to new price/plan.

        ``proration_behavior`` / ``payment_behavior`` default to
        ``PAYMENTSVC_UPGRADE_PRORATION_BEHAVIOR`` ('always_invoice') and
        ``PAYMENTSVC_UPGRADE_PAYMENT_BEHAVIOR`` ('pending_if_incomplete').
        With pending_if_incomplete a proration payment that fails leaves the
        subscription on its old price and the returned subscription carries
        ``pending_update``; callers must check it (see
        ``upgrade_payment_problem``) instead of assuming success.

        The returned subscription is a plain dict with ``latest_invoice``
        expanded.
        
        Extension points:
        - Hook: before_subscription_update
        - Hook: after_subscription_update
        - Event: plan.upgraded or plan.downgraded
        
        Args:
            subscription_id: Stripe subscription ID
            new_price_id: New Stripe price ID
            idempotency_key: Idempotency key (optional)
            
        Returns:
            dict: Updated subscription object
            
        Raises:
            stripe.error.StripeError: If Stripe API fails
        """
        try:
            # HOOK: before_subscription_update
            self.hook_manager.trigger(
                'before_subscription_update',
                subscription_id=subscription_id,
                new_price_id=new_price_id
            )
            
            # Get current subscription. Read it as a plain dict: on
            # stripe-python 12+ `subscription['items']` style access on a
            # StripeObject is unreliable, and attribute access `.items`
            # collides with the dict method of the same name.
            subscription = _as_plain_dict(stripe.Subscription.retrieve(subscription_id, **self.stripe_opts))
            items = ((subscription.get('items') or {}).get('data')) or []
            if not items:
                raise ValueError(f"Subscription {subscription_id} has no items to update")

            # Plans are single-item subscriptions; swap the price on the
            # first item (the historical behavior).
            target_item = items[0]

            proration = proration_behavior or self.config.get(
                'PAYMENTSVC_UPGRADE_PRORATION_BEHAVIOR') or 'always_invoice'
            payment = payment_behavior or self.config.get(
                'PAYMENTSVC_UPGRADE_PAYMENT_BEHAVIOR') or 'pending_if_incomplete'
            modify_kwargs = dict(
                items=[{
                    'id': target_item['id'],
                    'price': new_price_id,
                }],
                proration_behavior=proration,
                idempotency_key=idempotency_key,
                **self.stripe_opts,
            )
            if payment:
                modify_kwargs['payment_behavior'] = payment
            stripe.Subscription.modify(subscription_id, **modify_kwargs)

            # latest_invoice is expanded so the route can tell a failed
            # proration payment from a success without another call.
            updated_subscription = self.retrieve_subscription(subscription_id, expand=['latest_invoice'])
            
            # HOOK: after_subscription_update
            self.hook_manager.trigger(
                'after_subscription_update',
                subscription_id=subscription_id
            )
            
            # EVENT: plan.upgraded or plan.downgraded (users can determine which)
            self.event_manager.publish(
                'subscription.updated',
                {
                    'subscription_id': subscription_id,
                    'new_price_id': new_price_id
                }
            )
            
            logger.info(f"Updated subscription {subscription_id} to price {new_price_id}")
            
            return updated_subscription
            
        except stripe.error.StripeError as e:
            logger.error(f"Stripe error updating subscription: {e}")
            raise

    def upgrade_payment_problem(self, subscription: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Why a plan change did not go through, or None when it did.

        Returns ``{'code': 'requires_action' | 'payment_failed',
        'client_secret': ..., 'hosted_invoice_url': ..., 'invoice_id': ...}``.

        A failed payment shows up as ``pending_update`` (with
        ``payment_behavior='pending_if_incomplete'``) or, with other payment
        behaviors, as the subscription dropping to past_due / incomplete /
        unpaid with an open latest invoice.
        """
        subscription = as_plain(subscription) or {}
        invoice = subscription.get('latest_invoice')
        invoice = invoice if isinstance(invoice, dict) else {}
        pending = subscription.get('pending_update')
        unpaid_invoice = invoice.get('status') in ('open', 'uncollectible') and (
            invoice.get('amount_remaining') or invoice.get('amount_due'))
        degraded = subscription.get('status') in ('past_due', 'incomplete', 'unpaid') and unpaid_invoice
        if not pending and not degraded:
            return None

        problem = {
            'code': 'payment_failed',
            'client_secret': None,
            'hosted_invoice_url': invoice.get('hosted_invoice_url'),
            'invoice_id': invoice.get('id'),
        }
        from flask_headless_payments.stripe_compat import invoice_payment_intent_id
        pi_id = invoice_payment_intent_id(invoice)
        if pi_id:
            try:
                pi = as_plain(stripe.PaymentIntent.retrieve(pi_id, **self.stripe_opts)) or {}
            except stripe.error.StripeError as e:
                logger.warning(f"Could not read PaymentIntent {pi_id} for a failed plan change: {e}")
                pi = {}
            if pi.get('status') == 'requires_action':
                problem['code'] = 'requires_action'
                problem['client_secret'] = pi.get('client_secret')
        return problem

