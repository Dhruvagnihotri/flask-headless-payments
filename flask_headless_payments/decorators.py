"""
flask_headless_payments.decorators
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Decorators for plan-based access control.
"""

from functools import wraps
from flask import jsonify, current_app
from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
import logging

from flask_headless_payments.errors import error_body

logger = logging.getLogger(__name__)


def _resolve_user(user_model, identity):
    """Resolve a User row from a JWT identity that may be a primary-key
    id OR an email string.

    `query.get(identity)` assumes identity is the primary key. That holds for
    some flask-jwt-extended setups, but this library is also used by apps
    (confirmed: pdfwhiz/pdfcourt) whose JWT identity is the user's email.
    query.get() on an email string either raises or silently returns None
    depending on backend/column types, so these decorators would 403/404
    every request rather than gate correctly. routes/payments.py already
    has to special-case this per-route; centralizing it here means any
    app using these decorators gets the right behavior automatically
    instead of rediscovering the same bug.
    """
    if identity is None:
        return None
    if isinstance(identity, str) and '@' in identity:
        return user_model.query.filter_by(email=identity).first()
    return user_model.query.get(identity)


def _current_user(payment_svc):
    """(user, error_response) for the signed-in user.

    Uses PaymentSvc's ``current_user_loader`` when one is configured;
    otherwise the flask-jwt-extended identity (id or email), as before.
    """
    loader = getattr(payment_svc, 'current_user_loader', None)
    if loader is not None:
        user = loader()
        if user is None:
            return None, (jsonify(error_body('unauthorized', 'Sign in to continue')), 401)
        return user, None
    verify_jwt_in_request()
    user = _resolve_user(payment_svc.user_model, get_jwt_identity())
    if user is None:
        return None, (jsonify(error_body('user_not_found', 'User not found')), 404)
    return user, None


def _service():
    payment_svc = current_app.extensions.get('paymentsvc')
    if not payment_svc:
        logger.error("PaymentSvc not initialized")
        return None, (jsonify(error_body('service_unavailable', 'Payment service not available',
                                         retryable=True)), 500)
    return payment_svc, None


def _has_access(user) -> bool:
    """Whether the user's plan currently grants paid access.

    Uses ``has_active_access()`` (0.3.0+) so one-time passes and manual
    grants keep passing plan gates after ``is_subscribed()`` was narrowed to
    mean "has a recurring Stripe subscription". Falls back to
    ``is_subscribed()`` for custom user models that only define that.
    """
    check = getattr(user, 'has_active_access', None) or getattr(user, 'is_subscribed', None)
    return bool(check()) if callable(check) else False


def requires_plan(*allowed_plans):
    """
    Decorator to require specific subscription plan(s).
    
    Usage:
        @app.route('/api/premium-feature')
        @jwt_required()
        @requires_plan('pro', 'enterprise')
        def premium_feature():
            return {'message': 'Premium content'}
    
    Args:
        *allowed_plans: Plan name(s) that are allowed to access the resource
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            payment_svc, failure = _service()
            if failure:
                return failure
            user, failure = _current_user(payment_svc)
            if failure:
                return failure
            
            # Check if user has subscription
            if not _has_access(user):
                return jsonify(error_body(
                    'subscription_required', 'This feature requires an active subscription',
                    error='Subscription required', required_plans=list(allowed_plans))), 403
            
            # Check if user's plan is in allowed plans
            if user.plan_name not in allowed_plans:
                return jsonify(error_body(
                    'insufficient_plan', f'This feature requires one of: {", ".join(allowed_plans)}',
                    error='Insufficient plan', current_plan=user.plan_name,
                    required_plans=list(allowed_plans))), 403
            
            # User has valid plan, proceed
            return fn(*args, **kwargs)
        
        return wrapper
    return decorator


def requires_active_subscription(fn):
    """
    Decorator to require any active subscription.
    
    Usage:
        @app.route('/api/subscriber-only')
        @jwt_required()
        @requires_active_subscription
        def subscriber_feature():
            return {'message': 'Subscriber content'}
    """
    @wraps(fn)
    def wrapper(*args, **kwargs):
        payment_svc, failure = _service()
        if failure:
            return failure
        user, failure = _current_user(payment_svc)
        if failure:
            return failure
        
        # Check if user has active subscription
        if not _has_access(user):
            return jsonify(error_body(
                'subscription_required', 'This feature requires an active subscription',
                error='Subscription required')), 403
        
        # User has active subscription, proceed
        return fn(*args, **kwargs)
    
    return wrapper


def requires_feature(feature_name: str):
    """
    Decorator to require a specific feature in the user's plan.
    
    Usage:
        @app.route('/api/advanced-feature')
        @jwt_required()
        @requires_feature('advanced_editing')
        def advanced_feature():
            return {'message': 'Advanced feature'}
    
    Args:
        feature_name: Feature name to check
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            payment_svc, failure = _service()
            if failure:
                return failure
            user, failure = _current_user(payment_svc)
            if failure:
                return failure
            
            # Check if user has subscription
            if not _has_access(user):
                return jsonify(error_body(
                    'subscription_required', f'Feature "{feature_name}" requires an active subscription',
                    error='Subscription required')), 403
            
            # Check if plan has the feature
            plan_manager = payment_svc.plan_manager
            if not plan_manager.has_feature(user.plan_name, feature_name):
                return jsonify(error_body(
                    'feature_not_available', f'Your plan does not include "{feature_name}"',
                    error='Feature not available', current_plan=user.plan_name)), 403
            
            # User has feature, proceed
            return fn(*args, **kwargs)
        
        return wrapper
    return decorator


def track_usage(action: str, quantity: int = 1):
    """
    Decorator that records usage after a successful request.

    Usage:
        @app.route('/api/convert-pdf')
        @jwt_required()
        @track_usage('pdf_conversion', quantity=1)
        def convert_pdf():
            return {'message': 'PDF converted'}

    With a usage_record_model configured (the default model is created
    automatically) and PAYMENTSVC_ENABLE_USAGE_TRACKING on, a UsageRecord
    row is written through ``PaymentSvc.record_usage`` when the view returns
    a non-error response. Before 0.3.0 this only logged. Tracking failures
    never fail the request.

    Args:
        action: Metric name to record
        quantity: Quantity to record (default: 1)
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            result = fn(*args, **kwargs)

            try:
                payment_svc = current_app.extensions.get('paymentsvc')
                if payment_svc and payment_svc.config.get('PAYMENTSVC_ENABLE_USAGE_TRACKING') \
                        and _status_of(result) < 400:
                    user, failure = _current_user(payment_svc)
                    if user is not None:
                        payment_svc.record_usage(user, action, quantity)
            except Exception as e:
                logger.error(f"Usage tracking failed: {e}")
                try:
                    current_app.extensions['paymentsvc'].db.session.rollback()
                except Exception:
                    pass

            return result

        return wrapper
    return decorator


def _status_of(result) -> int:
    if isinstance(result, tuple) and len(result) > 1 and isinstance(result[1], int):
        return result[1]
    return getattr(result, 'status_code', 200) or 200
