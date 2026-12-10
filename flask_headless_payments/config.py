"""
flask_headless_payments.config
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Default configuration for Flask-PaymentSvc.
"""

DEFAULT_CONFIG = {
    # Core settings
    'PAYMENTSVC_URL_PREFIX': '/api/payments',
    'PAYMENTSVC_TABLE_PREFIX': 'paymentsvc',
    
    # Stripe settings
    'STRIPE_API_KEY': None,  # Must be set by user
    'STRIPE_WEBHOOK_SECRET': None,  # Must be set by user
    'STRIPE_API_VERSION': '2023-10-16',

    # Feature flags. PAYMENTSVC_ENABLE_USAGE_TRACKING is read by the
    # track_usage decorator (decorators.py). Removed PAYMENTSVC_ENABLE_TRIALS
    # and PAYMENTSVC_ENABLE_METERED_BILLING here 2026-09: neither was ever
    # read anywhere in the codebase; they implied toggleable behavior that
    # didn't exist.
    'PAYMENTSVC_ENABLE_USAGE_TRACKING': True,

    # Plan configuration
    'PAYMENTSVC_DEFAULT_CURRENCY': 'usd',
    'PAYMENTSVC_DEFAULT_TRIAL_DAYS': 14,

    # Frontend URLs (for redirects)
    'PAYMENTSVC_SUCCESS_URL': 'http://localhost:3000/success',
    'PAYMENTSVC_CANCEL_URL': 'http://localhost:3000/cancel',
    'PAYMENTSVC_RETURN_URL': 'http://localhost:3000/account',

    # Security
    # '*' is accepted for bearer-token apps but never combined with
    # credentials; cookie-auth apps must list origins (falls back to
    # AUTHSVC_CORS_ORIGINS when that is explicit). Applies to payment routes only.
    'PAYMENTSVC_CORS_ORIGINS': ['*'],
    # Origins allowed for client-supplied success_url / cancel_url /
    # return_url. Empty means derive from the URLs above, explicit CORS
    # origins and flask-headless-auth's redirect allowlists.
    'PAYMENTSVC_ALLOWED_REDIRECT_ORIGINS': [],
    # Client-supplied trial_days is ignored unless this is True, and even
    # then it can only shorten the server-side trial.
    'PAYMENTSVC_ALLOW_CLIENT_TRIAL_DAYS': False,
    # Reject /checkout with 409 when the user already has a live recurring
    # subscription (prevents double billing).
    'PAYMENTSVC_BLOCK_DUPLICATE_SUBSCRIPTIONS': True,
    # Re-read the subscription from Stripe on every customer.subscription.*
    # webhook so out-of-order events can never roll state back. Costs one
    # API call per event.
    'PAYMENTSVC_WEBHOOK_REFETCH_SUBSCRIPTIONS': False,
    # Register this package's app-wide JSON error handlers.
    'PAYMENTSVC_REGISTER_ERROR_HANDLERS': True,
}

