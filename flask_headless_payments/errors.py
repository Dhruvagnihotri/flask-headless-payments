"""
flask_headless_payments.errors
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Custom exceptions, the JSON error body helper, and error handlers.

Every JSON error this package returns has the same shape::

    {"error": str, "code": str, "message": str, "retryable": bool, ...extra}

``code`` is a stable snake_case machine code for clients to branch on.
``error`` keeps the value 0.2.x already shipped where there was one (for
example ``"User not found"``), so older clients keep working; for errors
added in 0.3.0 it is the same human readable text as ``message``.
"""

import logging
from typing import Any, Optional

import stripe
from flask import jsonify
from werkzeug.exceptions import HTTPException

logger = logging.getLogger(__name__)


def error_body(code: str, message: str, *, error: Optional[str] = None,
               retryable: bool = False, **extra: Any) -> dict:
    """Build the standard error body (see module docstring)."""
    body = {
        'error': error if error is not None else message,
        'code': code,
        'message': message,
        'retryable': bool(retryable),
    }
    body.update(extra)
    return body


def error_response(code: str, message: str, status: int = 400, *, error: Optional[str] = None,
                   retryable: bool = False, **extra: Any):
    """``(jsonify(error_body(...)), status)`` for returning from a view."""
    return jsonify(error_body(code, message, error=error, retryable=retryable, **extra)), status


def stripe_error_response(e):
    """JSON response for a Stripe error without leaking Stripe's own text.

    * connection / rate limit / API errors (and an open circuit): 503,
      ``service_unavailable``, retryable
    * card errors: 402, ``payment_failed`` with Stripe's customer-safe
      ``user_message``
    * authentication / permission errors (a bad or restricted key): 500,
      ``configuration_error``, logged at CRITICAL
    * anything else: 400, ``payment_provider_error`` with a generic message
    """
    if isinstance(e, (stripe.error.APIConnectionError, stripe.error.RateLimitError, stripe.error.APIError)):
        return error_response('service_unavailable', 'Payment provider temporarily unavailable', 503,
                              retryable=True)
    if isinstance(e, stripe.error.CardError):
        message = getattr(e, 'user_message', None) or 'Your card was declined'
        return error_response('payment_failed', message, 402,
                              decline_code=getattr(e, 'code', None))
    if isinstance(e, (stripe.error.AuthenticationError, stripe.error.PermissionError)):
        logger.critical(f"Stripe rejected this service's credentials: {type(e).__name__}")
        return error_response('configuration_error', 'Payment service is misconfigured', 500,
                              error='Payment service error')
    # Only CardError's user_message is customer-safe; on other errors
    # stripe-python fills it with the raw API message (object ids, params).
    return error_response('payment_provider_error', 'The payment provider rejected the request', 400,
                          error='Payment provider error')


class PaymentError(Exception):
    """Base exception for payment-related errors."""

    code = 'payment_error'

    def __init__(self, message: str, status_code: int = 500, payload=None, code: Optional[str] = None):
        super().__init__()
        self.message = message
        self.status_code = status_code
        self.payload = payload
        if code:
            self.code = code

    def to_dict(self):
        rv = dict(self.payload or ())
        rv.update(error_body(self.code, self.message, retryable=self.status_code >= 500))
        return rv


class StripeAPIError(PaymentError):
    """Stripe API error."""

    code = 'payment_provider_error'

    def __init__(self, message: str, stripe_error=None):
        super().__init__(message, status_code=502)
        self.stripe_error = stripe_error


class InvalidPlanError(PaymentError):
    """Invalid subscription plan."""

    code = 'invalid_plan'

    def __init__(self, plan_name: str):
        super().__init__(f"Invalid plan: {plan_name}", status_code=400)


class SubscriptionNotFoundError(PaymentError):
    """Subscription not found."""

    code = 'no_subscription'

    def __init__(self, user_id):
        super().__init__(f"No subscription found for user {user_id}", status_code=404)


class IdempotencyError(PaymentError):
    """Idempotency key conflict."""

    code = 'idempotency_conflict'

    def __init__(self, key: str):
        super().__init__(f"Idempotency key conflict: {key}", status_code=409)


def register_error_handlers(target, db_model=None):
    """
    Register JSON error handlers on a Flask app or Blueprint.

    PaymentSvc registers them on its own blueprint by default
    (``PAYMENTSVC_ERROR_HANDLER_SCOPE='blueprint'``), so the host app's 404,
    405 and 500 pages are left alone. ``'app'`` restores the pre-0.3.0
    app-wide registration.

    db_model: any db.Model subclass bound to the app's SQLAlchemy session
        (for example the user model). Every handler rolls the session back
        through it first; without that, one DB exception (a dropped
        connection) left the session failed for every later request on the
        worker until it restarted.

    Messages are generic. Stripe's raw error text is logged, never returned.
    """

    def _rollback_session():
        if db_model is None:
            return
        try:
            db_model.query.session.rollback()
        except Exception as rollback_error:
            # Never raise from inside an error handler.
            logger.error(f"Session rollback in error handler failed: {rollback_error}")

    @target.errorhandler(PaymentError)
    def handle_payment_error(error):
        _rollback_session()
        logger.error(f"Payment error: {error.message}")
        response = jsonify(error.to_dict())
        response.status_code = error.status_code
        return response

    @target.errorhandler(stripe.error.StripeError)
    def handle_stripe_error(error):
        # Covers CardError, RateLimitError, InvalidRequestError,
        # AuthenticationError, PermissionError, APIConnectionError, ...
        # with the same mapping the routes use.
        _rollback_session()
        logger.error(f"Unhandled Stripe error ({type(error).__name__}): {error}")
        return stripe_error_response(error)

    @target.errorhandler(HTTPException)
    def handle_http_exception(error):
        _rollback_session()
        code = (error.name or 'http_error').lower().replace(' ', '_')
        return error_response(code, error.description or error.name, error.code or 500, error=error.name)

    def _app_level_handler(error):
        """A handler the host app registered for this exception's type, if any.

        Blueprint handlers are consulted before app handlers, so this
        blueprint's catch-all would otherwise swallow exceptions the app (or
        an extension) already knows how to answer. The important case is
        flask-jwt-extended: a missing or expired JWT raises
        NoAuthorizationError / ExpiredSignatureError, whose app-level handlers
        return 401. Turning that into a 500 breaks every client's
        refresh-on-401 logic.
        """
        try:
            from flask import current_app
            handler = current_app._find_error_handler(error, [])
        except Exception:
            return None
        if handler is None or handler is handle_unexpected_error:
            return None
        if getattr(handler, '__name__', '') == 'handle_unexpected_error':
            return None  # our own app-scope registration
        return handler

    @target.errorhandler(Exception)
    def handle_unexpected_error(error):
        _rollback_session()
        delegate = _app_level_handler(error)
        if delegate is not None:
            return delegate(error)
        logger.exception(f"Unexpected error: {error}")
        return error_response('internal_error', 'An unexpected error occurred', 500,
                              error='Internal server error')

    logger.info("Payment error handlers registered" + (
        " (with DB session rollback)" if db_model is not None
        else " (no db_model: DB exceptions here will NOT roll back the session)"))
