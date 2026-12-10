# Flask-Headless-Payments

**Modern, headless payment integration for Flask APIs. Stripe subscriptions + webhooks + plan management in one line.**

[![PyPI version](https://badge.fury.io/py/flask-headless-payments.svg)](https://badge.fury.io/py/flask-headless-payments)
[![Python 3.8+](https://img.shields.io/badge/python-3.8+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

## ✨ Features

- ✅ **Drop-in Integration** - Add payments to any Flask app in minutes
- ✅ **Stripe Checkout** - Pre-built checkout sessions with trial support
- ✅ **Subscription Management** - Upgrade, downgrade, cancel subscriptions
- ✅ **Customer Portal** - Self-service billing management
- ✅ **Webhook Handling** - Automatic event processing with extensibility
- ✅ **Plan-Based Access Control** - Decorators to protect routes by plan
- ✅ **Usage Tracking** - Built-in metered billing support
- ✅ **Headless Architecture** - Perfect for SPAs, mobile apps, and APIs
- ✅ **Works with flask-headless-auth** - Seamless integration with authentication

## 🚀 Quick Start

### Installation

```bash
pip install flask-headless-payments
```

### Basic Setup (5 minutes)

```python
from flask import Flask
from flask_headless_auth import AuthSvc
from flask_headless_payments import PaymentSvc

app = Flask(__name__)

# Configure
app.config['SECRET_KEY'] = 'your-secret-key'
app.config['JWT_SECRET_KEY'] = 'your-jwt-secret'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///app.db'

# Stripe configuration
app.config['STRIPE_API_KEY'] = 'sk_test_...'
app.config['STRIPE_WEBHOOK_SECRET'] = 'whsec_...'

# Initialize auth (required)
auth = AuthSvc(app)

# Initialize payments
payments = PaymentSvc(
    app,
    plans={
        'free': {
            'name': 'Free',
            'price_id': None,
            'features': ['basic_features'],
            'limits': {'api_calls': 100}
        },
        'pro': {
            'name': 'Pro',
            'price_id': 'price_1234567890',  # From Stripe Dashboard
            'features': ['basic_features', 'advanced_features'],
            'limits': {'api_calls': 1000}
        },
        'enterprise': {
            'name': 'Enterprise',
            'price_id': 'price_0987654321',
            'features': ['basic_features', 'advanced_features', 'premium_features'],
            'limits': {'api_calls': 10000}
        }
    }
)

if __name__ == '__main__':
    app.run()
```

Your API now has payment endpoints ready at `/api/payments/*` 🎉

## 📚 API Endpoints

All endpoints are automatically registered:

| Endpoint | Method | Auth | Description |
|----------|--------|------|-------------|
| `/api/payments/plans` | GET | No | Get all available plans |
| `/api/payments/subscription` | GET | Yes | Get current user's subscription |
| `/api/payments/checkout` | POST | Yes | Create checkout session (subscription or one-time, hosted or embedded) |
| `/api/payments/checkout/status` | GET | Yes | Poll a checkout after the Stripe redirect |
| `/api/payments/portal` | POST | Yes | Create customer portal session |
| `/api/payments/cancel` | POST | Yes | Cancel subscription |
| `/api/payments/upgrade` | POST | Yes | Upgrade/downgrade plan |
| `/api/payments/webhook` | POST | No | Stripe webhook handler |

## 🎯 Usage Examples

### 1. Protect Routes by Plan

```python
from flask_jwt_extended import jwt_required
from flask_headless_payments import requires_plan

@app.route('/api/premium-feature')
@jwt_required()
@requires_plan('pro', 'enterprise')
def premium_feature():
    return {'message': 'Premium content'}
```

### 2. Require Any Active Subscription

```python
from flask_headless_payments import requires_active_subscription

@app.route('/api/subscriber-only')
@jwt_required()
@requires_active_subscription
def subscriber_feature():
    return {'message': 'Subscriber content'}
```

### 3. Check for Specific Features

```python
from flask_headless_payments import requires_feature

@app.route('/api/advanced-feature')
@jwt_required()
@requires_feature('advanced_features')
def advanced_feature():
    return {'message': 'Advanced feature'}
```

### 4. Track Usage

```python
from flask_headless_payments import track_usage

@app.route('/api/convert-pdf')
@jwt_required()
@track_usage('pdf_conversion', quantity=1)
def convert_pdf():
    return {'message': 'PDF converted'}

# Or directly:
payments.record_usage(user, 'pdf_conversion', quantity=1, metadata={'pages': 12})
payments.get_usage(user, 'pdf_conversion', since=start_of_month)  # -> int
```

`track_usage` writes a UsageRecord row (the default `paymentsvc_usage_records`
table or your `usage_record_model`) when the view returns a non-error
response and `PAYMENTSVC_ENABLE_USAGE_TRACKING` is on. Nothing is sent to
Stripe; this is local metering you can enforce limits on.

### 5. Without flask-jwt-extended

```python
def load_user():
    return User.query.get(session.get('user_id'))  # None answers 401

payments = PaymentSvc(app, user_model=User, plans=PLANS, current_user_loader=load_user)
```

The payment routes and decorators then use your loader instead of the JWT
identity (which may be an id or an email by default).

## 🔧 Configuration

### Required Settings

```python
# Stripe credentials
app.config['STRIPE_API_KEY'] = 'sk_test_...'
app.config['STRIPE_WEBHOOK_SECRET'] = 'whsec_...'
```

### Optional Settings

```python
# URL prefix for payment routes (default: '/api/payments')
app.config['PAYMENTSVC_URL_PREFIX'] = '/api/payments'

# Frontend URLs for redirects. The localhost defaults are logged at ERROR on
# startup outside debug/testing.
app.config['PAYMENTSVC_SUCCESS_URL'] = 'https://app.example.com/billing/success'
app.config['PAYMENTSVC_CANCEL_URL'] = 'https://app.example.com/pricing'
app.config['PAYMENTSVC_RETURN_URL'] = 'https://app.example.com/account'

# Default trial period (days). A plan can override it with
# plans['pro']['trial_days'] or plans['pro']['metadata']['trial_days'];
# 0 means no trial. The client can never choose the trial length.
app.config['PAYMENTSVC_DEFAULT_TRIAL_DAYS'] = 14
# One trial per user: no trial when trial_start/trial_end is set or the
# subscription ledger shows an earlier subscription. A trial_days_resolver
# replaces this rule.
app.config['PAYMENTSVC_ONE_TRIAL_PER_USER'] = True

app.config['PAYMENTSVC_DEFAULT_CURRENCY'] = 'usd'
app.config['PAYMENTSVC_FREE_PLAN_ID'] = 'free'          # effective_plan without access
app.config['PAYMENTSVC_ENABLE_USAGE_TRACKING'] = True   # @track_usage writes rows

# Stripe API version sent on this package's own calls (per request, so the
# host app's calls are unaffected). PAYMENTSVC_STRIPE_API_VERSION wins.
app.config['STRIPE_API_VERSION'] = '2023-10-16'
app.config['PAYMENTSVC_STRIPE_API_VERSION'] = None
# Fill stripe.api_key / stripe.api_version globally when the host left them
# unset (0.2.x behavior). A value the host already set is never overwritten.
app.config['PAYMENTSVC_SET_GLOBAL_STRIPE_CONFIG'] = True

# Shared Stripe account: stamp metadata.app on customers and checkout
# sessions, and ignore webhook objects stamped for another app.
app.config['PAYMENTSVC_APP_ID'] = None

# CORS for the payment routes only (falls back to AUTHSVC_CORS_ORIGINS when
# this is left at '*'). '*' is never combined with credentials, and a grant
# added by any other CORS registration for an origin not on this list is
# removed from payment responses.
app.config['PAYMENTSVC_CORS_ORIGINS'] = ['https://app.example.com']

# Origins allowed for client-supplied success_url / cancel_url / return_url.
# Empty (default) derives them from the URLs above, explicit CORS origins and
# flask-headless-auth's redirect allowlists. A rejected URL is logged with its
# origin and the default is used, or answered with 400 invalid_redirect when
# PAYMENTSVC_REJECT_INVALID_REDIRECTS is True.
app.config['PAYMENTSVC_ALLOWED_REDIRECT_ORIGINS'] = []
app.config['PAYMENTSVC_REJECT_INVALID_REDIRECTS'] = False

# Checkout
app.config['PAYMENTSVC_ALLOW_PROMOTION_CODES'] = False      # default for the promo box
app.config['PAYMENTSVC_BLOCK_DUPLICATE_SUBSCRIPTIONS'] = True  # 409 on a second checkout
app.config['PAYMENTSVC_EXPIRE_OPEN_CHECKOUTS'] = True        # expire the user's other open sessions
app.config['PAYMENTSVC_ALLOW_CLIENT_TRIAL_DAYS'] = False     # opt in; can only shorten
app.config['PAYMENTSVC_EMBEDDED_UI_MODE'] = None             # auto: 'embedded' / 'embedded_page'

# /upgrade
app.config['PAYMENTSVC_UPGRADE_PRORATION_BEHAVIOR'] = 'always_invoice'
app.config['PAYMENTSVC_UPGRADE_PAYMENT_BEHAVIOR'] = 'pending_if_incomplete'

# Webhooks
app.config['PAYMENTSVC_WEBHOOK_REFETCH_SUBSCRIPTIONS'] = True  # one API call per subscription event
app.config['PAYMENTSVC_RETRY_FAILED_CALLBACKS'] = True         # failed callback -> 500 -> redelivery
app.config['PAYMENTSVC_AUTO_CANCEL_DUPLICATE_SUBSCRIPTIONS'] = False
app.config['PAYMENTSVC_VERIFY_ONE_TIME_LINE_ITEMS'] = True
app.config['PAYMENTSVC_REVOKE_ACCESS_ON_REFUND'] = False     # one-time grants only
app.config['PAYMENTSVC_REVOKE_ACCESS_ON_DISPUTE'] = False
app.config['PAYMENTSVC_INVOICE_PAYMENT_API_VERSION'] = '2025-03-31.basil'

# Access
app.config['PAYMENTSVC_PAST_DUE_GRACE_DAYS'] = 0       # past_due keeps access N days after period end
app.config['PAYMENTSVC_ENFORCE_ACCESS_EXPIRY'] = True  # non-recurring access ends at current_period_end

# /plans
app.config['PAYMENTSVC_PUBLIC_PLAN_FIELDS'] = []       # extra plan keys to expose
app.config['PAYMENTSVC_PLANS_EXPOSE_PRICE_IDS'] = False

# JSON error handlers: 'blueprint' (payments routes only) or 'app' (0.2.x).
app.config['PAYMENTSVC_REGISTER_ERROR_HANDLERS'] = True
app.config['PAYMENTSVC_ERROR_HANDLER_SCOPE'] = 'blueprint'
```

### Error responses

Every JSON error has the same shape:

```json
{"error": "Invalid plan", "code": "invalid_plan", "message": "Invalid plan", "retryable": false}
```

`code` is stable for clients to branch on: `invalid_request`, `invalid_plan`,
`invalid_interval`, `no_price`, `already_subscribed` (409), `no_subscription`,
`no_customer`, `invalid_redirect`, `invalid_promo_code`, `payment_failed` and
`requires_action` (402), `user_not_found` (404), `unauthorized` (401),
`forbidden` (403), `service_unavailable` (503, retryable),
`configuration_error` (500), `payment_provider_error`, `internal_error`.
`error` keeps the text 0.2.x returned where there was one.

### Checkout policy hooks

```python
def trial_days_resolver(user, plan_name, billing_interval, default_days):
    # e.g. one trial per account, no trial on yearly plans
    if billing_interval == 'year' or user.trial_start:
        return 0
    return default_days

def checkout_guard(user, plan_name, billing_interval):
    if (user.subscription_metadata or {}).get('payment_blocked'):
        return {'error': 'PAYMENT_BLOCKED'}, 403
    return None  # continue

payments = PaymentSvc(app, plans=PLANS,
                      trial_days_resolver=trial_days_resolver,
                      checkout_guard=checkout_guard)
```

`POST /checkout` accepts:

```json
{"plan": "pro", "billing_interval": "month",
 "ui_mode": "hosted",
 "success_url": "...", "cancel_url": "...", "return_url": "...",
 "promo_code": "SPRING", "allow_promotion_codes": true,
 "metadata": {"utm_source": "mail"}}
```

* Yearly checkout uses the plan's `price_id_yearly` (or `stripe_price_id_yearly`).
* Hosted mode answers `{"session_id", "url"}`. `"ui_mode": "embedded"`
  answers `{"session_id", "client_secret"}` for Stripe's embedded Checkout
  and sends the customer to `return_url` (default: the success URL).
* `promo_code` is looked up as an active Stripe promotion code (400
  `invalid_promo_code` if not found).
* Client `metadata` is stored as `client_<key>` and can never set the
  trusted `user_id`, `plan_name` or `app` keys.
* A user with a live, unpaid or incomplete subscription gets 409
  `already_subscribed`. The user's other open subscription Checkout Sessions
  are expired first, so two tabs cannot both complete.

`POST /upgrade` keeps the subscription's current interval unless
`billing_interval` is given. If the proration payment fails or needs 3-D
Secure it answers 402 with `code` `payment_failed` or `requires_action`,
plus `client_secret` (when available) and `hosted_invoice_url`, and the plan
is not changed. Send an `Idempotency-Key` header to make client retries of
the same call safe.

## 💡 Frontend Integration

### Create Checkout Session

```javascript
// JavaScript/React example
async function subscribe(planName) {
  const response = await fetch('/api/payments/checkout', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': `Bearer ${accessToken}`
    },
    body: JSON.stringify({ plan: planName })
  });
  
  const { url } = await response.json();
  window.location.href = url;  // Redirect to Stripe Checkout
}
```

### Open Customer Portal

```javascript
async function manageBilling() {
  const response = await fetch('/api/payments/portal', {
    method: 'POST',
    headers: {
      'Authorization': `Bearer ${accessToken}`
    }
  });
  
  const { url } = await response.json();
  window.location.href = url;  // Redirect to Stripe Portal
}
```

### Get Current Subscription

```javascript
async function getSubscription() {
  const response = await fetch('/api/payments/subscription', {
    headers: {
      'Authorization': `Bearer ${accessToken}`
    }
  });
  
  const { subscription } = await response.json();
  console.log(subscription);
  // {
  //   plan_name: 'pro',
  //   plan_status: 'active',
  //   is_subscribed: true,               // live recurring Stripe subscription
  //   has_recurring_subscription: true,  // same, explicit name
  //   has_active_access: true,           // plan grants access right now
  //   access_type: 'subscription',       // 'subscription' | 'trial' | 'non_recurring' | 'past_due' | 'none'
  //   days_until_renewal: 25,
  //   billing_interval: 'month',         // 'month' | 'year' | null
  //   effective_plan: 'pro',             // plan_name with access, else the free plan id
  //   access_expires_at: null,           // ISO UTC end of non-recurring access
  //   entitlements: ['...'],             // features of effective_plan
  //   ...
  // }
}
```

### Access model (0.3.0)

`plan_status='active'` is also what apps set for non-recurring grants such as
a one-time 24h pass or an admin comp, so "has access" and "is a subscriber"
are different questions:

| Method | Meaning |
|---|---|
| `has_active_access()` | Plan status grants access now (`active` or `trialing`). The pre-0.3.0 meaning of `is_subscribed()`. Used by `has_plan()`, `has_any_plan()` and the `@requires_plan` / `@requires_active_subscription` / `@requires_feature` decorators, so passes keep working. |
| `is_subscribed()` / `has_recurring_subscription()` | A live recurring Stripe subscription backs the access (`stripe_subscription_id` set and status `active`/`trialing`). |
| `access_type()` | `'subscription'`, `'trial'`, `'non_recurring'`, `'past_due'` or `'none'`. |

Non-recurring access (no `stripe_subscription_id`) ends at
`current_period_end` when that is set. If your app grants access itself,
set `current_period_end` to the end of the grant (or clear it), or turn the
check off with `PAYMENTSVC_ENFORCE_ACCESS_EXPIRY = False`. A `past_due`
subscriber keeps access for `PAYMENTSVC_PAST_DUE_GRACE_DAYS` after
`current_period_end` (default 0).

`GET /checkout/status` returns `access_type` and `is_recurring`, and its
`has_subscription` means a live recurring subscription.

## 🔌 Advanced: Custom Models

### Extend Your User Model

```python
from flask_sqlalchemy import SQLAlchemy
from flask_headless_payments import SubscriptionMixin

db = SQLAlchemy()

class User(db.Model, SubscriptionMixin):
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(255), unique=True, nullable=False)
    password_hash = db.Column(db.String(1024))
    
    # SubscriptionMixin adds:
    # - stripe_customer_id
    # - stripe_subscription_id
    # - plan_name, plan_status
    # - current_period_start, current_period_end
    # - trial_start, trial_end
    # - has_active_access(), is_subscribed(), access_type(), has_plan(), etc.

# Initialize with custom model
payments = PaymentSvc(app, user_model=User, plans={...})
```

## 🪝 Webhooks

### Stripe API versions and one-time invoices

Webhook payload shape follows the API version pinned on the webhook
endpoint, so the package reads both classic and flexible billing
(`2025-03-31+`) payloads: periods on `items.data[]`, portal cancellation via
`cancel_at`, `invoice.parent.subscription_details`, `invoice.payments`, and
`payment_intent.payment_details.order_reference`. Post-commit callbacks get
the normalized object, with `payment_intent`, `subscription`,
`current_period_*` and `cancel_at_period_end` filled in.

One-time purchases that create an invoice (`billing_reason='manual'`, no
subscription) are **not** treated as renewals: the invoice is attached to the
existing one-time Payment row instead of adding a "Subscription invoice
payment" row. For your own renewal logic, register with
`subscription_invoices_only=True` or check the invoice yourself:

```python
from flask_headless_payments import is_non_subscription_invoice

payments.webhook_manager.register_post_commit_callback(
    'invoice.payment_succeeded', reset_monthly_quota,
    subscription_invoices_only=True,
)

def on_invoice_failed(event_data, user_model, user):
    if is_non_subscription_invoice(event_data):
        return  # never start dunning for a one-time purchase
```

Out-of-order and foreign events are guarded: a deleted or non-live
subscription that is not the user's current one never overwrites the current
subscription, a subscription already recorded as canceled is not revived by a
late `updated` event, and a customer is only linked from `metadata.user_id`
when the subscription uses one of your configured prices.

### Callbacks must be idempotent

```python
def on_paid(event_data, user_model, user):
    ...  # may run more than once for the same event

payments.webhook_manager.register_post_commit_callback('checkout.session.completed', on_paid)
```

If a post-commit callback raises, the event row is marked, the webhook
answers 500 and Stripe redelivers it. On redelivery the package does not
re-run its own handlers (their changes are already committed); it runs the
callbacks that failed again, with the same user (and `_prev_plan_status` /
`_prev_cancel_at_period_end`). Write callbacks so a second run is harmless.
`PAYMENTSVC_RETRY_FAILED_CALLBACKS = False` restores the 0.2.x
log-and-drop behavior.

For reconcile or replay jobs use `payments.process_event(event,
run_callbacks=True)`. It is idempotent per event id; an event without an id
is applied without an idempotency row.

### Events handled by default

| Event | What the package does |
|---|---|
| `checkout.session.completed` | subscription: apply it; one-time plan (`mode: 'payment'`): record the Payment and grant access when paid |
| `checkout.session.async_payment_succeeded` | same as a paid completion |
| `checkout.session.async_payment_failed`, `checkout.session.expired` | nothing; user resolved for callbacks |
| `customer.subscription.created` / `updated` / `paused` / `resumed` / `deleted` | apply the (refetched) subscription |
| `customer.subscription.trial_will_end` | nothing; user resolved for callbacks |
| `invoice.payment_succeeded` / `invoice.payment_failed` | Payment row, period sync |
| `invoice.payment_action_required` | nothing; user resolved for callbacks |
| `payment_intent.succeeded` | Payment row |
| `charge.refunded` | Payment `refunded` / `partially_refunded` |
| `charge.dispute.created` | Payment `disputed` |
| `radar.early_fraud_warning.created` | nothing; user resolved for callbacks |

Callbacks for all of these receive the resolved user. `checkout.session.*`
payloads also carry `paid` (bool). Refunds and disputes never revoke access
by default; `PAYMENTSVC_REVOKE_ACCESS_ON_REFUND` / `_ON_DISPUTE` take back a
one-time grant the package made.

### Duplicate subscriptions

If a second live subscription arrives for a user whose current one is still
live, the existing link is kept, an ERROR is logged and callbacks registered
for `'paymentsvc.duplicate_subscription'` get `(new_subscription,
user_model, user)` so you can cancel or refund it. Set
`PAYMENTSVC_AUTO_CANCEL_DUPLICATE_SUBSCRIPTIONS = True` to cancel it at
Stripe automatically (no refund is issued).

### Setting Up Webhooks

1. **In Stripe Dashboard:**
   - Go to Developers → Webhooks
   - Add endpoint: `https://yourdomain.com/api/payments/webhook`
   - Select events to listen to (or select all)
   - Copy the webhook signing secret

2. **In Your App:**
   ```python
   app.config['STRIPE_WEBHOOK_SECRET'] = 'whsec_...'
   ```

3. **Test Locally with Stripe CLI:**
   ```bash
   stripe listen --forward-to localhost:5000/api/payments/webhook
   ```

### Custom Webhook Handlers

```python
def custom_invoice_handler(event_data, db, user_model):
    """Custom handler for invoice.paid events."""
    invoice_id = event_data['id']
    customer_id = event_data['customer']
    
    # Your custom logic
    print(f"Invoice {invoice_id} paid by {customer_id}")

# Register custom handler
payments.register_webhook_handler('invoice.paid', custom_invoice_handler)
```

A custom handler replaces the default one. Return the affected user
instance to have it passed to post-commit callbacks.

## 🎨 Plan Configuration

### Define Your Plans

```python
plans = {
    'free': {
        'name': 'Free',
        'price_id': None,  # Free tier has no Stripe price
        'features': ['basic_pdf', 'compress'],
        'limits': {
            'pdf_conversions': 10,
            'storage_mb': 100
        }
    },
    'pro': {
        'name': 'Pro',
        'price_id': 'price_1234567890',  # Monthly price from Stripe
        'features': ['basic_pdf', 'compress', 'merge', 'split'],
        'limits': {
            'pdf_conversions': 100,
            'storage_mb': 1000
        }
    },
    'enterprise': {
        'name': 'Enterprise',
        'price_id': 'price_0987654321',
        'features': ['basic_pdf', 'compress', 'merge', 'split', 'api_access', 'priority_support'],
        'limits': {
            'pdf_conversions': -1,  # Unlimited
            'storage_mb': -1
        }
    }
}

payments = PaymentSvc(app, plans=plans)
```

### One-time products

```python
plans['day_pass'] = {
    'name': 'Day Pass',
    'mode': 'payment',          # one-time Checkout, no trial, no 409
    'price_id': 'price_one_time',
    'access_days': 1,           # grant this much non-recurring access when paid
    'grants_plan': 'pro',       # plan_name to grant (default: this plan's id)
    'amount': 299, 'currency': 'usd',  # display only
}
```

When the session is paid (`checkout.session.completed` with
`payment_status` paid / no_payment_required, or
`checkout.session.async_payment_succeeded`) the package records the Payment
and sets `plan_name=<grants_plan>`, `plan_status='active'` and
`current_period_end = max(now, unexpired current_period_end) + access_days`,
so passes stack. A user with a live recurring subscription is left alone.
The session's line item price is checked against the plan config first.

### `GET /plans`

Returns a public view of each plan: `id`, `name`, `display_name`,
`description`, `features`, `limits`, `price` / `amount`, `currency`,
`interval`, `mode` (`subscription` / `payment` / `free`),
`billing_intervals`, `trial_days`, `access_days`, `grants_plan`, `popular`,
`highlight`, `metadata`. Stripe price ids and other internal keys are not
returned (`PAYMENTSVC_PLANS_EXPOSE_PRICE_IDS`, `PAYMENTSVC_PUBLIC_PLAN_FIELDS`
change that).

### Check Features in Code

```python
from flask import current_app

@app.route('/api/check-limit')
@jwt_required()
def check_limit():
    user_id = get_jwt_identity()
    user = User.query.get(user_id)
    
    payment_svc = current_app.extensions['paymentsvc']
    limit = payment_svc.plan_manager.get_plan_limit(user.plan_name, 'pdf_conversions')
    
    return {'limit': limit}
```

## 🔒 Security Best Practices

1. **Always use HTTPS in production**
2. **Keep your Stripe keys secure** (use environment variables)
3. **Verify webhook signatures** (handled automatically)
4. **Use JWT authentication** with flask-headless-auth
5. **Validate plan changes** server-side

## 🤝 Integration with flask-headless-auth

Flask-Headless-Payments is designed to work seamlessly with flask-headless-auth:

```python
from flask_headless_auth import AuthSvc
from flask_headless_payments import PaymentSvc

# Initialize auth first
auth = AuthSvc(app)

# Payments automatically detects and uses auth's User model
payments = PaymentSvc(app, plans={...})

# Now protect routes with both auth AND plan requirements
@app.route('/api/premium')
@jwt_required()
@requires_plan('pro')
def premium():
    return {'message': 'Premium feature'}
```

## 📦 What's Included

### Models (with Mixins)
- `Customer` - Stripe customer data
- `Payment` - Payment transaction records
- `WebhookEvent` - Webhook event log
- `UsageRecord` - Metered billing usage

### Managers
- `SubscriptionManager` - Subscription CRUD operations
- `CheckoutManager` - Checkout & portal sessions
- `WebhookManager` - Webhook event processing
- `PlanManager` - Plan configuration & access control

### Decorators
- `@requires_plan()` - Require specific plan(s)
- `@requires_active_subscription` - Require any active subscription
- `@requires_feature()` - Require specific feature
- `@track_usage()` - Track usage for metered billing

## 🎓 Examples

Check out the `examples/` directory for complete working examples:

- **Basic SaaS** - Simple subscription app
- **With flask-headless-auth** - Full auth + payments
- **Metered Billing** - Usage-based pricing
- **Custom Webhooks** - Advanced webhook handling

## 🐛 Troubleshooting

### Issue: "User model does not support subscriptions"

**Solution:** Add `SubscriptionMixin` to your User model:
```python
from flask_headless_payments import SubscriptionMixin

class User(db.Model, SubscriptionMixin):
    # ... your fields
```

### Issue: "STRIPE_WEBHOOK_SECRET not configured"

**Solution:** Set the webhook secret in your config:
```python
app.config['STRIPE_WEBHOOK_SECRET'] = 'whsec_...'
```

Get it from: Stripe Dashboard → Developers → Webhooks

### Issue: "No active subscription found"

**Solution:** Ensure user has completed checkout and webhook has been processed.

## 📄 License

MIT License - See [LICENSE](LICENSE) file for details.

## 🙏 Credits

Developed with ❤️ by [Dhruv Agnihotri](https://github.com/Dhruvagnihotri)

Built with Flask, Stripe Python SDK, and Flask-SQLAlchemy.

Companion to [flask-headless-auth](https://github.com/Dhruvagnihotri/flask-headless-auth).

---

**Made for modern SaaS applications. Deploy with confidence.** 💳
