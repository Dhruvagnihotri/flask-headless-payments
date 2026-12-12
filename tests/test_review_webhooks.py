"""
Regression tests for the 0.3.0 review fixes on the webhook side:
callback retry (4), refetch default (6), duplicate subscriptions (7),
refunds / disputes / async checkout and other events (9), payment dedupe
without an InvoicePayment answer (15), plan from price id (1), one-time
products (C6), shared Stripe accounts (C8) and extensibility (18).
"""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import stripe

from conftest import (
    BIZ_MONTHLY,
    PLANS,
    PRO_MONTHLY,
    build_app,
    classic_subscription,
    event,
    flexible_subscription_invoice,
    make_user,
    payment_intent,
)

PASS_PLANS = dict(PLANS, day_pass={
    'name': 'Day Pass', 'mode': 'payment', 'price_id': 'price_pass',
    'access_days': 1, 'grants_plan': 'pro', 'amount': 299, 'currency': 'usd',
})


def _sub_without_plan_metadata(sub_id, customer, price, status='active'):
    sub = classic_subscription(sub_id, customer, status=status, price=price)
    sub['items']['data'][0]['price'] = {'id': price, 'metadata': {}}
    return sub


def _fresh(User, user):
    from flask_headless_payments.extensions import get_db
    get_db().session.expire_all()
    return User.query.get(user.id)


# ---------------------------------------------------------------------------
# 1. Plan from price id when the price has no plan_name metadata
# ---------------------------------------------------------------------------

def test_portal_plan_change_without_price_metadata_updates_plan_name(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_portal')
    assert wm.process_event(event('customer.subscription.created',
                                  _sub_without_plan_metadata('sub_portal', 'cus_portal', PRO_MONTHLY)))
    assert _fresh(User, user).plan_name == 'pro'
    # Customer Portal switches the price to Business (no metadata on the price).
    assert wm.process_event(event('customer.subscription.updated',
                                  _sub_without_plan_metadata('sub_portal', 'cus_portal', BIZ_MONTHLY)))
    fresh = _fresh(User, user)
    assert fresh.plan_name == 'business'
    assert fresh.subscription_metadata['paymentsvc'] == {'price_id': BIZ_MONTHLY, 'billing_interval': 'month'}


def test_price_metadata_still_wins_over_config(env):
    app, db, User, payments = env
    user = make_user(db, User, stripe_customer_id='cus_meta_first')
    sub = classic_subscription('sub_mf', 'cus_meta_first', price=BIZ_MONTHLY)  # metadata says 'pro'
    assert payments.webhook_manager.process_event(event('customer.subscription.created', sub))
    assert _fresh(User, user).plan_name == 'pro'


def test_record_price_keeps_app_keys_in_subscription_metadata(env):
    app, db, User, payments = env
    user = make_user(db, User, stripe_customer_id='cus_keep', subscription_metadata={'trial_used_at': 'x'})
    assert payments.webhook_manager.process_event(
        event('customer.subscription.created', classic_subscription('sub_keep', 'cus_keep')))
    meta = _fresh(User, user).subscription_metadata
    assert meta['trial_used_at'] == 'x'
    assert meta['paymentsvc']['price_id'] == PRO_MONTHLY


# ---------------------------------------------------------------------------
# 4. Failed post-commit callbacks are retried, handlers are not re-run
# ---------------------------------------------------------------------------

def test_failed_callback_marks_event_and_redelivery_reruns_only_failed_callback(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_retry_cb', plan_status=None)
    calls = {'flaky': 0, 'good': 0}
    seen_users = []

    def flaky(data, model, u):
        calls['flaky'] += 1
        seen_users.append((u.id if u else None, getattr(u, '_prev_plan_status', 'missing')))
        if calls['flaky'] == 1:
            raise RuntimeError('mail server down')

    def good(data, model, u):
        calls['good'] += 1

    wm.register_post_commit_callback('customer.subscription.created', flaky)
    wm.register_post_commit_callback('customer.subscription.created', good)
    e = event('customer.subscription.created', classic_subscription('sub_rcb', 'cus_retry_cb'))

    assert wm.process_event(e) is False
    row = payments.webhook_event_model.query.filter_by(stripe_event_id=e['id']).one()
    assert row.processed is False
    assert row.error.startswith('[paymentsvc:callbacks_failed]')
    assert 'mail server down' in row.error
    assert _fresh(User, user).stripe_subscription_id == 'sub_rcb'  # handler committed

    # Stripe redelivers: handlers are not re-run, only the failed callback.
    assert wm.process_event(e) is True
    assert calls == {'flaky': 2, 'good': 1}
    # The retry gets the same user and the same pre-event status.
    assert seen_users[0] == seen_users[1]
    assert seen_users[0][0] == user.id and seen_users[0][1] != 'missing'
    assert payments.subscription_event_model.query.filter_by(stripe_subscription_id='sub_rcb').count() == 1
    row = payments.webhook_event_model.query.filter_by(stripe_event_id=e['id']).one()
    assert (row.processed, row.error) == (True, None)

    # A third delivery is a plain duplicate.
    assert wm.process_event(e) is True
    assert calls == {'flaky': 2, 'good': 1}


def test_callback_retry_can_be_disabled():
    app, db, User, payments = build_app(config={'PAYMENTSVC_RETRY_FAILED_CALLBACKS': False})
    with app.app_context():
        wm = payments.webhook_manager
        make_user(db, User, stripe_customer_id='cus_noretry')
        wm.register_post_commit_callback('customer.subscription.created',
                                         lambda d, m, u: (_ for _ in ()).throw(RuntimeError('x')))
        e = event('customer.subscription.created', classic_subscription('sub_nr', 'cus_noretry'))
        assert wm.process_event(e) is True
        assert payments.webhook_event_model.query.filter_by(stripe_event_id=e['id']).one().processed is True


def test_public_process_event_and_replay_variants(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_pub')
    calls = []
    wm.register_post_commit_callback('customer.subscription.created', lambda d, m, u: calls.append(u.id))

    assert payments.process_event(event('customer.subscription.created',
                                        classic_subscription('sub_pub', 'cus_pub')), run_callbacks=False)
    assert calls == []
    assert _fresh(User, user).stripe_subscription_id == 'sub_pub'

    synthetic = {'type': 'customer.subscription.updated',
                 'data': {'object': classic_subscription('sub_pub', 'cus_pub', cancel_at_period_end=True)}}
    wm.register_post_commit_callback('customer.subscription.updated', lambda d, m, u: calls.append(('upd', u.id)))
    assert payments.process_event(synthetic)
    assert calls == [('upd', user.id)]
    assert _fresh(User, user).cancel_at_period_end is True
    assert payments.webhook_event_model.query.count() == 1  # the synthetic one left no row


def test_private_reconcile_entry_points_keep_working(env):
    """PDFCourt's reconcile job calls these two private methods directly."""
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_rec')
    seen = []
    wm.register_post_commit_callback('customer.subscription.created', lambda d, m, u: seen.append(u.id))
    affected = wm._handle_default_event('customer.subscription.created',
                                        classic_subscription('sub_rec', 'cus_rec'), commit=True)
    assert affected.id == user.id
    assert wm._run_post_commit_callbacks('customer.subscription.created',
                                         classic_subscription('sub_rec', 'cus_rec'), affected) == []
    assert seen == [user.id]


def test_custom_handler_can_return_affected_user(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_custom')
    seen = []

    def handler(data, db_, user_model, commit=False):
        return user_model.query.filter_by(stripe_customer_id=data['customer']).first()

    payments.register_webhook_handler('customer.subscription.created', handler)
    wm.register_post_commit_callback('customer.subscription.created', lambda d, m, u: seen.append(u))
    assert wm.process_event(event('customer.subscription.created', classic_subscription('sub_c', 'cus_custom')))
    assert [u.id for u in seen] == [user.id]


# ---------------------------------------------------------------------------
# 6. Refetch is on by default and falls back to the payload
# ---------------------------------------------------------------------------

def test_refetch_is_default_and_stale_update_cannot_regress(env):
    app, db, User, payments = env
    assert app.config['PAYMENTSVC_WEBHOOK_REFETCH_SUBSCRIPTIONS'] is True
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_order')
    live = classic_subscription('sub_order', 'cus_order', status='active')
    stale = classic_subscription('sub_order', 'cus_order', status='trialing')
    with patch('stripe.Subscription.retrieve', return_value=live):
        assert wm.process_event(event('customer.subscription.updated', stale))
    assert _fresh(User, user).plan_status == 'active'


def test_refetch_failure_uses_payload(env):
    app, db, User, payments = env
    user = make_user(db, User, stripe_customer_id='cus_fallback')
    # conftest makes stripe.Subscription.retrieve fail like an outage.
    assert payments.webhook_manager.process_event(
        event('customer.subscription.created', classic_subscription('sub_fb', 'cus_fallback', status='trialing')))
    assert _fresh(User, user).plan_status == 'trialing'


# ---------------------------------------------------------------------------
# 7. Duplicate subscriptions
# ---------------------------------------------------------------------------

def test_second_live_subscription_does_not_flip_link_and_fires_callback(env, caplog):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_two_tabs')
    dupes = []
    from flask_headless_payments.managers.webhook_manager import DUPLICATE_SUBSCRIPTION_EVENT
    wm.register_post_commit_callback(DUPLICATE_SUBSCRIPTION_EVENT, lambda d, m, u: dupes.append((d['id'], u.id)))

    assert wm.process_event(event('customer.subscription.created', classic_subscription('sub_tab1', 'cus_two_tabs')))
    with caplog.at_level('ERROR'):
        assert wm.process_event(event('customer.subscription.created',
                                      classic_subscription('sub_tab2', 'cus_two_tabs')))
        assert wm.process_event(event('customer.subscription.updated',
                                      classic_subscription('sub_tab2', 'cus_two_tabs')))
    assert _fresh(User, user).stripe_subscription_id == 'sub_tab1'
    assert dupes == [('sub_tab2', user.id)]  # once, from 'created'
    assert any('DUPLICATE SUBSCRIPTION' in r.message for r in caplog.records)


def test_duplicate_auto_cancel_option():
    app, db, User, payments = build_app(config={'PAYMENTSVC_AUTO_CANCEL_DUPLICATE_SUBSCRIPTIONS': True})
    with app.app_context():
        wm = payments.webhook_manager
        make_user(db, User, stripe_customer_id='cus_auto', plan_status='active', stripe_subscription_id='sub_keep',
                  plan_name='pro')
        with patch.object(payments.subscription_manager, 'cancel_subscription') as cancel:
            assert wm.process_event(event('customer.subscription.created', classic_subscription('sub_dupe', 'cus_auto')))
        cancel.assert_called_once_with(subscription_id='sub_dupe', at_period_end=False)


def test_new_subscription_links_when_old_one_is_already_dead_at_stripe(env):
    """The old subscription's deleted event is late: not a duplicate."""
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_resub2', plan_status='active',
                     stripe_subscription_id='sub_old', plan_name='pro')
    subs = {'sub_old': classic_subscription('sub_old', 'cus_resub2', status='canceled'),
            'sub_new': classic_subscription('sub_new', 'cus_resub2')}
    with patch('stripe.Subscription.retrieve', side_effect=lambda sid, **_: subs[sid]):
        assert wm.process_event(event('customer.subscription.created', subs['sub_new']))
        assert wm.process_event(event('customer.subscription.deleted', subs['sub_old']))
    fresh = _fresh(User, user)
    assert (fresh.stripe_subscription_id, fresh.plan_status) == ('sub_new', 'active')


# ---------------------------------------------------------------------------
# 9. Refunds, disputes, async checkout and other events
# ---------------------------------------------------------------------------

def _record_pi(wm, customer, pi_id='pi_r', amount=1000):
    assert wm.process_event(event('payment_intent.succeeded', payment_intent(pi_id, customer=customer, amount=amount)))


def test_charge_refunded_full_and_partial_and_callbacks_get_user(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_ref')
    seen = []
    wm.register_post_commit_callback('charge.refunded', lambda d, m, u: seen.append(u.id if u else None))
    _record_pi(wm, 'cus_ref', 'pi_part')
    _record_pi(wm, 'cus_ref', 'pi_full')

    partial = {'id': 'ch_1', 'object': 'charge', 'payment_intent': 'pi_part', 'customer': None,
               'amount': 1000, 'amount_refunded': 400, 'refunded': False}
    full = {'id': 'ch_2', 'object': 'charge', 'payment_intent': 'pi_full', 'customer': None,
            'amount': 1000, 'amount_refunded': 1000, 'refunded': True}
    assert wm.process_event(event('charge.refunded', partial))
    assert wm.process_event(event('charge.refunded', full))
    pm = payments.payment_model
    assert pm.query.filter_by(stripe_payment_intent_id='pi_part').one().status == 'partially_refunded'
    assert pm.query.filter_by(stripe_payment_intent_id='pi_full').one().status == 'refunded'
    assert seen == [user.id, user.id]


def test_dispute_marks_payment_and_resolves_user(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_disp')
    seen = []
    wm.register_post_commit_callback('charge.dispute.created', lambda d, m, u: seen.append(u.id))
    wm.register_post_commit_callback('radar.early_fraud_warning.created', lambda d, m, u: seen.append(('efw', u.id)))
    _record_pi(wm, 'cus_disp', 'pi_disp')
    assert wm.process_event(event('charge.dispute.created',
                                  {'id': 'dp_1', 'object': 'dispute', 'charge': 'ch_d', 'payment_intent': 'pi_disp'}))
    assert wm.process_event(event('radar.early_fraud_warning.created',
                                  {'id': 'issfr_1', 'object': 'radar.early_fraud_warning', 'charge': 'ch_d',
                                   'payment_intent': 'pi_disp'}))
    assert payments.payment_model.query.filter_by(stripe_payment_intent_id='pi_disp').one().status == 'disputed'
    assert seen == [user.id, ('efw', user.id)]


def test_paused_resumed_trial_will_end_action_required_and_expired(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_misc')
    seen = []
    for t in ('customer.subscription.trial_will_end', 'invoice.payment_action_required',
              'checkout.session.expired'):
        wm.register_post_commit_callback(t, lambda d, m, u, t=t: seen.append((t, u.id if u else None, d.get('paid'))))

    assert wm.process_event(event('customer.subscription.created', classic_subscription('sub_m', 'cus_misc')))
    assert wm.process_event(event('customer.subscription.paused',
                                  classic_subscription('sub_m', 'cus_misc', status='paused')))
    fresh = _fresh(User, user)
    assert (fresh.plan_status, fresh.has_active_access()) == ('paused', False)
    assert wm.process_event(event('customer.subscription.resumed', classic_subscription('sub_m', 'cus_misc')))
    assert _fresh(User, user).plan_status == 'active'

    assert wm.process_event(event('customer.subscription.trial_will_end',
                                  classic_subscription('sub_m', 'cus_misc', status='trialing')))
    assert wm.process_event(event('invoice.payment_action_required',
                                  flexible_subscription_invoice('in_act', 'cus_misc', 'sub_m')))
    assert wm.process_event(event('checkout.session.expired',
                                  {'id': 'cs_exp', 'object': 'checkout.session', 'mode': 'subscription',
                                   'customer': 'cus_misc', 'status': 'expired', 'metadata': {}}))
    assert seen == [
        ('customer.subscription.trial_will_end', user.id, None),
        ('invoice.payment_action_required', user.id, None),
        ('checkout.session.expired', user.id, False),
    ]


# ---------------------------------------------------------------------------
# C6. One-time products
# ---------------------------------------------------------------------------

def _pass_session(session_id, user, customer='cus_pass1', payment_status='paid', pi='pi_pass1'):
    return {'id': session_id, 'object': 'checkout.session', 'mode': 'payment',
            'payment_status': payment_status, 'customer': customer, 'payment_intent': pi,
            'amount_total': 299, 'currency': 'usd',
            'metadata': {'user_id': str(user.id), 'plan_name': 'day_pass'}}


def _line_items(price='price_pass'):
    return patch('stripe.checkout.Session.list_line_items',
                 return_value={'data': [{'price': {'id': price}}]})


@pytest.fixture
def pass_env():
    app, db, User, payments = build_app(plans=PASS_PLANS, config={'PAYMENTSVC_REVOKE_ACCESS_ON_REFUND': True})
    with app.app_context():
        yield app, db, User, payments


def test_paid_one_time_checkout_grants_stacks_and_is_idempotent(pass_env):
    app, db, User, payments = pass_env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_pass1')
    seen = []
    wm.register_post_commit_callback('checkout.session.completed',
                                     lambda d, m, u: seen.append((u.id if u else None, d['paid'])))
    first = event('checkout.session.completed', _pass_session('cs_p1', user))
    with _line_items():
        assert wm.process_event(first)
        assert wm.process_event(first)  # redelivery: no second grant
    fresh = _fresh(User, user)
    assert (fresh.plan_name, fresh.plan_status) == ('pro', 'active')
    first_end = fresh.current_period_end
    assert timedelta(hours=23) < first_end - datetime.utcnow() <= timedelta(days=1)
    assert fresh.has_active_access() and fresh.access_type() == 'non_recurring'
    assert seen == [(user.id, True)]

    row = payments.payment_model.query.filter_by(stripe_payment_intent_id='pi_pass1').one()
    assert row.payment_metadata['paymentsvc_grant']['session'] == 'cs_p1'

    with _line_items():
        assert wm.process_event(event('checkout.session.completed', _pass_session('cs_p2', user, pi='pi_pass2')))
    assert _fresh(User, user).current_period_end - first_end == timedelta(days=1)

    # Full refund of the second pass takes its day back (REVOKE_ACCESS_ON_REFUND on).
    assert wm.process_event(event('charge.refunded', {
        'id': 'ch_p2', 'object': 'charge', 'payment_intent': 'pi_pass2', 'amount': 299,
        'amount_refunded': 299, 'refunded': True}))
    fresh = _fresh(User, user)
    assert abs((fresh.current_period_end - first_end).total_seconds()) < 1
    assert payments.payment_model.query.filter_by(stripe_payment_intent_id='pi_pass2').one().status == 'refunded'


def test_unpaid_session_waits_for_async_success(pass_env):
    app, db, User, payments = pass_env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_pass1')
    session = _pass_session('cs_async', user, payment_status='unpaid')
    with _line_items():
        assert wm.process_event(event('checkout.session.completed', session))
        assert _fresh(User, user).plan_name == 'free'
        assert wm.process_event(event('checkout.session.async_payment_succeeded', dict(session, payment_status='paid')))
    assert _fresh(User, user).plan_name == 'pro'


def test_one_time_grant_requires_matching_line_item_price(pass_env):
    app, db, User, payments = pass_env
    user = make_user(db, User, stripe_customer_id='cus_pass1')
    with _line_items(price='price_someone_else'):
        assert payments.webhook_manager.process_event(
            event('checkout.session.completed', _pass_session('cs_forged', user)))
    assert _fresh(User, user).plan_name == 'free'


def test_one_time_purchase_leaves_live_subscription_alone(pass_env):
    app, db, User, payments = pass_env
    end = datetime.utcnow() + timedelta(days=20)
    user = make_user(db, User, stripe_customer_id='cus_pass1', stripe_subscription_id='sub_live',
                     plan_name='business', plan_status='active', current_period_end=end)
    with _line_items():
        assert payments.webhook_manager.process_event(
            event('checkout.session.completed', _pass_session('cs_sub_user', user)))
    fresh = _fresh(User, user)
    assert (fresh.plan_name, fresh.current_period_end) == ('business', end)
    assert payments.payment_model.query.filter_by(stripe_payment_intent_id='pi_pass1').count() == 1


def test_expired_non_recurring_access_is_not_access(env):
    app, db, User, payments = env
    expired = make_user(db, User, plan_name='pro', plan_status='active',
                        current_period_end=datetime.utcnow() - timedelta(minutes=1))
    assert (expired.has_active_access(), expired.access_type()) == (False, 'none')
    app.config['PAYMENTSVC_ENFORCE_ACCESS_EXPIRY'] = False
    assert expired.has_active_access() is True


# ---------------------------------------------------------------------------
# 13. past_due grace
# ---------------------------------------------------------------------------

def test_past_due_grace_days():
    app, db, User, payments = build_app(config={'PAYMENTSVC_PAST_DUE_GRACE_DAYS': 3})
    with app.app_context():
        recent = make_user(db, User, plan_name='pro', plan_status='past_due', stripe_subscription_id='sub_pd1',
                           current_period_end=datetime.utcnow() - timedelta(days=1))
        old = make_user(db, User, plan_name='pro', plan_status='past_due', stripe_subscription_id='sub_pd2',
                        current_period_end=datetime.utcnow() - timedelta(days=4))
        assert recent.has_active_access() is True
        assert old.has_active_access() is False
        app.config['PAYMENTSVC_PAST_DUE_GRACE_DAYS'] = 0
        assert recent.has_active_access() is False


# ---------------------------------------------------------------------------
# 15. Payment dedupe when the InvoicePayment lookup gives nothing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('order', ['invoice_first', 'pi_first'])
def test_dedupe_without_invoice_payment_answer(env, order):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_nolookup', stripe_subscription_id='sub_nl',
              plan_status='active', plan_name='pro')
    inv = flexible_subscription_invoice('in_nl', 'cus_nolookup', 'sub_nl')
    pi = payment_intent('pi_nl', customer='cus_nolookup', amount=799)  # no order_reference
    events = [event('invoice.payment_succeeded', inv), event('payment_intent.succeeded', pi)]
    if order == 'pi_first':
        events.reverse()
    for e in events:
        assert wm.process_event(e)
    rows = payments.payment_model.query.all()
    assert len(rows) == 1
    assert (rows[0].stripe_payment_intent_id, rows[0].stripe_invoice_id) == ('pi_nl', 'in_nl')


def test_invoice_payment_outage_fails_the_event_instead_of_guessing(env):
    app, db, User, payments = env
    make_user(db, User, stripe_customer_id='cus_down', stripe_subscription_id='sub_down',
              plan_status='active', plan_name='pro')

    class Down:
        @staticmethod
        def list(**_):
            raise stripe.error.APIConnectionError('down')

    with patch('stripe.InvoicePayment', Down, create=True):
        assert payments.webhook_manager.process_event(
            event('invoice.payment_succeeded', flexible_subscription_invoice('in_down', 'cus_down', 'sub_down'))) is False
    assert payments.payment_model.query.count() == 0


def test_invoice_payment_lookup_uses_a_version_that_has_the_api(env):
    app, db, User, payments = env
    seen = {}

    class Capture:
        @staticmethod
        def list(**kwargs):
            seen.update(kwargs)
            return {'data': []}

    with patch('stripe.InvoicePayment', Capture, create=True):
        payments.webhook_manager._lookup_invoice_payment_intent('in_v')
    assert seen['stripe_version'] == '2025-03-31.basil'  # configured 2023-10-16 is too old
    assert seen['api_key'] == 'sk_test_dummy'


# ---------------------------------------------------------------------------
# C8. Shared Stripe accounts (PAYMENTSVC_APP_ID)
# ---------------------------------------------------------------------------

@pytest.fixture
def app_id_env():
    app, db, User, payments = build_app(config={'PAYMENTSVC_APP_ID': 'app_a'})
    with app.app_context():
        yield app, db, User, payments


def test_foreign_app_objects_are_ignored(app_id_env):
    app, db, User, payments = app_id_env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_shared')
    seen = []
    wm.register_post_commit_callback('customer.subscription.created', lambda d, m, u: seen.append(1))
    foreign = classic_subscription('sub_b', 'cus_shared', metadata={'app': 'app_b'})
    e = event('customer.subscription.created', foreign)
    assert wm.process_event(e)
    assert _fresh(User, user).stripe_subscription_id is None
    assert seen == []
    assert payments.webhook_event_model.query.filter_by(stripe_event_id=e['id']).one().processed is True
    assert wm.process_event(event('customer.subscription.created',
                                  classic_subscription('sub_a', 'cus_shared', metadata={'app': 'app_a'})))
    assert _fresh(User, user).stripe_subscription_id == 'sub_a'


def test_metadata_linking_requires_matching_app_stamp(app_id_env):
    app, db, User, payments = app_id_env
    wm = payments.webhook_manager
    user = make_user(db, User)
    unstamped = classic_subscription('sub_u', 'cus_new1', metadata={'user_id': str(user.id)})
    assert wm.process_event(event('customer.subscription.created', unstamped))
    assert _fresh(User, user).stripe_customer_id is None
    stamped = classic_subscription('sub_s', 'cus_new2', metadata={'user_id': str(user.id), 'app': 'app_a'})
    assert wm.process_event(event('customer.subscription.created', stamped))
    assert _fresh(User, user).stripe_customer_id == 'cus_new2'

    other = make_user(db, User)
    wm.process_event(event('payment_intent.succeeded',
                           payment_intent('pi_unstamped', metadata={'user_id': str(other.id)})))
    assert payments.payment_model.query.filter_by(stripe_payment_intent_id='pi_unstamped').count() == 0


def test_without_app_id_pi_metadata_fallback_only_for_customerless():
    app, db, User, payments = build_app(config={'PAYMENTSVC_TRUST_METADATA_USER_ID': False})
    with app.app_context():
        _strict_metadata_fallback(db, User, payments)


def _strict_metadata_fallback(db, User, payments):
    wm = payments.webhook_manager
    user = make_user(db, User)
    assert wm.process_event(event('payment_intent.succeeded',
                                  payment_intent('pi_foreign_cus', customer='cus_not_ours',
                                                 metadata={'user_id': str(user.id)})))
    assert payments.payment_model.query.filter_by(stripe_payment_intent_id='pi_foreign_cus').count() == 0
    assert wm.process_event(event('payment_intent.succeeded',
                                  payment_intent('pi_guest', metadata={'user_id': str(user.id)})))
    assert payments.payment_model.query.filter_by(stripe_payment_intent_id='pi_guest').one().user_id == user.id


# ---------------------------------------------------------------------------
# 18. Non-integer user ids
# ---------------------------------------------------------------------------

def test_string_primary_key_users_link_from_metadata():
    from flask import Flask
    from flask_sqlalchemy import SQLAlchemy
    from flask_headless_payments import PaymentSvc, SubscriptionMixin
    from conftest import event as make_event

    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', STRIPE_API_KEY='sk_test_dummy',
                      STRIPE_WEBHOOK_SECRET='whsec_dummy', JWT_SECRET_KEY='x' * 40)
    db = SQLAlchemy(app)

    class Member(db.Model, SubscriptionMixin):
        __tablename__ = 'members'
        id = db.Column(db.String(36), primary_key=True)
        email = db.Column(db.String(255))

    with app.app_context():
        payments = PaymentSvc(app, user_model=Member, plans=PLANS)
        db.session.add(Member(id='u-7f3a', email='m@example.com', plan_name='free'))
        db.session.commit()
        sub = classic_subscription('sub_str', 'cus_str', metadata={'user_id': 'u-7f3a'})
        assert payments.webhook_manager.process_event(make_event('customer.subscription.created', sub))
        db.session.expire_all()
        member = Member.query.get('u-7f3a')
        assert (member.stripe_customer_id, member.stripe_subscription_id) == ('cus_str', 'sub_str')
