"""
Regression tests for the 0.3.0 review fixes on the HTTP side: error bodies
(C1), /subscription contract fields (C5), one-time and embedded checkout,
promo codes and client metadata (C6), CORS guard (C7), APP_ID stamping (C8),
/upgrade (2, 3), trial eligibility (5), open-session expiry and the 409 for
unpaid subscriptions (7), redirect URL logging (8), error handler scoping
(10), customer idempotency key (11), Stripe globals (12), auth errors (14),
/plans (16), usage (17) and current_user_loader (18).
"""

import logging
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import stripe

from conftest import (
    BIZ_MONTHLY,
    PRO_MONTHLY,
    PRO_YEARLY,
    auth_headers,
    build_app,
    make_user,
)

PREFIX = '/api/payments'

FULL_PLANS = {
    'free': {'name': 'Free', 'price_id': None, 'features': ['basic']},
    'pro': {'name': 'Pro', 'price': 799, 'currency': 'usd', 'price_id': PRO_MONTHLY,
            'stripe_price_id_yearly': PRO_YEARLY, 'features': ['basic', 'pro'],
            'limits': {'files': 100}, 'metadata': {'trial_days': 7, 'popular': True}},
    'business': {'name': 'Business', 'price_id': BIZ_MONTHLY, 'stripe_price_id_yearly': 'price_biz_year',
                 'features': ['basic', 'pro', 'team'], 'trial_days': 0, 'internal_note': 'secret'},
    'day_pass': {'name': 'Day Pass', 'mode': 'payment', 'price_id': 'price_pass', 'access_days': 1,
                 'grants_plan': 'pro', 'amount': 299, 'currency': 'usd'},
}


@pytest.fixture
def full():
    app, db, User, payments = build_app(plans=FULL_PLANS)
    with app.app_context():
        yield app, db, User, payments, app.test_client()


def _post_checkout(client, app, user, payments, body, customer='cus_route', create=None, headers=None):
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return {'id': 'cs_t', 'url': 'https://checkout.stripe.com/c/cs_t', 'client_secret': 'cs_t_secret'}

    with patch.object(payments.subscription_manager, 'get_or_create_customer', return_value=customer), \
            patch.object(payments.checkout_manager, 'create_checkout_session', side_effect=create or fake_create):
        resp = client.post(f'{PREFIX}/checkout', json=body, headers={**auth_headers(app, user), **(headers or {})})
    return resp, captured


# ---------------------------------------------------------------------------
# C1 error bodies
# ---------------------------------------------------------------------------

def test_error_bodies_have_code_message_retryable(full):
    app, db, User, payments, client = full
    user = make_user(db, User)
    body = client.post(f'{PREFIX}/checkout', json={'plan': 'nope'}, headers=auth_headers(app, user)).get_json()
    assert body == {'error': 'Invalid plan', 'code': 'invalid_plan', 'message': 'Invalid plan', 'retryable': False}
    body = client.post(f'{PREFIX}/portal', json={}, headers=auth_headers(app, user)).get_json()
    assert (body['error'], body['code']) == ('No billing account found', 'no_customer')
    with patch.object(payments.subscription_manager, 'get_or_create_customer',
                      side_effect=stripe.error.APIConnectionError('down')):
        body = client.post(f'{PREFIX}/checkout', json={'plan': 'pro'}, headers=auth_headers(app, user)).get_json()
    assert (body['code'], body['retryable']) == ('service_unavailable', True)
    with patch.object(payments.subscription_manager, 'get_or_create_customer',
                      side_effect=stripe.error.CardError('declined', 'card', 'card_declined')):
        resp = client.post(f'{PREFIX}/checkout', json={'plan': 'pro'}, headers=auth_headers(app, user))
    assert (resp.status_code, resp.get_json()['code']) == (402, 'payment_failed')


@pytest.mark.parametrize('exc', [stripe.error.AuthenticationError('Invalid API Key provided: sk_live_abc'),
                                 stripe.error.PermissionError('The provided key sk_live_abc does not have access')])
def test_stripe_auth_and_permission_errors_are_500_and_logged_critical(full, exc, caplog):
    app, db, User, payments, client = full
    user = make_user(db, User)
    with caplog.at_level(logging.CRITICAL), \
            patch.object(payments.subscription_manager, 'get_or_create_customer', side_effect=exc):
        resp = client.post(f'{PREFIX}/checkout', json={'plan': 'pro'}, headers=auth_headers(app, user))
    assert resp.status_code == 500
    assert resp.get_json()['code'] == 'configuration_error'
    assert 'sk_live' not in resp.get_data(as_text=True)
    assert any(r.levelno == logging.CRITICAL for r in caplog.records)


# ---------------------------------------------------------------------------
# C5 /subscription and 16 /plans
# ---------------------------------------------------------------------------

def test_subscription_contract_fields(full):
    app, db, User, payments, client = full
    end = datetime.utcnow() + timedelta(hours=5)
    subscriber = make_user(db, User, stripe_customer_id='cus_s', plan_name='pro', plan_status='active',
                           stripe_subscription_id='sub_s',
                           subscription_metadata={'paymentsvc': {'price_id': PRO_YEARLY, 'billing_interval': None}})
    passer = make_user(db, User, plan_name='pro', plan_status='active', current_period_end=end)
    free = make_user(db, User)

    def sub(u):
        return client.get(f'{PREFIX}/subscription', headers=auth_headers(app, u)).get_json()['subscription']

    s, p, f = sub(subscriber), sub(passer), sub(free)
    assert (s['billing_interval'], s['effective_plan'], s['access_expires_at']) == ('year', 'pro', None)
    assert s['entitlements'] == ['basic', 'pro']
    assert (p['billing_interval'], p['effective_plan'], p['access_expires_at']) == \
        (None, 'pro', end.isoformat() + 'Z')
    assert (f['effective_plan'], f['entitlements'], f['has_active_access']) == ('free', ['basic'], False)
    assert 'plan_status' in s and 'access_type' in s  # existing fields kept


def test_plans_is_a_public_view(full):
    app, db, User, payments, client = full
    plans = client.get(f'{PREFIX}/plans').get_json()['plans']
    pro, biz, day = plans['pro'], plans['business'], plans['day_pass']
    flat = str(plans)
    assert 'price_pro_month' not in flat and 'price_pass' not in flat and 'internal_note' not in flat
    assert (pro['id'], pro['mode'], pro['billing_intervals'], pro['trial_days']) == \
        ('pro', 'subscription', ['month', 'year'], 7)
    assert (pro['price'], pro['amount'], pro['currency'], pro['interval']) == (799, 799, 'usd', 'month')
    assert pro['features'] == ['basic', 'pro'] and pro['limits'] == {'files': 100}
    assert pro['metadata']['popular'] is True
    assert biz['trial_days'] == 0
    assert (day['mode'], day['access_days'], day['price'], day['billing_intervals']) == ('payment', 1, 299, [])
    assert plans['free']['mode'] == 'free'


def test_plans_can_expose_price_ids_and_extra_fields():
    app, db, User, payments = build_app(plans=FULL_PLANS, config={
        'PAYMENTSVC_PLANS_EXPOSE_PRICE_IDS': True, 'PAYMENTSVC_PUBLIC_PLAN_FIELDS': ['internal_note']})
    plans = app.test_client().get(f'{PREFIX}/plans').get_json()['plans']
    assert plans['pro']['price_id'] == PRO_MONTHLY
    assert plans['business']['internal_note'] == 'secret'


# ---------------------------------------------------------------------------
# C6 checkout: one-time, embedded, promo codes, client metadata
# ---------------------------------------------------------------------------

def test_one_time_plan_checkout_is_payment_mode_without_trial_or_409(full):
    app, db, User, payments, client = full
    user = make_user(db, User, plan_name='pro', plan_status='active', stripe_subscription_id='sub_live')
    resp, captured = _post_checkout(client, app, user, payments, {'plan': 'day_pass', 'trial_days': 30})
    assert resp.status_code == 200
    assert (captured['mode'], captured['price_id'], captured['trial_days']) == ('payment', 'price_pass', 0)
    assert captured['metadata']['plan_name'] == 'day_pass'
    assert 'billing_interval' not in captured['metadata']


def test_embedded_checkout_returns_client_secret(full):
    app, db, User, payments, client = full
    user = make_user(db, User)
    resp, captured = _post_checkout(client, app, user, payments,
                                    {'plan': 'pro', 'ui_mode': 'embedded',
                                     'return_url': 'https://app.example.com/billing/done'})
    assert resp.get_json() == {'session_id': 'cs_t', 'client_secret': 'cs_t_secret'}
    assert captured['ui_mode'] == 'embedded'
    assert captured['return_url'] == 'https://app.example.com/billing/done'
    resp, _ = _post_checkout(client, app, user, payments, {'plan': 'pro', 'ui_mode': 'popup'})
    assert (resp.status_code, resp.get_json()['code']) == (400, 'invalid_request')


@pytest.mark.parametrize('version,expected', [('2023-10-16', 'embedded'), ('2026-11-18.endive', 'embedded_page')])
def test_embedded_ui_mode_name_follows_api_version(version, expected):
    app, db, User, payments = build_app(config={'PAYMENTSVC_STRIPE_API_VERSION': version})
    with app.app_context():
        with patch('stripe.checkout.Session.create',
                   return_value=type('S', (), {'id': 'cs_e'})()) as create:
            payments.checkout_manager.create_checkout_session(
                customer_id='cus_e', price_id=PRO_MONTHLY, ui_mode='embedded',
                return_url='https://app.example.com/r')
        kwargs = create.call_args.kwargs
        assert kwargs['ui_mode'] == expected
        assert kwargs['return_url'] == 'https://app.example.com/r?session_id={CHECKOUT_SESSION_ID}'
        assert 'success_url' not in kwargs and 'cancel_url' not in kwargs
        assert kwargs['stripe_version'] == version


def test_promo_code_and_allow_promotion_codes(full):
    app, db, User, payments, client = full
    user = make_user(db, User)
    with patch('stripe.PromotionCode.list', return_value={'data': [{'id': 'promo_123'}]}) as lookup:
        resp, captured = _post_checkout(client, app, user, payments,
                                        {'plan': 'pro', 'promo_code': 'SPRING', 'allow_promotion_codes': True})
    assert resp.status_code == 200
    assert lookup.call_args.kwargs['code'] == 'SPRING'
    assert captured['discounts'] == [{'promotion_code': 'promo_123'}]
    assert 'allow_promotion_codes' not in captured  # Stripe allows only one of the two
    _, captured = _post_checkout(client, app, user, payments, {'plan': 'pro', 'allow_promotion_codes': True})
    assert captured['allow_promotion_codes'] is True
    _, captured = _post_checkout(client, app, user, payments, {'plan': 'pro'})
    assert 'allow_promotion_codes' not in captured  # config default False
    with patch('stripe.PromotionCode.list', return_value={'data': []}):
        resp, captured = _post_checkout(client, app, user, payments, {'plan': 'pro', 'promo_code': 'NOPE'})
    assert (resp.status_code, resp.get_json()['code'], captured) == (400, 'invalid_promo_code', {})


def test_client_metadata_is_namespaced_and_cannot_override_trusted_keys(full):
    app, db, User, payments, client = full
    user = make_user(db, User)
    _, captured = _post_checkout(client, app, user, payments, {
        'plan': 'pro', 'metadata': {'user_id': '999', 'plan_name': 'business', 'utm': 'mail', 'n': 3,
                                    'nested': {'x': 1}}})
    meta = captured['metadata']
    assert (meta['user_id'], meta['plan_name']) == (str(user.id), 'pro')
    assert (meta['client_user_id'], meta['client_plan_name'], meta['client_utm'], meta['client_n']) == \
        ('999', 'business', 'mail', '3')
    assert 'client_nested' not in meta


# ---------------------------------------------------------------------------
# 5 trial eligibility
# ---------------------------------------------------------------------------

def test_one_trial_per_user(full):
    app, db, User, payments, client = full
    fresh_user = make_user(db, User)
    trialed = make_user(db, User, trial_end=datetime.utcnow() - timedelta(days=30))
    resubscriber = make_user(db, User)
    db.session.add(payments.subscription_event_model(user_id=resubscriber.id, stripe_subscription_id='sub_was',
                                                     event_type='canceled'))
    db.session.commit()
    trial = {u.id: _post_checkout(client, app, u, payments, {'plan': 'pro'},
                                  customer=f'cus_trial_{u.id}')[1]['trial_days']
             for u in (fresh_user, trialed, resubscriber)}
    assert trial == {fresh_user.id: 7, trialed.id: 0, resubscriber.id: 0}


def test_trial_rule_can_be_disabled_and_resolver_overrides():
    app, db, User, payments = build_app(config={'PAYMENTSVC_ONE_TRIAL_PER_USER': False})
    with app.app_context():
        user = make_user(db, User, trial_end=datetime.utcnow())
        assert _post_checkout(app.test_client(), app, user, payments, {'plan': 'pro'})[1]['trial_days'] == 7
    app, db, User, payments = build_app(trial_days_resolver=lambda u, p, i, d: 3)
    with app.app_context():
        user = make_user(db, User, trial_end=datetime.utcnow())
        assert _post_checkout(app.test_client(), app, user, payments, {'plan': 'pro'})[1]['trial_days'] == 3


# ---------------------------------------------------------------------------
# 7 open sessions and the 409
# ---------------------------------------------------------------------------

def test_checkout_expires_this_users_other_open_subscription_sessions(full):
    app, db, User, payments, client = full
    user = make_user(db, User, stripe_customer_id='cus_route')
    open_sessions = {'data': [
        {'id': 'cs_mine', 'mode': 'subscription', 'metadata': {'user_id': str(user.id)}},
        {'id': 'cs_other_user', 'mode': 'subscription', 'metadata': {'user_id': '999999'}},
        {'id': 'cs_payment', 'mode': 'payment', 'metadata': {'user_id': str(user.id)}},
    ]}
    with patch('stripe.checkout.Session.list', return_value=open_sessions) as listing, \
            patch('stripe.checkout.Session.expire') as expire:
        resp, _ = _post_checkout(client, app, user, payments, {'plan': 'pro'})
    assert resp.status_code == 200
    assert listing.call_args.kwargs['customer'] == 'cus_route'
    assert [c.args[0] for c in expire.call_args_list] == ['cs_mine']


@pytest.mark.parametrize('status', ['unpaid', 'incomplete', 'past_due'])
def test_billable_subscription_statuses_block_a_second_checkout(full, status):
    app, db, User, payments, client = full
    user = make_user(db, User, plan_name='pro', plan_status=status, stripe_subscription_id='sub_billable')
    resp, captured = _post_checkout(client, app, user, payments, {'plan': 'pro'})
    assert (resp.status_code, resp.get_json()['code'], captured) == (409, 'already_subscribed', {})


# ---------------------------------------------------------------------------
# 2 / 3 /upgrade
# ---------------------------------------------------------------------------

class FakeStripeSubscription:
    """Minimal stateful stand-in for stripe.Subscription.retrieve / modify."""

    def __init__(self, sub_id, price, interval, after=None):
        self.sub_id = sub_id
        self.price = {'id': price, 'recurring': {'interval': interval}, 'metadata': {}}
        self.after = after or {}
        self.modify_calls = []

    def _sub(self):
        return {'id': self.sub_id, 'customer': 'cus_up', 'status': 'active',
                'items': {'data': [{'id': 'si_1', 'price': self.price}]}}

    def retrieve(self, sub_id, **kwargs):
        sub = self._sub()
        if kwargs.get('expand'):
            sub.update(self.after)
        return sub

    def modify(self, sub_id, **kwargs):
        self.modify_calls.append(kwargs)
        if not self.after.get('pending_update'):
            new_price = kwargs['items'][0]['price']
            interval = 'year' if 'year' in new_price else 'month'
            self.price = {'id': new_price, 'recurring': {'interval': interval}, 'metadata': {}}
        return self._sub()


def _upgrade(client, app, user, fake, body, headers=None):
    with patch('stripe.Subscription.retrieve', side_effect=fake.retrieve), \
            patch('stripe.Subscription.modify', side_effect=fake.modify):
        return client.post(f'{PREFIX}/upgrade', json=body, headers={**auth_headers(app, user), **(headers or {})})


def _subscriber(db, User, **kw):
    return make_user(db, User, stripe_customer_id='cus_up', stripe_subscription_id='sub_up',
                     plan_name='pro', plan_status='active', **kw)


def test_upgrade_keeps_yearly_interval_and_sets_plan_from_returned_price(full):
    app, db, User, payments, client = full
    user = _subscriber(db, User)
    fake = FakeStripeSubscription('sub_up', PRO_YEARLY, 'year')
    resp = _upgrade(client, app, user, fake, {'plan': 'business'})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['new_plan'] == 'business'
    assert resp.get_json()['billing_interval'] == 'year'
    call = fake.modify_calls[0]
    assert call['items'][0]['price'] == 'price_biz_year'
    assert (call['payment_behavior'], call['proration_behavior']) == ('pending_if_incomplete', 'always_invoice')
    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert fresh.plan_name == 'business'  # via plan config: the price has no plan_name metadata
    assert fresh.subscription_metadata['paymentsvc']['billing_interval'] == 'year'


def test_upgrade_uses_a_new_idempotency_key_per_request(full):
    app, db, User, payments, client = full
    user = _subscriber(db, User)
    fake = FakeStripeSubscription('sub_up', PRO_MONTHLY, 'month')
    for plan in ('business', 'pro', 'business'):
        assert _upgrade(client, app, user, fake, {'plan': plan}).status_code == 200
    keys = [c['idempotency_key'] for c in fake.modify_calls]
    assert len(set(keys)) == 3  # A -> B -> A -> B is three real changes, not a cached no-op
    db.session.expire_all()
    assert User.query.get(user.id).plan_name == 'business'

    # A client retry of the same call (same Idempotency-Key header) reuses its key.
    fake.modify_calls.clear()
    for _ in range(2):
        _upgrade(client, app, user, fake, {'plan': 'pro'}, headers={'Idempotency-Key': 'click-42'})
    assert fake.modify_calls[0]['idempotency_key'] == fake.modify_calls[1]['idempotency_key']


@pytest.mark.parametrize('pi_status,code,secret', [('requires_action', 'requires_action', 'pi_up_secret'),
                                                   ('requires_payment_method', 'payment_failed', None)])
def test_upgrade_payment_failure_is_402_and_plan_unchanged(full, pi_status, code, secret):
    app, db, User, payments, client = full
    user = _subscriber(db, User)
    after = {'pending_update': {'subscription_items': [{'price': BIZ_MONTHLY}]},
             'latest_invoice': {'id': 'in_up', 'status': 'open', 'amount_due': 500, 'amount_remaining': 500,
                                'hosted_invoice_url': 'https://invoice.stripe.com/in_up', 'payment_intent': 'pi_up'}}
    fake = FakeStripeSubscription('sub_up', PRO_MONTHLY, 'month', after=after)
    with patch('stripe.PaymentIntent.retrieve', return_value={'status': pi_status, 'client_secret': 'pi_up_secret'}):
        resp = _upgrade(client, app, user, fake, {'plan': 'business'})
    body = resp.get_json()
    assert resp.status_code == 402
    assert (body['code'], body['client_secret'], body['hosted_invoice_url']) == \
        (code, secret, 'https://invoice.stripe.com/in_up')
    db.session.expire_all()
    assert User.query.get(user.id).plan_name == 'pro'


def test_cancel_uses_per_request_keys(full):
    app, db, User, payments, client = full
    user = _subscriber(db, User)
    sub = {'id': 'sub_up', 'customer': 'cus_up', 'status': 'active', 'cancel_at_period_end': True,
           'items': {'data': []}}
    with patch.object(payments.subscription_manager, 'cancel_subscription', return_value=sub) as cancel:
        client.post(f'{PREFIX}/cancel', json={}, headers=auth_headers(app, user))
        client.post(f'{PREFIX}/cancel', json={}, headers={**auth_headers(app, user), 'Idempotency-Key': 'k1'})
    assert cancel.call_args_list[0].kwargs['idempotency_key'] is None  # retry decorator makes one per call
    assert cancel.call_args_list[1].kwargs['idempotency_key'].startswith('paymentsvc_cancel_')


# ---------------------------------------------------------------------------
# 8 redirect URLs
# ---------------------------------------------------------------------------

def test_localhost_defaults_are_logged_outside_debug(caplog):
    localhost = {'PAYMENTSVC_SUCCESS_URL': 'http://localhost:3000/success'}
    with caplog.at_level(logging.ERROR, logger='flask_headless_payments.core'):
        build_app(config=localhost)
    assert any('PAYMENTSVC_SUCCESS_URL' in r.message for r in caplog.records)
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger='flask_headless_payments.core'):
        build_app(config=dict(localhost, TESTING=True))
    assert not any('PAYMENTSVC_SUCCESS_URL' in r.message for r in caplog.records)


def test_rejected_redirect_is_logged_with_origin_or_rejected_when_strict(full, caplog):
    app, db, User, payments, client = full
    user = make_user(db, User)
    with caplog.at_level(logging.WARNING):
        resp, captured = _post_checkout(client, app, user, payments,
                                        {'plan': 'pro', 'success_url': 'https://evil.example/x'})
    assert resp.status_code == 200 and captured['success_url'] is None
    assert any("'https://evil.example'" in r.message for r in caplog.records)
    app.config['PAYMENTSVC_REJECT_INVALID_REDIRECTS'] = True
    resp, captured = _post_checkout(client, app, user, payments, {'plan': 'pro', 'cancel_url': 'https://evil.example'})
    assert (resp.status_code, resp.get_json()['code'], resp.get_json()['field']) == \
        (400, 'invalid_redirect', 'cancel_url')


# ---------------------------------------------------------------------------
# 10 error handler scoping
# ---------------------------------------------------------------------------

def test_error_handlers_do_not_hijack_the_host_app(full):
    app, db, User, payments, client = full

    @app.route('/host-boom')
    def boom():
        raise RuntimeError('host bug')

    missing = client.get('/no-such-page')
    assert missing.status_code == 404 and not missing.is_json
    boom_resp = client.get('/host-boom')
    assert boom_resp.status_code == 500 and not boom_resp.is_json
    assert Exception not in (app.error_handler_spec.get(None, {}).get(None) or {})


def test_app_scope_option_restores_app_wide_handlers():
    app, db, User, payments = build_app(config={'PAYMENTSVC_ERROR_HANDLER_SCOPE': 'app'})
    resp = app.test_client().get('/no-such-page')
    assert resp.status_code == 404 and resp.get_json()['code'] == 'not_found'


def test_handlers_use_generic_messages():
    from flask import Flask, Blueprint
    from flask_headless_payments.errors import register_error_handlers

    app = Flask(__name__)
    bp = Blueprint('t', __name__)

    @bp.route('/invalid')
    def invalid():
        raise stripe.error.InvalidRequestError('No such customer: cus_SECRET123', 'customer')

    @bp.route('/ratelimit')
    def ratelimit():
        raise stripe.error.RateLimitError('slow down')

    register_error_handlers(bp)
    app.register_blueprint(bp)
    client = app.test_client()
    resp = client.get('/invalid')
    assert resp.status_code == 400 and 'cus_SECRET123' not in resp.get_data(as_text=True)
    assert resp.get_json()['code'] == 'payment_provider_error'
    resp = client.get('/ratelimit')
    assert (resp.status_code, resp.get_json()['code'], resp.get_json()['retryable']) == \
        (503, 'service_unavailable', True)


# ---------------------------------------------------------------------------
# 11 / C8 customer key and APP_ID stamping
# ---------------------------------------------------------------------------

def test_app_id_stamps_customer_and_session_and_scopes_customer_key():
    app, db, User, payments = build_app(config={'PAYMENTSVC_APP_ID': 'app_a'})
    with app.app_context():
        client = app.test_client()
        user = make_user(db, User)
        captured = {}
        with patch('stripe.Customer.create', return_value=type('C', (), {'id': 'cus_stamped'})()) as create, \
                patch.object(payments.checkout_manager, 'create_checkout_session',
                             side_effect=lambda **kw: captured.update(kw) or {'id': 'cs', 'url': 'u'}):
            resp = client.post(f'{PREFIX}/checkout', json={'plan': 'pro'}, headers=auth_headers(app, user))
        assert resp.status_code == 200, resp.get_json()
        kwargs = create.call_args.kwargs
        assert kwargs['metadata'] == {'user_id': str(user.id), 'app': 'app_a'}
        key_with_app = kwargs['idempotency_key']
        assert captured['metadata']['app'] == 'app_a'

    from flask_headless_payments.routes.payments import _build_idempotency_key
    assert key_with_app == _build_idempotency_key('customer', 'app_a', user.id, user.email)
    assert key_with_app != _build_idempotency_key('customer', 'paymentsvc', user.id, user.email)


def test_session_metadata_is_copied_to_subscription_and_payment_intent_data():
    app, db, User, payments = build_app()
    with app.app_context():
        with patch('stripe.checkout.Session.create', return_value=type('S', (), {'id': 'cs'})()) as create:
            payments.checkout_manager.create_checkout_session('cus', 'price_pass', mode='payment',
                                                              metadata={'app': 'a', 'user_id': '1'})
            payments.checkout_manager.create_checkout_session('cus', PRO_MONTHLY, metadata={'app': 'a'})
        one_time, sub = (c.kwargs for c in create.call_args_list)
        assert one_time['payment_intent_data']['metadata']['app'] == 'a'
        assert 'subscription_data' not in one_time
        assert sub['subscription_data']['metadata']['app'] == 'a'


# ---------------------------------------------------------------------------
# 12 Stripe globals
# ---------------------------------------------------------------------------

def test_host_stripe_globals_are_not_clobbered():
    old_key, old_version = stripe.api_key, stripe.api_version
    try:
        stripe.api_key, stripe.api_version = 'sk_host', '2024-06-20'
        app, db, User, payments = build_app(config={'STRIPE_API_VERSION': '2023-10-16'})
        assert (stripe.api_key, stripe.api_version) == ('sk_host', '2024-06-20')
        with app.app_context():
            assert payments.subscription_manager.stripe_opts == {
                'api_key': 'sk_test_dummy', 'stripe_version': '2023-10-16'}
    finally:
        stripe.api_key, stripe.api_version = old_key, old_version


# ---------------------------------------------------------------------------
# C7 CORS guard
# ---------------------------------------------------------------------------

def test_cors_guard_strips_origin_reflected_by_another_registration():
    app, db, User, payments = build_app(config={'PAYMENTSVC_CORS_ORIGINS': ['https://app.example.com']})

    @app.after_request
    def reflect_everything(response):  # what a careless app-wide CORS does
        origin = __import__('flask').request.headers.get('Origin')
        if origin:
            response.headers['Access-Control-Allow-Origin'] = origin
            response.headers['Access-Control-Allow-Credentials'] = 'true'
        return response

    @app.route('/elsewhere')
    def elsewhere():
        return 'ok'

    client = app.test_client()
    evil = client.get(f'{PREFIX}/plans', headers={'Origin': 'https://evil.example'})
    assert 'Access-Control-Allow-Origin' not in evil.headers
    assert 'Access-Control-Allow-Credentials' not in evil.headers
    good = client.get(f'{PREFIX}/plans', headers={'Origin': 'https://app.example.com'})
    assert good.headers['Access-Control-Allow-Origin'] == 'https://app.example.com'
    # Outside the payments prefix the guard does nothing.
    assert client.get('/elsewhere', headers={'Origin': 'https://evil.example'}).headers[
        'Access-Control-Allow-Origin'] == 'https://evil.example'


# ---------------------------------------------------------------------------
# 17 usage
# ---------------------------------------------------------------------------

def test_record_and_get_usage_and_track_usage_decorator(full):
    app, db, User, payments, client = full
    from flask_jwt_extended import jwt_required
    from flask_headless_payments import track_usage

    @app.route('/convert', methods=['POST'])
    @jwt_required()
    @track_usage('pdf_conversion', quantity=2)
    def convert():
        return {'ok': True}

    @app.route('/convert-fails', methods=['POST'])
    @jwt_required()
    @track_usage('pdf_conversion')
    def convert_fails():
        return {'error': 'bad file'}, 400

    user = make_user(db, User)
    row = payments.record_usage(user, 'pdf_conversion', 3, metadata={'pages': 10})
    assert (row.action, row.quantity, row.usage_metadata) == ('pdf_conversion', 3, {'pages': 10})
    client.post('/convert', headers=auth_headers(app, user))
    client.post('/convert-fails', headers=auth_headers(app, user))
    assert payments.get_usage(user, 'pdf_conversion') == 5
    assert payments.get_usage(user, 'pdf_conversion', since=datetime.utcnow() + timedelta(minutes=1)) == 0
    assert payments.get_usage(user, 'other') == 0


# ---------------------------------------------------------------------------
# 18 current_user_loader
# ---------------------------------------------------------------------------

def test_current_user_loader_replaces_jwt_for_routes_and_decorators():
    from flask import request
    holder = {}

    def loader():
        email = request.headers.get('X-User')
        return holder['User'].query.filter_by(email=email).first() if email else None

    app, db, User, payments = build_app(current_user_loader=loader)
    holder['User'] = User
    from flask_headless_payments import requires_plan

    @app.route('/pro-only')
    @requires_plan('pro')
    def pro_only():
        return 'ok'

    with app.app_context():
        client = app.test_client()
        user = make_user(db, User, email='cookie@example.com', plan_name='pro', plan_status='active',
                         stripe_subscription_id='sub_cookie')
        resp = client.get(f'{PREFIX}/subscription', headers={'X-User': 'cookie@example.com'})
        assert resp.status_code == 200
        assert resp.get_json()['subscription']['plan_name'] == 'pro'
        anon = client.get(f'{PREFIX}/subscription')
        assert (anon.status_code, anon.get_json()['code']) == (401, 'unauthorized')
        assert client.get('/pro-only', headers={'X-User': user.email}).status_code == 200
        assert client.get('/pro-only').status_code == 401


def test_jwt_errors_keep_their_401_under_blueprint_scoped_handlers(full):
    """The blueprint's catch-all Exception handler must not turn
    flask-jwt-extended's 401s (missing / expired token) into 500s: clients
    refresh on 401 and would never recover from a 500."""
    from flask_jwt_extended import create_access_token
    app, db, User, payments, client = full
    user = make_user(db, User)

    missing = client.get(f'{PREFIX}/subscription')
    assert missing.status_code == 401, missing.get_json()

    with app.app_context():
        expired = create_access_token(identity=str(user.id), expires_delta=timedelta(seconds=-5))
    resp = client.get(f'{PREFIX}/subscription', headers={'Authorization': f'Bearer {expired}'})
    assert resp.status_code == 401, resp.get_json()

    resp = client.post(f'{PREFIX}/cancel', headers={'Authorization': 'Bearer not-a-jwt'})
    assert resp.status_code in (401, 422), resp.get_json()


def test_app_level_handlers_win_over_the_blueprint_catch_all():
    from flask import Blueprint, Flask
    from flask_headless_payments.errors import register_error_handlers

    class AppSpecificError(Exception):
        pass

    app = Flask(__name__)
    bp = Blueprint('bp_under_test', __name__)

    @bp.route('/app-specific')
    def app_specific():
        raise AppSpecificError()

    @bp.route('/boom')
    def boom():
        raise RuntimeError('boom')

    register_error_handlers(bp)
    app.register_blueprint(bp)

    @app.errorhandler(AppSpecificError)
    def _handle(_e):
        return {'error': 'handled by app'}, 418

    client = app.test_client()
    assert client.get('/app-specific').status_code == 418
    resp = client.get('/boom')
    assert resp.status_code == 500
    assert resp.get_json()['code'] == 'internal_error'
