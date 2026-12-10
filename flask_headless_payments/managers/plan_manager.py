"""
flask_headless_payments.managers.plan_manager
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Plan configuration and management.
"""

import logging
from typing import Dict, List, Optional, Any

logger = logging.getLogger(__name__)


class PlanManager:
    """Manages subscription plans and access control."""
    
    def __init__(self, plans: Dict[str, Dict[str, Any]]):
        """
        Initialize plan manager.
        
        Args:
            plans: Dictionary of plan configurations
                Example:
                {
                    'free': {
                        'name': 'Free',
                        'price_id': None,
                        'features': ['feature1', 'feature2'],
                        'limits': {'api_calls': 100}
                    },
                    'pro': {
                        'name': 'Pro',
                        'price_id': 'price_xxx',
                        'features': ['feature1', 'feature2', 'feature3'],
                        'limits': {'api_calls': 1000}
                    }
                }
        """
        self.plans = plans
        self._validate_plans()
    
    def _validate_plans(self):
        """Validate plan configuration."""
        if not self.plans:
            raise ValueError("Plans configuration is required")
        
        if 'free' not in self.plans:
            logger.warning("No 'free' plan defined. Consider adding a free tier.")
        
        for plan_name, plan_config in self.plans.items():
            if 'name' not in plan_config:
                raise ValueError(f"Plan '{plan_name}' missing 'name' field")
    
    def get_plan(self, plan_name: str) -> Optional[Dict[str, Any]]:
        """
        Get plan configuration.
        
        Args:
            plan_name: Plan name
            
        Returns:
            dict: Plan configuration or None
        """
        if not isinstance(plan_name, str):
            return None
        return self.plans.get(plan_name)

    def get_all_plans(self) -> Dict[str, Dict[str, Any]]:
        """
        Get all plans.
        
        Returns:
            dict: All plan configurations
        """
        return self.plans
    
    def plan_exists(self, plan_name: str) -> bool:
        """
        Check if plan exists.
        
        Args:
            plan_name: Plan name
            
        Returns:
            bool: True if plan exists
        """
        # Guard non-string input from JSON bodies: a list is unhashable and
        # would raise TypeError (a 500) instead of a clean "invalid plan".
        return isinstance(plan_name, str) and plan_name in self.plans

    def get_plan_features(self, plan_name: str) -> List[str]:
        """
        Get features for a plan.
        
        Args:
            plan_name: Plan name
            
        Returns:
            list: List of features
        """
        plan = self.get_plan(plan_name)
        return plan.get('features', []) if plan else []
    
    def has_feature(self, plan_name: str, feature: str) -> bool:
        """
        Check if plan has a specific feature.
        
        Args:
            plan_name: Plan name
            feature: Feature name
            
        Returns:
            bool: True if plan has feature
        """
        features = self.get_plan_features(plan_name)
        return feature in features
    
    def get_plan_limit(self, plan_name: str, limit_key: str) -> Optional[int]:
        """
        Get limit value for a plan.
        
        Args:
            plan_name: Plan name
            limit_key: Limit key (e.g., 'api_calls')
            
        Returns:
            int: Limit value or None
        """
        plan = self.get_plan(plan_name)
        if not plan:
            return None
        limits = plan.get('limits', {})
        return limits.get(limit_key)
    
    def compare_plans(self, plan1: str, plan2: str) -> int:
        """
        Compare two plans to determine hierarchy.
        
        Args:
            plan1: First plan name
            plan2: Second plan name
            
        Returns:
            int: -1 if plan1 < plan2, 0 if equal, 1 if plan1 > plan2
        """
        # Define plan hierarchy (customize as needed)
        hierarchy = list(self.plans.keys())
        
        try:
            idx1 = hierarchy.index(plan1)
            idx2 = hierarchy.index(plan2)
            
            if idx1 < idx2:
                return -1
            elif idx1 > idx2:
                return 1
            else:
                return 0
        except ValueError:
            return 0
    
    def is_upgrade(self, from_plan: str, to_plan: str) -> bool:
        """
        Check if changing plans is an upgrade.
        
        Args:
            from_plan: Current plan
            to_plan: Target plan
            
        Returns:
            bool: True if upgrade
        """
        return self.compare_plans(from_plan, to_plan) < 0
    
    def is_downgrade(self, from_plan: str, to_plan: str) -> bool:
        """
        Check if changing plans is a downgrade.
        
        Args:
            from_plan: Current plan
            to_plan: Target plan
            
        Returns:
            bool: True if downgrade
        """
        return self.compare_plans(from_plan, to_plan) > 0
    
    #: Keys checked, in order, for each billing interval. ``price_id`` is the
    #: documented key; ``stripe_price_id`` is a common alias in consumer configs.
    PRICE_KEYS = {
        'month': ('price_id', 'stripe_price_id', 'price_id_monthly', 'stripe_price_id_monthly'),
        'year': ('price_id_yearly', 'stripe_price_id_yearly', 'yearly_price_id'),
    }

    def get_price_id(self, plan_name: str, interval: str = 'month') -> Optional[str]:
        """
        Get the Stripe price ID for a plan and billing interval.

        Args:
            plan_name: Plan name
            interval: ``'month'`` (default, the historical behavior) or ``'year'``

        Returns:
            str: Stripe price ID or None
        """
        plan = self.get_plan(plan_name) if isinstance(plan_name, str) else None
        if not plan:
            return None
        for key in self.PRICE_KEYS.get(interval, ()):
            value = plan.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    def get_trial_days(self, plan_name: str) -> Optional[int]:
        """
        Plan-level trial length, if the plan config declares one.

        Reads ``plan['trial_days']`` or ``plan['metadata']['trial_days']``.
        Returns None when the plan does not say (callers then fall back to
        ``PAYMENTSVC_DEFAULT_TRIAL_DAYS``). ``0`` is a real answer: no trial.
        """
        plan = self.get_plan(plan_name) if isinstance(plan_name, str) else None
        if not plan:
            return None
        for raw in (plan.get('trial_days'), (plan.get('metadata') or {}).get('trial_days')):
            if raw is None or isinstance(raw, bool):
                continue
            try:
                return max(0, int(raw))
            except (TypeError, ValueError):
                logger.warning(f"Ignoring non-integer trial_days={raw!r} on plan '{plan_name}'")
        return None

    def all_price_ids(self) -> set:
        """Every Stripe price id configured on any plan, any interval."""
        ids = set()
        for plan in self.plans.values():
            for keys in self.PRICE_KEYS.values():
                for key in keys:
                    value = plan.get(key)
                    if isinstance(value, str) and value:
                        ids.add(value)
        return ids

    def plan_for_price_id(self, price_id: str) -> Optional[str]:
        """Name of the plan that owns a Stripe price id, or None."""
        if not price_id:
            return None
        for name, plan in self.plans.items():
            for keys in self.PRICE_KEYS.values():
                if any(plan.get(key) == price_id for key in keys):
                    return name
        return None

    def interval_for_price_id(self, price_id: str) -> Optional[str]:
        """``'month'`` / ``'year'`` for a recurring price from the plan config.

        Returns None for unknown prices and for one-time (``mode='payment'``)
        plans.
        """
        if not price_id:
            return None
        for plan in self.plans.values():
            if self.is_one_time(plan):
                continue
            for interval, keys in self.PRICE_KEYS.items():
                if any(plan.get(key) == price_id for key in keys):
                    return interval
        return None

    # ------------------------------------------------------------------
    # One-time products (0.3.0)
    # ------------------------------------------------------------------

    @staticmethod
    def is_one_time(plan) -> bool:
        """True for a plan config entry with ``mode: 'payment'``."""
        return isinstance(plan, dict) and plan.get('mode') == 'payment'

    def is_one_time_plan(self, plan_name: str) -> bool:
        return self.is_one_time(self.get_plan(plan_name))

    def access_days(self, plan_name: str) -> Optional[int]:
        """``access_days`` of a one-time plan, or None when it grants no period."""
        plan = self.get_plan(plan_name)
        if not self.is_one_time(plan):
            return None
        raw = plan.get('access_days')
        if raw is None or isinstance(raw, bool):
            return None
        try:
            days = int(raw)
        except (TypeError, ValueError):
            logger.warning(f"Ignoring non-integer access_days={raw!r} on plan '{plan_name}'")
            return None
        return days if days > 0 else None

    def granted_plan(self, plan_name: str) -> Optional[str]:
        """Plan name a one-time purchase grants (``grants_plan`` or its own id)."""
        plan = self.get_plan(plan_name)
        if not plan:
            return None
        return plan.get('grants_plan') or plan_name

    def billing_intervals(self, plan_name: str) -> List[str]:
        """Recurring intervals this plan can be bought with."""
        plan = self.get_plan(plan_name)
        if not plan or self.is_one_time(plan):
            return []
        return [interval for interval in ('month', 'year') if self.get_price_id(plan_name, interval)]

    #: Plan config keys that are safe to show to anyone.
    PUBLIC_FIELDS = (
        'name', 'display_name', 'description', 'features', 'limits',
        'price', 'amount', 'currency', 'interval',
        'price_yearly', 'amount_yearly', 'yearly_price',
        'access_days', 'grants_plan', 'popular', 'highlight', 'badge', 'metadata',
    )

    def public_plan(self, plan_name: str, extra_fields=(), expose_price_ids: bool = False) -> Dict[str, Any]:
        """Client-safe view of one plan (no price ids unless asked for)."""
        plan = self.get_plan(plan_name) or {}
        view: Dict[str, Any] = {'id': plan.get('id') or plan_name}
        for key in (*self.PUBLIC_FIELDS, *(extra_fields or ())):
            if key in plan:
                view[key] = plan[key]
        if 'price' not in view and 'amount' in view:
            view['price'] = view['amount']
        if 'amount' not in view and 'price' in view:
            view['amount'] = view['price']
        intervals = self.billing_intervals(plan_name)
        if self.is_one_time(plan):
            mode = 'payment'
        elif intervals:
            mode = 'subscription'
        else:
            mode = 'free'
        view['mode'] = mode
        view['billing_intervals'] = intervals
        view['trial_days'] = self.get_trial_days(plan_name) if mode == 'subscription' else 0
        if mode == 'subscription' and 'interval' not in view:
            view['interval'] = intervals[0]
        if expose_price_ids:
            for keys in self.PRICE_KEYS.values():
                for key in keys:
                    if plan.get(key):
                        view[key] = plan[key]
        return view

    def public_plans(self, extra_fields=(), expose_price_ids: bool = False) -> Dict[str, Dict[str, Any]]:
        return {name: self.public_plan(name, extra_fields, expose_price_ids) for name in self.plans}

