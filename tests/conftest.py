"""
Shared fixtures for flask-headless-payments tests.

In-memory SQLite and hand-built payloads shaped like real Stripe webhook
JSON (classic and flexible billing). No network calls: anything that would
reach Stripe is patched in the individual tests.
"""

import itertools
import time

import pytest

PRO_MONTHLY = 'price_pro_month'
PRO_YEARLY = 'price_pro_year'
BIZ_MONTHLY = 'price_biz_month'

PLANS = {
    'free': {'name': 'Free', 'price_id': None},
    'pro': {
        'name': 'Pro',
        'price_id': PRO_MONTHLY,
        'stripe_price_id_yearly': PRO_YEARLY,
        'metadata': {'trial_days': 7},
    },
    'business': {'name': 'Business', 'price_id': BIZ_MONTHLY, 'trial_days': 0},
}

_counter = itertools.count(1)


def uid(prefix):
    return f"{prefix}_{next(_counter)}"


class _NoInvoicePayments:
    @staticmethod
    def list(**_):
        return {'data': []}


def _offline(*_args, **_kwargs):
    import stripe
    raise stripe.error.APIConnectionError('network disabled in tests')


@pytest.fixture(autouse=True)
def _no_stripe_network(monkeypatch):
    """No test reaches Stripe. InvoicePayment lookups return nothing, and the
    calls the package makes on its own (subscription refetch, open-session
    listing, ...) fail like an outage unless a test patches them."""
    import stripe
    if getattr(stripe, 'InvoicePayment', None) is not None:
        # Patch the method, not the class: some stripe-python versions build
        # their object-type registry from the module's resource classes, and
        # a stand-in class without OBJECT_NAME breaks Webhook.construct_event.
        monkeypatch.setattr(stripe.InvoicePayment, 'list', _NoInvoicePayments.list)
    else:
        monkeypatch.setattr(stripe, 'InvoicePayment', _NoInvoicePayments, raising=False)
    monkeypatch.setattr(stripe.Subscription, 'retrieve', _offline)
    monkeypatch.setattr(stripe.checkout.Session, 'list', _offline)
    monkeypatch.setattr(stripe.checkout.Session, 'list_line_items', _offline)
    monkeypatch.setattr(stripe.PromotionCode, 'list', _offline)
    monkeypatch.setattr(stripe.PaymentIntent, 'retrieve', _offline)
    yield


@pytest.fixture(autouse=True)
def _reset_circuit_breaker():
    from flask_headless_payments.utils.retry import get_circuit_breaker
    get_circuit_breaker().reset()
    yield
    get_circuit_breaker().reset()


def build_app(**overrides):
    """Return (app, db, User, payments) with a SubscriptionMixin user model."""
    from flask import Flask
    from flask_jwt_extended import JWTManager
    from flask_sqlalchemy import SQLAlchemy
    from flask_headless_payments import PaymentSvc, SubscriptionMixin

    config = overrides.pop('config', {})
    plans = overrides.pop('plans', PLANS)
    payments_kwargs = overrides

    app = Flask(__name__)
    app.config.update(
        SECRET_KEY='test-secret',
        JWT_SECRET_KEY='test-jwt-secret-that-is-long-enough-for-hs256',
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        STRIPE_API_KEY='sk_test_dummy',
        STRIPE_WEBHOOK_SECRET='whsec_dummy',
        PAYMENTSVC_SUCCESS_URL='https://app.example.com/billing/success',
        PAYMENTSVC_CANCEL_URL='https://app.example.com/pricing',
        PAYMENTSVC_RETURN_URL='https://app.example.com/account',
        PAYMENTSVC_DEFAULT_TRIAL_DAYS=14,
    )
    app.config.update(config)
    JWTManager(app)
    db = SQLAlchemy(app)

    class User(db.Model, SubscriptionMixin):
        __tablename__ = 'users'
        id = db.Column(db.Integer, primary_key=True)
        email = db.Column(db.String(255), unique=True, nullable=False)
        first_name = db.Column(db.String(100))

    with app.app_context():
        payments = PaymentSvc(app, user_model=User, plans=plans, **payments_kwargs)
    return app, db, User, payments


@pytest.fixture
def env():
    app, db, User, payments = build_app()
    with app.app_context():
        yield app, db, User, payments


def make_user(db, User, **fields):
    defaults = {'email': f"{uid('u')}@example.com", 'plan_name': 'free', 'plan_status': None}
    defaults.update(fields)
    user = User(**defaults)
    db.session.add(user)
    db.session.commit()
    return user


def auth_headers(app, user):
    from flask_jwt_extended import create_access_token
    with app.app_context():
        token = create_access_token(identity=str(user.id))
    return {'Authorization': f'Bearer {token}'}


def event(event_type, obj, event_id=None):
    return {
        'id': event_id or uid('evt'),
        'type': event_type,
        'created': int(time.time()),
        'data': {'object': obj},
    }


# ---------------------------------------------------------------------------
# Payload builders
# ---------------------------------------------------------------------------

def classic_subscription(sub_id, customer, status='active', start=None, end=None,
                         price=PRO_MONTHLY, cancel_at_period_end=False, metadata=None):
    start = start or int(time.time())
    end = end or start + 30 * 86400
    return {
        'id': sub_id,
        'object': 'subscription',
        'customer': customer,
        'status': status,
        'cancel_at_period_end': cancel_at_period_end,
        'current_period_start': start,
        'current_period_end': end,
        'metadata': metadata or {},
        'items': {'data': [{'id': f"si_{sub_id}", 'price': {'id': price, 'metadata': {'plan_name': 'pro'}}}]},
    }


def flexible_subscription(sub_id, customer, status='active', start=None, end=None,
                          price=PRO_MONTHLY, cancel_at=None, metadata=None, trial_end=None):
    """Flexible billing (2025-03-31+): periods on items, portal cancel via cancel_at."""
    start = start or int(time.time())
    end = end or start + 30 * 86400
    payload = {
        'id': sub_id,
        'object': 'subscription',
        'customer': customer,
        'status': status,
        'cancel_at_period_end': False,
        'cancel_at': cancel_at,
        'metadata': metadata or {},
        'items': {'data': [{
            'id': f"si_{sub_id}",
            'current_period_start': start,
            'current_period_end': end,
            'price': {'id': price, 'metadata': {'plan_name': 'pro'}},
        }]},
    }
    if trial_end:
        payload['trial_start'] = start
        payload['trial_end'] = trial_end
    return payload


def flexible_subscription_invoice(inv_id, customer, sub_id, amount=799, start=None, end=None,
                                  billing_reason='subscription_cycle', proration_credit=False):
    start = start or int(time.time())
    end = end or start + 30 * 86400
    lines = [{
        'id': f"il_{inv_id}",
        'object': 'line_item',
        'amount': amount,
        'parent': {
            'type': 'subscription_item_details',
            'subscription_item_details': {'subscription': sub_id, 'proration': False},
        },
        'period': {'start': start, 'end': end},
    }]
    if proration_credit:
        lines.append({
            'id': f"il_{inv_id}_credit",
            'object': 'line_item',
            'amount': -200,
            'parent': {
                'type': 'subscription_item_details',
                'subscription_item_details': {'subscription': sub_id, 'proration': True},
            },
            'period': {'start': start, 'end': end + 400 * 86400},
        })
    return {
        'id': inv_id,
        'object': 'invoice',
        'customer': customer,
        'amount_paid': amount,
        'amount_due': amount,
        'currency': 'usd',
        'billing_reason': billing_reason,
        'hosted_invoice_url': f"https://invoice.stripe.com/{inv_id}",
        'parent': {
            'type': 'subscription_details',
            'subscription_details': {'subscription': sub_id, 'metadata': {}},
        },
        'lines': {'data': lines},
    }


def manual_one_time_invoice(inv_id, customer, amount=299):
    """The Sev-1 shape: a one-time purchase's invoice (billing_reason=manual)."""
    now = int(time.time())
    return {
        'id': inv_id,
        'object': 'invoice',
        'amount_paid': amount,
        'amount_due': amount,
        'currency': 'usd',
        'customer': customer,
        'subscription': None,
        'parent': None,
        'billing_reason': 'manual',
        'created': now,
        'hosted_invoice_url': f"https://invoice.stripe.com/{inv_id}",
        'lines': {'data': [{
            'id': f"il_{inv_id}",
            'object': 'line_item',
            'parent': {
                'type': 'invoice_item_details',
                'invoice_item_details': {'subscription': None, 'proration': False},
            },
            'period': {'start': now, 'end': now},
        }]},
    }


def payment_intent(pi_id, customer=None, amount=299, order_reference=None, invoice=None,
                   metadata=None, description=None):
    payload = {
        'id': pi_id,
        'object': 'payment_intent',
        'amount': amount,
        'amount_received': amount,
        'currency': 'usd',
        'customer': customer,
        'metadata': metadata or {},
        'description': description,
    }
    if invoice is not None:
        payload['invoice'] = invoice
    if order_reference is not None:
        payload['payment_details'] = {'order_reference': order_reference}
    return payload
