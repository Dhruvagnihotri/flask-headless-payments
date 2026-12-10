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
from flask_headless_payments.stripe_compat import normalize_subscription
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
    
    def __init__(self, db, user_model, customer_model, payment_model, idempotency_manager=None):
        """
        Initialize subscription manager.
        
        Args:
            db: SQLAlchemy database instance
            user_model: User model class
            customer_model: Customer model class
            payment_model: Payment model class
            idempotency_manager: IdempotencyManager instance (optional)
        """
        self.db = db
        self.user_model = user_model
        self.customer_model = customer_model
        self.payment_model = payment_model
        self.idempotency_manager = idempotency_manager
        
        # Get extension managers
        self.hook_manager = get_hook_manager()
        self.event_manager = get_event_manager()
    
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
                metadata={'user_id': user_id},
                idempotency_key=idempotency_key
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
            metadata={'user_id': user_id},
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
            
            subscription = stripe.Subscription.create(**subscription_params)
            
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

            # Extract plan name from Stripe price metadata (if set).
            # Only overwrite if the metadata actually contains a non-empty
            # plan_name. Check every item, not just the first, so an add-on
            # item listed first does not hide the base plan.
            items = ((subscription_data.get('items') or {}).get('data')) or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                price_meta = (item.get('price') or {}).get('metadata') or {}
                meta_plan = price_meta.get('plan_name') if isinstance(price_meta, dict) else None
                if meta_plan:
                    user.plan_name = meta_plan
                    break
            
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
                    idempotency_key=idempotency_key
                )
                logger.info(f"Subscription {subscription_id} will cancel at period end")
            else:
                subscription = stripe.Subscription.delete(
                    subscription_id,
                    idempotency_key=idempotency_key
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
        idempotency_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Update subscription to new price/plan.
        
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
            subscription = _as_plain_dict(stripe.Subscription.retrieve(subscription_id))
            items = ((subscription.get('items') or {}).get('data')) or []
            if not items:
                raise ValueError(f"Subscription {subscription_id} has no items to update")

            # Plans are single-item subscriptions; swap the price on the
            # first item (the historical behavior).
            target_item = items[0]

            stripe.Subscription.modify(
                subscription_id,
                items=[{
                    'id': target_item['id'],
                    'price': new_price_id,
                }],
                proration_behavior='always_invoice',
                idempotency_key=idempotency_key
            )
            
            updated_subscription = stripe.Subscription.retrieve(subscription_id)
            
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

