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
    # API version this package sends on its own Stripe calls (per request,
    # so the host app's own calls are not affected). It is also applied to
    # the global ``stripe.api_version`` when the host has not set one, as
    # before 0.3.0. ``PAYMENTSVC_STRIPE_API_VERSION`` takes precedence.
    'STRIPE_API_VERSION': '2023-10-16',
    'PAYMENTSVC_STRIPE_API_VERSION': None,
    # Set ``stripe.api_key`` / ``stripe.api_version`` globally when the host
    # app has not already set them (pre-0.3.0 behavior, which other code in
    # the host app may rely on). A value the host already set is never
    # overwritten. Every call this package makes passes its own key and
    # version per request either way.
    'PAYMENTSVC_SET_GLOBAL_STRIPE_CONFIG': True,
    # API version used only for the InvoicePayment lookup, which needs
    # 2025-03-31.basil or later. Used when the configured version is older.
    'PAYMENTSVC_INVOICE_PAYMENT_API_VERSION': '2025-03-31.basil',

    # Shared Stripe accounts: when set, customers and checkout sessions are
    # stamped with metadata.app=<value>, and webhook objects carrying a
    # different metadata.app are ignored.
    'PAYMENTSVC_APP_ID': None,
    # Without PAYMENTSVC_APP_ID: may metadata.user_id identify the user of a
    # PaymentIntent / invoice / Checkout Session whose Stripe customer is not
    # on file (Checkout created it moments ago)? True is the 0.2.x behavior.
    # False trusts metadata only on customerless objects.
    'PAYMENTSVC_TRUST_METADATA_USER_ID': True,

    # Feature flags. PAYMENTSVC_ENABLE_USAGE_TRACKING is read by the
    # track_usage decorator (decorators.py).
    'PAYMENTSVC_ENABLE_USAGE_TRACKING': True,

    # Plan configuration
    'PAYMENTSVC_DEFAULT_CURRENCY': 'usd',
    'PAYMENTSVC_DEFAULT_TRIAL_DAYS': 14,
    # Plan id reported as ``effective_plan`` when the user has no access.
    'PAYMENTSVC_FREE_PLAN_ID': 'free',
    # One trial per user: no trial at /checkout when the user already has
    # trial_start / trial_end set or the subscription ledger shows an
    # earlier subscription. A trial_days_resolver replaces this rule.
    'PAYMENTSVC_ONE_TRIAL_PER_USER': True,

    # Frontend URLs (for redirects). The localhost defaults are logged as
    # an error at startup outside debug/testing.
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
    # False: a disallowed client URL is dropped (logged) and the configured
    # default is used. True: the request is rejected with 400 invalid_redirect.
    'PAYMENTSVC_REJECT_INVALID_REDIRECTS': False,
    # Client-supplied trial_days is ignored unless this is True, and even
    # then it can only shorten the server-side trial.
    'PAYMENTSVC_ALLOW_CLIENT_TRIAL_DAYS': False,
    # Default for Checkout's "add promotion code" box. The client may send
    # allow_promotion_codes to override it per request.
    'PAYMENTSVC_ALLOW_PROMOTION_CODES': False,
    # Reject /checkout with 409 when the user already has a live (or
    # unpaid / incomplete) recurring subscription (prevents double billing).
    'PAYMENTSVC_BLOCK_DUPLICATE_SUBSCRIPTIONS': True,
    # Before creating a subscription Checkout Session, expire this user's
    # other open subscription sessions so two tabs cannot both complete.
    'PAYMENTSVC_EXPIRE_OPEN_CHECKOUTS': True,
    # When a second live subscription arrives for a user who already has a
    # different live one, cancel the new one immediately at Stripe (no
    # refund is issued). The duplicate is always logged at ERROR and sent
    # to 'paymentsvc.duplicate_subscription' callbacks.
    'PAYMENTSVC_AUTO_CANCEL_DUPLICATE_SUBSCRIPTIONS': False,
    # Re-read the subscription from Stripe on every customer.subscription.*
    # webhook so out-of-order events can never roll state back. Costs one
    # API call per event; falls back to the payload if the call fails.
    'PAYMENTSVC_WEBHOOK_REFETCH_SUBSCRIPTIONS': True,
    # When no price on a subscription carries plan_name metadata, set
    # plan_name from the plan config (PlanManager.plan_for_price_id). False
    # restores the 0.2.x rule (price metadata only) for apps whose callbacks
    # assign plan_name themselves and detect plan changes by comparing
    # against it. Callbacks can also read user._prev_plan_name.
    'PAYMENTSVC_PLAN_FROM_PRICE_CONFIG': True,
    # A failing post-commit callback marks the event for retry and returns
    # 500 so Stripe redelivers it; only the failed callbacks run again.
    'PAYMENTSVC_RETRY_FAILED_CALLBACKS': True,
    # Verify a one-time Checkout Session's line item price against the plan
    # config before granting access (one API call per paid session).
    'PAYMENTSVC_VERIFY_ONE_TIME_LINE_ITEMS': True,
    # Take back a package-granted one-time access period on a full refund /
    # on a dispute. Off by default; the Payment row is updated either way.
    'PAYMENTSVC_REVOKE_ACCESS_ON_REFUND': False,
    'PAYMENTSVC_REVOKE_ACCESS_ON_DISPUTE': False,
    # Days a past_due subscriber keeps access after current_period_end.
    # 0 means past_due loses access immediately (the historical behavior).
    'PAYMENTSVC_PAST_DUE_GRACE_DAYS': 0,
    # Non-recurring access (no stripe_subscription_id) ends at
    # current_period_end when that is set.
    'PAYMENTSVC_ENFORCE_ACCESS_EXPIRY': True,
    # /upgrade: Stripe proration and payment behavior. With
    # pending_if_incomplete a failed proration payment leaves the
    # subscription unchanged and /upgrade returns 402.
    'PAYMENTSVC_UPGRADE_PRORATION_BEHAVIOR': 'always_invoice',
    'PAYMENTSVC_UPGRADE_PAYMENT_BEHAVIOR': 'pending_if_incomplete',
    # /plans: extra plan config keys to expose, and whether to include
    # Stripe price ids (off: clients do not need them).
    'PAYMENTSVC_PUBLIC_PLAN_FIELDS': [],
    'PAYMENTSVC_PLANS_EXPOSE_PRICE_IDS': False,
    # Register this package's JSON error handlers. Scope 'blueprint'
    # (default) only covers the payments routes; 'app' is the pre-0.3.0
    # app-wide behavior.
    'PAYMENTSVC_REGISTER_ERROR_HANDLERS': True,
    'PAYMENTSVC_ERROR_HANDLER_SCOPE': 'blueprint',
}
