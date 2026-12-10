# Changelog

## 0.3.0

### Fixed
- **One-time invoices treated as subscription renewals.** `invoice.payment_succeeded` / `invoice.payment_failed` for a one-time purchase (`billing_reason='manual'`, no subscription, `invoice_item_details` lines) no longer insert a "Subscription invoice payment" row. The invoice id and hosted URL are attached to the existing one-time Payment, resolving the PaymentIntent through `invoice.payments` or the InvoicePayment API when the payload lacks it.
- **Stripe flexible billing (`2025-03-31+`) payloads.** Periods from `items.data[]`, `cancel_at` as cancel-at-period-end, `invoice.parent.subscription_details`, `invoice.payments`, and `payment_details.order_reference` are all read. Handlers and post-commit callbacks receive normalized payloads.
- **Payment dedupe.** Rows are matched by PaymentIntent and then invoice id, in both event orders, so the second event no longer creates a duplicate row. A failed attempt that is retried with a new PaymentIntent is updated in place (`failed -> succeeded`), a late failure never downgrades a succeeded row, and app-written descriptions are not overwritten.
- **Out-of-order and foreign subscription events.** Deleting an old subscription no longer cancels the user's new one. A non-live update for another subscription is ignored, and a late `updated: active` after `deleted` no longer resurrects the subscription (when the ledger is enabled). Subscriptions that arrive before the customer is bound are linked via `metadata.user_id`, but only when they use a configured price (this protects shared Stripe accounts).
- **Renewal invoice before `customer.subscription.updated`** now moves `current_period_end` forward. It ignores proration credit lines and `$0` invoices.
- **Webhook concurrency.** The event row is claimed with a flush before handlers run. An IntegrityError from a concurrent duplicate is reported as success once the other worker has processed it. Lock wait timeouts and lost connections are retried as well as deadlocks.
- **Poisoned sessions.** A failing post-commit callback now rolls the session back. Routes roll back on every error path.
- **`/checkout` security.**
  - Client `trial_days` is ignored. The trial comes from the plan or `PAYMENTSVC_DEFAULT_TRIAL_DAYS`, and `0` now really means no trial.
  - `success_url`, `cancel_url` and the portal `return_url` are restricted to allowed origins.
  - Checkout returns 409 when the user already has a live subscription.
  - A non-object JSON body or a non-string plan returns 400 instead of 500.
- **CORS.** Payments CORS is scoped to the payments URL prefix instead of the whole app. A wildcard origin is never combined with credentials. A wildcard default falls back to explicit `AUTHSVC_CORS_ORIGINS`.
- **Circuit breaker.** Only transient errors (connection, API, rate limit) count toward opening it. Card declines and invalid requests no longer black out Stripe for every user. While open it raises `CircuitOpenError` (a 503) without retry sleeps.
- **Retries and idempotency.** Retries no longer duplicate Stripe objects: one idempotency key is generated per logical call and reused across attempts. Cancel and upgrade keys are bucketed in 10 minute windows, so repeating an action later is not swallowed by Stripe's 24h idempotency cache.
- **`/cancel`.** `"at_period_end": "false"` (a string) is parsed correctly. An immediate cancel clears `stripe_subscription_id` right away.
- **Stripe errors.** Outages, rate limits and an open circuit return 503. Card errors return 402 with Stripe's customer-safe message. Raw Stripe error text is no longer returned to clients.
- **`update_subscription`** reads the subscription as a plain dict, so it works on stripe-python 12+.

### Changed (behavior)
- `SubscriptionMixin.is_subscribed()` now means a **live recurring Stripe subscription** (`stripe_subscription_id` set and status `active`/`trialing`). The previous meaning is `has_active_access()`, which `has_plan()`, `has_any_plan()` and all decorators now use, so one-time passes and manual grants still pass plan gates. `to_subscription_dict()` adds `has_active_access`, `has_recurring_subscription` and `access_type`.
- `/checkout/status` checks the Checkout Session first when a `session_id` is given, and requires a positive ownership match (customer id or `metadata.user_id`). It adds `access_type` and `is_recurring`. `has_subscription` means a live recurring subscription.
- `has_active_access()` requires a linked subscription or a non-free plan. `plan_status` defaults to `'active'` for every new user, so a status alone no longer counts as paid access. A free user with the default status now fails `@requires_active_subscription`; a subscriber whose price has no `plan_name` metadata still passes.
- Subscription events that the package ignores (another subscription's non-live update, a late update for an already-canceled subscription, or a deletion of a subscription that is not the user's current one, including when none is linked) reach post-commit callbacks with `user=None`. Callbacks that guard on `if not user` therefore do not apply them either. The ledger still records them.
- Subscription invoices whose flexible-billing payload omits the PaymentIntent are resolved through the InvoicePayment API before dedupe, so a renewal whose PaymentIntent has no `order_reference` no longer records two rows.
- Checkout metadata `user_id` is sent as a string (Stripe stores metadata as strings anyway).

### Added
- `stripe_compat` helpers, exported from the package root: `invoice_kind`, `is_subscription_invoice`, `is_non_subscription_invoice`, `invoice_subscription_id`, `invoice_payment_intent_id`, `invoice_period_end`, `payment_intent_invoice_id`, `subscription_period`, `subscription_cancel_schedule`, `normalize_event_object`.
- `register_post_commit_callback(..., subscription_invoices_only=True)`.
- `customer.subscription.created` / `updated` callbacks receive the user with `_prev_plan_status` and `_prev_cancel_at_period_end` set, as `deleted` already did, so transitions (trial to active, cancel scheduled or undone) can be detected.
- `PaymentSvc(trial_days_resolver=..., checkout_guard=...)`.
- `billing_interval` (`month` / `year`) on `/checkout` and `/upgrade`. `PlanManager.get_price_id(plan, interval)`, `get_trial_days`, `all_price_ids` and `plan_for_price_id` were added to support it.
- Config: `PAYMENTSVC_ALLOWED_REDIRECT_ORIGINS`, `PAYMENTSVC_ALLOW_CLIENT_TRIAL_DAYS`, `PAYMENTSVC_BLOCK_DUPLICATE_SUBSCRIPTIONS`, `PAYMENTSVC_WEBHOOK_REFETCH_SUBSCRIPTIONS`, `PAYMENTSVC_REGISTER_ERROR_HANDLERS`.

### Packaging
- The version is single-sourced from `flask_headless_payments/__version__.py`.
- Tests moved to `tests/`. `test_app.py` (a demo server) is no longer collected by pytest.

No schema changes: no columns were added to any mixin or default model.
