"""
flask_headless_payments.mixins.subscription
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Subscription mixin for User model.

Uses SQLAlchemy's declared_attr pattern so columns are automatically
created when the mixin is inherited - no manual column definition needed.
"""

from datetime import datetime, timedelta
from sqlalchemy import Column, String, DateTime, Boolean, JSON
from sqlalchemy.orm import declared_attr

from flask_headless_payments.stripe_compat import ACCESS_GRANTING_STATUSES

#: Key inside ``subscription_metadata`` where this package records the
#: subscription's price and billing interval. App keys are left alone.
PAYMENTSVC_METADATA_KEY = 'paymentsvc'


def _config():
    try:
        from flask import current_app, has_app_context
        if has_app_context():
            return current_app.config
    except Exception:  # pragma: no cover - flask always importable here
        pass
    return {}


def _config_int(key, default):
    try:
        return int(_config().get(key, default) or 0)
    except (TypeError, ValueError):
        return default


def _config_bool(key, default):
    value = _config().get(key, default)
    return default if value is None else bool(value)


def _resolve_plan_manager(plan_manager=None):
    if plan_manager is not None:
        return plan_manager
    try:
        from flask import current_app, has_app_context
        if has_app_context():
            svc = current_app.extensions.get('paymentsvc')
            return getattr(svc, 'plan_manager', None)
    except Exception:  # pragma: no cover
        pass
    return None


def _iso_utc(value):
    return value.isoformat() + 'Z' if value is not None else None


def subscription_contract_fields(user, plan_manager=None):
    """``billing_interval``, ``effective_plan``, ``access_expires_at`` and
    ``entitlements`` for /subscription (react-headless-payments contract).

    Works for any user object with the SubscriptionMixin columns.
    """
    plan_manager = _resolve_plan_manager(plan_manager)
    free_plan = _config().get('PAYMENTSVC_FREE_PLAN_ID') or 'free'

    check = getattr(user, 'has_active_access', None)
    has_access = bool(check()) if callable(check) else False
    plan_name = getattr(user, 'plan_name', None) or free_plan
    effective = plan_name if has_access else free_plan
    has_sub = bool(getattr(user, 'stripe_subscription_id', None))

    interval = None
    if has_sub:
        meta = getattr(user, 'subscription_metadata', None)
        recorded = meta.get(PAYMENTSVC_METADATA_KEY) if isinstance(meta, dict) else None
        if isinstance(recorded, dict):
            interval = recorded.get('billing_interval')
            if not interval and plan_manager is not None:
                interval = plan_manager.interval_for_price_id(recorded.get('price_id'))
        if not interval and plan_manager is not None:
            # Nothing recorded yet (subscribed before 0.3.0): a plan with a
            # single recurring price can only be on that interval.
            intervals = plan_manager.billing_intervals(plan_name)
            if len(intervals) == 1:
                interval = intervals[0]

    expires = None
    if has_access and not has_sub:
        expires = _iso_utc(getattr(user, 'current_period_end', None))

    entitlements = []
    if plan_manager is not None:
        entitlements = list(plan_manager.get_plan_features(effective) or [])

    return {
        'billing_interval': interval,
        'effective_plan': effective,
        'access_expires_at': expires,
        'entitlements': entitlements,
    }


class SubscriptionMixin:
    """
    Mixin to add subscription capabilities to User model.
    
    Columns are automatically created when you inherit this mixin.
    No need to manually define subscription columns.
    
    Example:
        class User(db.Model, SubscriptionMixin):
            id = db.Column(db.Integer, primary_key=True)
            email = db.Column(db.String(255), unique=True)
            # subscription columns are automatically added!
    """
    
    # Stripe customer fields - using declared_attr for proper column creation
    @declared_attr
    def stripe_customer_id(cls):
        return Column(String(255), unique=True, index=True)
    
    @declared_attr
    def stripe_subscription_id(cls):
        return Column(String(255), index=True)
    
    @declared_attr
    def plan_name(cls):
        return Column(String(50), default='free')
    
    @declared_attr
    def plan_status(cls):
        return Column(String(50), default='active')
    
    @declared_attr
    def current_period_start(cls):
        return Column(DateTime)
    
    @declared_attr
    def current_period_end(cls):
        return Column(DateTime)
    
    @declared_attr
    def cancel_at_period_end(cls):
        return Column(Boolean, default=False)
    
    # Trial fields
    @declared_attr
    def trial_start(cls):
        return Column(DateTime)
    
    @declared_attr
    def trial_end(cls):
        return Column(DateTime)
    
    # Metadata
    @declared_attr
    def subscription_metadata(cls):
        return Column(JSON)
    
    # Access model (0.3.0)
    # ------------------
    # Before 0.3.0 ``is_subscribed()`` returned ``plan_status in
    # ('active', 'trialing')``. That status is also what apps set for
    # non-recurring grants (a one-time 24h pass, a promo trial with no card,
    # an admin comp), so a pass holder looked exactly like a paying
    # subscriber: pricing pages said "your current subscription" and
    # ``/checkout/status`` said "Your pro subscription is active".
    #
    # The two questions are now separate:
    #   has_active_access()  -> may this user use paid features right now?
    #                           (the old is_subscribed meaning; used by the
    #                           decorators and has_plan/has_any_plan)
    #   is_subscribed()      -> does this user have a live recurring Stripe
    #                           subscription? (stripe_subscription_id set and
    #                           status active/trialing)
    # access_type() names the combination for clients.

    def has_active_access(self):
        """True when the user may use paid features right now.

        * ``active`` / ``trialing`` with a linked subscription: yes.
        * ``active`` / ``trialing`` without one (a one-time pass, an admin
          grant) needs a non-free plan, and ends at ``current_period_end``
          when that is set (``PAYMENTSVC_ENFORCE_ACCESS_EXPIRY``, default on).
        * ``past_due`` with a linked subscription keeps access for
          ``PAYMENTSVC_PAST_DUE_GRACE_DAYS`` after ``current_period_end``
          (default 0: no grace, the historical behavior).
        """
        status = self.plan_status
        has_sub = bool(getattr(self, 'stripe_subscription_id', None))
        if status == 'past_due' and has_sub:
            grace = _config_int('PAYMENTSVC_PAST_DUE_GRACE_DAYS', 0)
            end = getattr(self, 'current_period_end', None)
            return bool(grace > 0 and end is not None and datetime.utcnow() < end + timedelta(days=grace))
        if not status or status not in ACCESS_GRANTING_STATUSES:
            return False
        if has_sub:
            return True
        # plan_status defaults to 'active' for every new user, so a status
        # alone is not paid access: require a non-free plan.
        if (self.plan_name or 'free') == 'free':
            return False
        end = getattr(self, 'current_period_end', None)
        if end is not None and _config_bool('PAYMENTSVC_ENFORCE_ACCESS_EXPIRY', True):
            return datetime.utcnow() < end
        return True

    def has_recurring_subscription(self):
        """True when a live recurring Stripe subscription backs the access."""
        return bool(getattr(self, 'stripe_subscription_id', None)) and self.has_active_access()

    def is_subscribed(self):
        """True only for a live recurring Stripe subscription (active or trialing).

        One-time purchases, manual grants and card-less trials return False
        here; use ``has_active_access()`` for "can use paid features".
        """
        return self.has_recurring_subscription()

    def access_type(self):
        """Describe the user's access for clients.

        Returns one of:
            ``'subscription'``   live recurring subscription (active)
            ``'trial'``          trialing, with or without a Stripe subscription
            ``'non_recurring'``  access without a recurring subscription
                                 (one-time pass, admin grant)
            ``'past_due'``       recurring subscription in dunning (no access)
            ``'none'``           no paid access
        """
        status = self.plan_status
        has_sub = bool(getattr(self, 'stripe_subscription_id', None))
        if status == 'trialing':
            return 'trial'
        if status == 'active':
            if has_sub:
                return 'subscription'
            if self.has_active_access():
                return 'non_recurring'
            return 'none'
        if status == 'past_due' and has_sub:
            return 'past_due'
        return 'none'

    def is_on_trial(self):
        """Check if user is on trial."""
        if not self.trial_end:
            return False
        return datetime.utcnow() < self.trial_end and self.plan_status == 'trialing'

    def has_plan(self, plan_name):
        """Check if user currently has access on a specific plan."""
        if not self.has_active_access():
            return False
        return self.plan_name == plan_name

    def has_any_plan(self, plan_names):
        """Check if user currently has access on any of the specified plans."""
        if not self.has_active_access():
            return False
        return self.plan_name in plan_names

    def subscription_active(self):
        """True when a recurring subscription is live and inside its paid period."""
        if not self.is_subscribed():
            return False
        if not self.current_period_end:
            return False
        return datetime.utcnow() < self.current_period_end
    
    def days_until_renewal(self):
        """Get days until subscription renewal."""
        if not self.current_period_end:
            return None
        delta = self.current_period_end - datetime.utcnow()
        return max(0, delta.days)
    
    def to_subscription_dict(self, plan_manager=None):
        """Convert subscription info to dictionary.

        ``plan_manager`` (optional) supplies the plan config for
        ``effective_plan`` / ``entitlements``; defaults to the app's PaymentSvc.
        """
        data = {
            'stripe_customer_id': self.stripe_customer_id,
            'stripe_subscription_id': self.stripe_subscription_id,
            'plan_name': self.plan_name,
            'plan_status': self.plan_status,
            'current_period_start': self.current_period_start.isoformat() if self.current_period_start else None,
            'current_period_end': self.current_period_end.isoformat() if self.current_period_end else None,
            'cancel_at_period_end': self.cancel_at_period_end,
            'trial_start': self.trial_start.isoformat() if self.trial_start else None,
            'trial_end': self.trial_end.isoformat() if self.trial_end else None,
            'is_subscribed': self.is_subscribed(),
            'has_recurring_subscription': self.has_recurring_subscription(),
            'has_active_access': self.has_active_access(),
            'access_type': self.access_type(),
            'is_on_trial': self.is_on_trial(),
            'days_until_renewal': self.days_until_renewal(),
        }
        data.update(subscription_contract_fields(self, plan_manager))
        return data
    
    def __repr__(self):
        return f'<Subscription plan={self.plan_name} status={self.plan_status}>'

