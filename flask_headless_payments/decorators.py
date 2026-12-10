"""
flask_headless_payments.decorators
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Decorators for plan-based access control.
"""

from functools import wraps
from flask import jsonify, current_app
from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
import logging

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
            # Verify JWT first
            verify_jwt_in_request()
            
            # Get current user ID from JWT
            user_id = get_jwt_identity()
            
            # Get payment service from app extensions
            payment_svc = current_app.extensions.get('paymentsvc')
            if not payment_svc:
                logger.error("PaymentSvc not initialized")
                return jsonify({'error': 'Payment service not available'}), 500
            
            # Get user
            user = _resolve_user(payment_svc.user_model, user_id)
            if not user:
                return jsonify({'error': 'User not found'}), 404
            
            # Check if user has subscription
            if not _has_access(user):
                return jsonify({
                    'error': 'Subscription required',
                    'message': 'This feature requires an active subscription',
                    'required_plans': list(allowed_plans)
                }), 403
            
            # Check if user's plan is in allowed plans
            if user.plan_name not in allowed_plans:
                return jsonify({
                    'error': 'Insufficient plan',
                    'message': f'This feature requires one of: {", ".join(allowed_plans)}',
                    'current_plan': user.plan_name,
                    'required_plans': list(allowed_plans)
                }), 403
            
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
        # Verify JWT first
        verify_jwt_in_request()
        
        # Get current user ID from JWT
        user_id = get_jwt_identity()
        
        # Get payment service from app extensions
        payment_svc = current_app.extensions.get('paymentsvc')
        if not payment_svc:
            logger.error("PaymentSvc not initialized")
            return jsonify({'error': 'Payment service not available'}), 500
        
        # Get user
        user = _resolve_user(payment_svc.user_model, user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404
        
        # Check if user has active subscription
        if not _has_access(user):
            return jsonify({
                'error': 'Subscription required',
                'message': 'This feature requires an active subscription'
            }), 403
        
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
            # Verify JWT first
            verify_jwt_in_request()
            
            # Get current user ID from JWT
            user_id = get_jwt_identity()
            
            # Get payment service from app extensions
            payment_svc = current_app.extensions.get('paymentsvc')
            if not payment_svc:
                logger.error("PaymentSvc not initialized")
                return jsonify({'error': 'Payment service not available'}), 500
            
            # Get user
            user = _resolve_user(payment_svc.user_model, user_id)
            if not user:
                return jsonify({'error': 'User not found'}), 404
            
            # Check if user has subscription
            if not _has_access(user):
                return jsonify({
                    'error': 'Subscription required',
                    'message': f'Feature "{feature_name}" requires an active subscription'
                }), 403
            
            # Check if plan has the feature
            plan_manager = payment_svc.plan_manager
            if not plan_manager.has_feature(user.plan_name, feature_name):
                return jsonify({
                    'error': 'Feature not available',
                    'message': f'Your plan does not include "{feature_name}"',
                    'current_plan': user.plan_name
                }), 403
            
            # User has feature, proceed
            return fn(*args, **kwargs)
        
        return wrapper
    return decorator


def track_usage(action: str, quantity: int = 1):
    """
    Decorator to track usage for metered billing.
    
    Usage:
        @app.route('/api/convert-pdf')
        @jwt_required()
        @track_usage('pdf_conversion', quantity=1)
        def convert_pdf():
            return {'message': 'PDF converted'}
    
    Args:
        action: Action name to track
        quantity: Quantity to track (default: 1)
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            # Execute the function first
            result = fn(*args, **kwargs)
            
            try:
                # Verify JWT
                verify_jwt_in_request()
                user_id = get_jwt_identity()
                
                # Get payment service
                payment_svc = current_app.extensions.get('paymentsvc')
                if payment_svc and payment_svc.config.get('PAYMENTSVC_ENABLE_USAGE_TRACKING'):
                    # Track usage in background
                    # You can implement actual usage tracking here
                    logger.info(f"Tracked usage: user={user_id}, action={action}, quantity={quantity}")
            except Exception as e:
                # Don't fail the request if usage tracking fails
                logger.error(f"Usage tracking failed: {e}")
            
            return result
        
        return wrapper
    return decorator

