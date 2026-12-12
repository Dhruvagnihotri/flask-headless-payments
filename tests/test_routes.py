"""
HTTP route tests: checkout policy (trial days, redirects, duplicate
subscriptions, billing interval), /checkout/status classification and
session ownership, /cancel, /subscription access fields, CORS scoping,
decorators, and the webhook signature gate.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
import stripe

from conftest import PRO_MONTHLY, PRO_YEARLY, auth_headers, build_app, make_user

PREFIX = '/api/payments'


@pytest.fixture
def client_env():
    app, db, User, payments = build_app()
    with app.app_context():
        yield app, db, User, payments, app.test_client()


def _session(**kw):
    base = {'id': 'cs_test', 'url': 'https://checkout.stripe.com/c/cs_test'}
    base.update(kw)
    return base


def _checkout(client, app, user, body, payments):
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return _session()

    with patch.object(payments.subscription_manager, 'get_or_create_customer', return_value='cus_route'), \
            patch.object(payments.checkout_manager, 'create_checkout_session', side_effect=fake_create):
        resp = client.post(f'{PREFIX}/checkout', json=body, headers=auth_headers(app, user))
    return resp, captured


# ---------------------------------------------------------------------------
# /checkout
# ---------------------------------------------------------------------------

def test_client_trial_days_is_ignored(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User)
    resp, captured = _checkout(client, app, user, {'plan': 'pro', 'trial_days': 730}, payments)
    assert resp.status_code == 200
    assert captured['trial_days'] == 7  # plan metadata trial_days, not 730


def test_plan_level_zero_trial_means_no_trial(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User)
    resp, captured = _checkout(client, app, user, {'plan': 'business'}, payments)
    assert resp.status_code == 200
    assert captured['trial_days'] == 0


def test_trial_days_resolver_and_opt_in_client_value_can_only_shorten():
    seen = []

    def resolver(user, plan, interval, default_days):
        seen.append((plan, interval, default_days))
        return 0 if interval == 'year' else default_days

    app, db, User, payments = build_app(trial_days_resolver=resolver,
                                        config={'PAYMENTSVC_ALLOW_CLIENT_TRIAL_DAYS': True})
    with app.app_context():
        client = app.test_client()
        user = make_user(db, User)
        _, captured = _checkout(client, app, user, {'plan': 'pro', 'trial_days': 3}, payments)
        assert captured['trial_days'] == 3
        _, captured = _checkout(client, app, user, {'plan': 'pro', 'trial_days': 99}, payments)
        assert captured['trial_days'] == 7
        _, captured = _checkout(client, app, user, {'plan': 'pro', 'billing_interval': 'year'}, payments)
        assert captured['trial_days'] == 0
        assert captured['price_id'] == PRO_YEARLY
        assert ('pro', 'year', 7) in seen


def test_offsite_redirect_urls_are_dropped_same_origin_kept(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User)
    _, captured = _checkout(client, app, user, {
        'plan': 'pro',
        'success_url': 'https://evil.example/steal',
        'cancel_url': 'https://app.example.com/pricing?from=checkout',
    }, payments)
    assert captured['success_url'] is None  # falls back to PAYMENTSVC_SUCCESS_URL
    assert captured['cancel_url'] == 'https://app.example.com/pricing?from=checkout'


def test_duplicate_subscription_checkout_is_rejected(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User, plan_name='pro', plan_status='active', stripe_subscription_id='sub_live')
    resp, captured = _checkout(client, app, user, {'plan': 'pro'}, payments)
    assert resp.status_code == 409
    body = resp.get_json()
    assert body['code'] == 'already_subscribed'
    assert body['retryable'] is False
    assert body['error'] == body['message'] and 'already have' in body['message']
    assert captured == {}


def test_pass_holder_can_check_out_a_subscription(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User, plan_name='pro', plan_status='active')  # no stripe_subscription_id
    resp, _ = _checkout(client, app, user, {'plan': 'pro'}, payments)
    assert resp.status_code == 200


def test_checkout_guard_can_reject(client_env):
    app, db, User, payments = build_app(
        checkout_guard=lambda user, plan, interval: ({'error': 'PAYMENT_BLOCKED'}, 403))
    with app.app_context():
        client = app.test_client()
        user = make_user(db, User)
        resp, captured = _checkout(client, app, user, {'plan': 'pro'}, payments)
        assert resp.status_code == 403
        assert captured == {}


@pytest.mark.parametrize('body,expected', [
    (None, 400),
    ({'plan': ['pro']}, 400),
    ({'plan': 'nope'}, 400),
    ({'plan': 'pro', 'billing_interval': 'week'}, 400),
    ({'plan': 'business', 'billing_interval': 'year'}, 400),
])
def test_checkout_input_validation_never_500s(client_env, body, expected):
    app, db, User, payments, client = client_env
    user = make_user(db, User)
    kwargs = {'json': body} if body is not None else {'data': 'not json', 'content_type': 'text/plain'}
    resp = client.post(f'{PREFIX}/checkout', headers=auth_headers(app, user), **kwargs)
    assert resp.status_code == expected


def test_monthly_checkout_uses_monthly_price_and_string_metadata(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User)
    _, captured = _checkout(client, app, user, {'plan': 'pro'}, payments)
    assert captured['price_id'] == PRO_MONTHLY
    assert captured['metadata']['user_id'] == str(user.id)


def test_stripe_outage_maps_to_503(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User)
    with patch.object(payments.subscription_manager, 'get_or_create_customer',
                      side_effect=stripe.error.APIConnectionError('down')):
        resp = client.post(f'{PREFIX}/checkout', json={'plan': 'pro'}, headers=auth_headers(app, user))
    assert resp.status_code == 503
    assert resp.get_json()['retryable'] is True


# ---------------------------------------------------------------------------
# /checkout/status and /subscription
# ---------------------------------------------------------------------------

def _status(client, app, user, session_id=None, session=None):
    url = f'{PREFIX}/checkout/status' + (f'?session_id={session_id}' if session_id else '')
    if session is None:
        return client.get(url, headers=auth_headers(app, user))
    with patch('stripe.checkout.Session.retrieve', return_value=session):
        return client.get(url, headers=auth_headers(app, user))


def test_status_for_pass_holder_is_not_a_subscription(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User, plan_name='pro', plan_status='active')
    data = _status(client, app, user).get_json()
    assert data['ready'] is True
    assert data['has_subscription'] is False
    assert data['is_recurring'] is False
    assert data['access_type'] == 'non_recurring'
    assert 'subscription' not in data['message'].lower()


def test_status_for_recurring_subscriber(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User, plan_name='pro', plan_status='active', stripe_subscription_id='sub_x')
    data = _status(client, app, user).get_json()
    assert (data['status'], data['ready'], data['has_subscription'], data['access_type']) == \
        ('active', True, True, 'subscription')


def test_status_rejects_foreign_session(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User, stripe_customer_id='cus_me')
    foreign = {'id': 'cs_x', 'status': 'complete', 'mode': 'payment', 'customer': 'cus_other',
               'payment_status': 'paid', 'metadata': {}}
    assert _status(client, app, user, 'cs_x', foreign).status_code == 403
    # A customerless session with no metadata cannot be claimed either.
    anonymous = dict(foreign, customer=None)
    assert _status(client, app, user, 'cs_x', anonymous).status_code == 403


def test_status_customerless_one_time_session_owned_via_metadata(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User)
    session = {'id': 'cs_pass', 'status': 'complete', 'mode': 'payment', 'customer': None,
               'payment_status': 'paid', 'metadata': {'user_id': str(user.id)}}
    data = _status(client, app, user, 'cs_pass', session).get_json()
    assert (data['status'], data['ready']) == ('complete', True)


def test_status_subscription_session_waits_for_matching_subscription(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User, stripe_customer_id='cus_wait', plan_name='pro', plan_status='active')
    session = {'id': 'cs_sub', 'status': 'complete', 'mode': 'subscription', 'customer': 'cus_wait',
               'subscription': 'sub_wait', 'metadata': {}}
    # A pass holder's existing access must not be mistaken for the new subscription.
    assert _status(client, app, user, 'cs_sub', session).get_json()['status'] == 'processing'
    user.stripe_subscription_id = 'sub_wait'
    db.session.commit()
    data = _status(client, app, user, 'cs_sub', session).get_json()
    assert (data['status'], data['ready']) == ('active', True)


def test_default_free_user_has_no_active_access(client_env):
    app, db, User, payments, client = client_env
    free = make_user(db, User, plan_name='free', plan_status='active')
    sub_without_plan_name = make_user(db, User, plan_name='free', plan_status='active',
                                      stripe_subscription_id='sub_meta_less')
    assert (free.has_active_access(), free.access_type()) == (False, 'none')
    # A real subscriber whose price had no plan_name metadata keeps access.
    assert sub_without_plan_name.has_active_access() is True


def test_subscription_endpoint_exposes_access_fields(client_env):
    app, db, User, payments, client = client_env
    passer = make_user(db, User, plan_name='pro', plan_status='active')
    sub = make_user(db, User, plan_name='pro', plan_status='trialing', stripe_subscription_id='sub_t')
    p = client.get(f'{PREFIX}/subscription', headers=auth_headers(app, passer)).get_json()['subscription']
    s = client.get(f'{PREFIX}/subscription', headers=auth_headers(app, sub)).get_json()['subscription']
    assert (p['is_subscribed'], p['has_active_access'], p['access_type']) == (False, True, 'non_recurring')
    assert (s['is_subscribed'], s['has_recurring_subscription'], s['access_type']) == (True, True, 'trial')


# ---------------------------------------------------------------------------
# /cancel, /portal, /upgrade
# ---------------------------------------------------------------------------

def test_cancel_string_false_cancels_immediately_and_clears_subscription(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User, plan_name='pro', plan_status='active', stripe_subscription_id='sub_c',
                     stripe_customer_id='cus_c')
    canceled = {'id': 'sub_c', 'customer': 'cus_c', 'status': 'canceled', 'cancel_at_period_end': False,
                'items': {'data': []}}
    with patch.object(payments.subscription_manager, 'cancel_subscription', return_value=canceled) as cancel:
        resp = client.post(f'{PREFIX}/cancel', json={'at_period_end': 'false'}, headers=auth_headers(app, user))
    assert resp.status_code == 200
    assert cancel.call_args.kwargs['at_period_end'] is False
    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert (fresh.plan_status, fresh.stripe_subscription_id) == ('canceled', None)


def test_cancel_without_live_subscription_is_400(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User, plan_status='canceled', stripe_subscription_id='sub_dead')
    resp = client.post(f'{PREFIX}/cancel', json={}, headers=auth_headers(app, user))
    assert resp.status_code == 400


def test_portal_return_url_is_validated(client_env):
    app, db, User, payments, client = client_env
    user = make_user(db, User, stripe_customer_id='cus_p')
    with patch.object(payments.checkout_manager, 'create_portal_session',
                      return_value={'url': 'https://billing.stripe.com/p'}) as portal:
        client.post(f'{PREFIX}/portal', json={'return_url': 'https://evil.example'},
                    headers=auth_headers(app, user))
        assert portal.call_args.kwargs['return_url'] is None
        client.post(f'{PREFIX}/portal', json={'return_url': 'https://app.example.com/settings'},
                    headers=auth_headers(app, user))
        assert portal.call_args.kwargs['return_url'] == 'https://app.example.com/settings'


def test_idempotency_keys_change_across_windows():
    from flask_headless_payments.routes.payments import _build_idempotency_key
    with patch('time.time', return_value=1_000_000):
        a = _build_idempotency_key('cancel', 1, 'sub', True, window=600)
        b = _build_idempotency_key('cancel', 1, 'sub', True, window=600)
    with patch('time.time', return_value=1_000_000 + 601):
        c = _build_idempotency_key('cancel', 1, 'sub', True, window=600)
    assert a == b != c


# ---------------------------------------------------------------------------
# CORS, decorators, webhook gate
# ---------------------------------------------------------------------------

def test_wildcard_cors_never_allows_credentials_and_is_scoped(client_env):
    app, db, User, payments, client = client_env

    @app.route('/not-payments')
    def other():
        return 'ok'

    resp = client.get(f'{PREFIX}/plans', headers={'Origin': 'https://evil.example'})
    assert resp.headers.get('Access-Control-Allow-Credentials') is None
    other_resp = client.get('/not-payments', headers={'Origin': 'https://evil.example'})
    assert 'Access-Control-Allow-Origin' not in other_resp.headers


def test_cors_falls_back_to_explicit_auth_origins():
    app, db, User, payments = build_app(config={'AUTHSVC_CORS_ORIGINS': ['https://app.example.com']})
    client = app.test_client()
    ok = client.get(f'{PREFIX}/plans', headers={'Origin': 'https://app.example.com'})
    bad = client.get(f'{PREFIX}/plans', headers={'Origin': 'https://evil.example'})
    assert ok.headers.get('Access-Control-Allow-Origin') == 'https://app.example.com'
    assert ok.headers.get('Access-Control-Allow-Credentials') == 'true'
    assert 'Access-Control-Allow-Origin' not in bad.headers


def test_requires_plan_still_admits_pass_holders(client_env):
    app, db, User, payments, client = client_env
    from flask_jwt_extended import jwt_required
    from flask_headless_payments import requires_plan, requires_active_subscription

    @app.route('/pro-feature')
    @jwt_required()
    @requires_plan('pro')
    def pro_feature():
        return 'ok'

    @app.route('/any-paid')
    @jwt_required()
    @requires_active_subscription
    def any_paid():
        return 'ok'

    passer = make_user(db, User, plan_name='pro', plan_status='active')
    free = make_user(db, User)
    assert client.get('/pro-feature', headers=auth_headers(app, passer)).status_code == 200
    assert client.get('/any-paid', headers=auth_headers(app, passer)).status_code == 200
    assert client.get('/pro-feature', headers=auth_headers(app, free)).status_code == 403


def test_webhook_without_signature_is_rejected(client_env):
    app, db, User, payments, client = client_env
    resp = client.post(f'{PREFIX}/webhook', data=b'{}', content_type='application/json')
    assert resp.status_code == 400


def test_webhook_with_bad_signature_is_rejected(client_env):
    app, db, User, payments, client = client_env
    resp = client.post(f'{PREFIX}/webhook', data=b'{"id": "evt"}', content_type='application/json',
                       headers={'Stripe-Signature': 't=1,v1=deadbeef'})
    assert resp.status_code == 400


def test_signed_webhook_is_processed(client_env):
    """Real signature path with stripe's own signing scheme."""
    import hashlib
    import hmac
    import json
    import time as _time

    app, db, User, payments, client = client_env
    make_user(db, User, stripe_customer_id='cus_signed')
    body = json.dumps({
        'id': 'evt_signed', 'object': 'event', 'type': 'customer.subscription.created',
        'data': {'object': {'id': 'sub_signed', 'object': 'subscription', 'customer': 'cus_signed',
                            'status': 'active', 'items': {'object': 'list', 'data': []}}},
    })
    ts = int(_time.time())
    sig = hmac.new(b'whsec_dummy', f'{ts}.{body}'.encode(), hashlib.sha256).hexdigest()
    resp = client.post(f'{PREFIX}/webhook', data=body, content_type='application/json',
                       headers={'Stripe-Signature': f't={ts},v1={sig}'})
    assert resp.status_code == 200, resp.get_json()
    assert User.query.filter_by(stripe_customer_id='cus_signed').one().stripe_subscription_id == 'sub_signed'


def test_cors_guard_supports_regex_and_pattern_origins_and_exact_prefix():
    import re
    app, db, User, payments = build_app(config={
        'PAYMENTSVC_CORS_ORIGINS': [
            re.compile(r'^https://preview-[a-z0-9]+\.example\.com$'),
            r'^https://.*\.vercel\.app$',
        ],
    })

    @app.route('/api/payments_v2/ping')
    def sibling():
        return 'ok'

    client = app.test_client()
    ok_re = client.get(f'{PREFIX}/plans', headers={'Origin': 'https://preview-abc123.example.com'})
    ok_str = client.get(f'{PREFIX}/plans', headers={'Origin': 'https://my-branch.vercel.app'})
    bad = client.get(f'{PREFIX}/plans', headers={'Origin': 'https://evil.example'})
    assert ok_re.headers.get('Access-Control-Allow-Origin') == 'https://preview-abc123.example.com'
    assert ok_re.headers.get('Access-Control-Allow-Credentials') == 'true'
    assert ok_str.headers.get('Access-Control-Allow-Origin') == 'https://my-branch.vercel.app'
    assert ok_str.headers.get('Access-Control-Allow-Credentials') == 'true'
    assert 'Access-Control-Allow-Origin' not in bad.headers
    sib = client.get('/api/payments_v2/ping', headers={'Origin': 'https://preview-abc123.example.com'})
    assert sib.status_code == 200
    assert 'Access-Control-Allow-Origin' not in sib.headers


def test_upgrade_reports_requested_plan_when_plan_from_price_config_is_false():
    app, db, User, payments = build_app(config={
        'PAYMENTSVC_PLAN_FROM_PRICE_CONFIG': False,
        'PAYMENTSVC_PLANS': {
            'free': {'name': 'Free', 'price_id': None},
            'pro': {'name': 'Pro', 'price_id': 'price_pro_m'},
            'business': {'name': 'Business', 'price_id': 'price_biz_m'},
        },
    })
    client = app.test_client()
    with app.app_context():
        user = make_user(db, User, plan_name='pro', plan_status='active',
                         stripe_subscription_id='sub_noconf', stripe_customer_id='cus_noconf')
        sub_after = {
            'id': 'sub_noconf', 'customer': 'cus_noconf', 'status': 'active',
            'items': {'data': [{'price': {'id': 'price_biz_m', 'recurring': {'interval': 'month'}, 'metadata': {}}}]},
        }
        with patch.object(payments.subscription_manager, 'retrieve_subscription', return_value=sub_after), \
             patch.object(payments.subscription_manager, 'update_subscription', return_value=sub_after):
            resp = client.post(f'{PREFIX}/upgrade', json={'plan': 'business', 'billing_interval': 'month'},
                               headers=auth_headers(app, user))
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['new_plan'] == 'business'


def test_immediate_cancel_still_fires_subscription_deleted_callbacks(client_env):
    from conftest import event
    app, db, User, payments, client = client_env
    wm = payments.webhook_manager
    user = make_user(db, User, plan_name='pro', plan_status='active', stripe_subscription_id='sub_imm',
                     stripe_customer_id='cus_imm')
    seen = []
    wm.register_post_commit_callback(
        'customer.subscription.deleted',
        lambda d, m, u: seen.append((
            d['id'],
            u.id if u else None,
            getattr(u, '_prev_plan_status', None),
            getattr(u, '_prev_plan_name', None),
        )),
    )

    canceled = {'id': 'sub_imm', 'customer': 'cus_imm', 'status': 'canceled', 'cancel_at_period_end': False,
                'items': {'data': [{'price': {'id': 'price_pro_month', 'recurring': {'interval': 'month'}}}]}}
    with patch.object(payments.subscription_manager, 'cancel_subscription', return_value=canceled):
        resp = client.post(f'{PREFIX}/cancel', json={'at_period_end': False}, headers=auth_headers(app, user))
    assert resp.status_code == 200

    assert wm.process_event(event('customer.subscription.deleted', canceled)) is True
    assert seen == [('sub_imm', user.id, 'active', 'pro')]
    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert fresh.plan_status == 'canceled'
    assert fresh.stripe_subscription_id is None
    assert '_paymentsvc_pending_delete' not in (fresh.subscription_metadata or {})
