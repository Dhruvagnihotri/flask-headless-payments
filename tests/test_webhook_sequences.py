"""
Multi-event Stripe webhook sequences, run through WebhookManager.process_event
exactly as the /webhook route does (after signature verification).

Covers the 0.3.0 fixes:
* one-time (manual) invoices are no longer treated as subscription renewals
  (the PDFCourt Sev-1: a 24h pass buyer was downgraded by
  invoice.payment_succeeded for their own one-time invoice);
* flexible billing payloads (periods on items, cancel_at, invoice.parent,
  payment_details.order_reference) are applied correctly;
* Payment rows dedupe across PaymentIntent/invoice events in either order,
  and a failed attempt retried with a new PaymentIntent is updated in place;
* out-of-order and foreign subscription events cannot clobber current state;
* idempotency, transient DB retry and session hygiene.
"""

import time
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError

from conftest import (
    BIZ_MONTHLY,
    PRO_MONTHLY,
    build_app,
    classic_subscription,
    event,
    flexible_subscription,
    flexible_subscription_invoice,
    make_user,
    manual_one_time_invoice,
    payment_intent,
    uid,
)


def _payments(app, payments):
    return payments.payment_model.query.order_by(payments.payment_model.id).all()


# ---------------------------------------------------------------------------
# Sev-1: one-time invoices
# ---------------------------------------------------------------------------

def test_one_time_pass_invoice_is_not_a_subscription_renewal(env):
    """PI succeeded, then the manual invoice for the same one-time purchase.

    Expect exactly one Payment row (enriched with the invoice), no
    'Subscription invoice payment' row, untouched user access, and
    subscription-only callbacks skipped while ordinary callbacks still fire.
    """
    app, db, User, payments = env
    wm = payments.webhook_manager
    expires = datetime.utcnow() + timedelta(hours=24)
    user = make_user(db, User, plan_name='pro', plan_status='active', stripe_customer_id='cus_pass')
    user.current_period_end = expires
    db.session.commit()

    renewal_calls, all_calls = [], []
    wm.register_post_commit_callback('invoice.payment_succeeded',
                                     lambda d, m, u: renewal_calls.append(d['id']),
                                     subscription_invoices_only=True)
    wm.register_post_commit_callback('invoice.payment_succeeded',
                                     lambda d, m, u: all_calls.append(d['id']))

    pi = payment_intent('pi_pass', customer='cus_pass', amount=299,
                        order_reference='cs_pass', metadata={'user_id': str(user.id)},
                        description='Pro Pass (24h)')
    inv = manual_one_time_invoice('in_pass', 'cus_pass', amount=299)

    assert wm.process_event(event('payment_intent.succeeded', pi))
    assert wm.process_event(event('invoice.payment_succeeded', inv))

    rows = _payments(app, payments)
    assert len(rows) == 1
    row = rows[0]
    assert row.stripe_payment_intent_id == 'pi_pass'
    assert row.stripe_invoice_id == 'in_pass'
    assert row.receipt_url == 'https://invoice.stripe.com/in_pass'
    assert row.description == 'Pro Pass (24h)'
    assert row.status == 'succeeded'

    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert fresh.plan_status == 'active'
    assert fresh.stripe_subscription_id is None
    assert fresh.current_period_end == expires

    assert renewal_calls == []
    assert all_calls == ['in_pass']

    # And the access model no longer calls this a subscription.
    assert fresh.is_subscribed() is False
    assert fresh.has_active_access() is True
    assert fresh.access_type() == 'non_recurring'


def test_one_time_invoice_first_does_not_create_subscription_row_then_pi_records_once(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_inv_first')

    inv = manual_one_time_invoice('in_first', 'cus_inv_first')
    assert wm.process_event(event('invoice.payment_succeeded', inv))
    assert _payments(app, payments) == []

    pi = payment_intent('pi_first', customer='cus_inv_first', order_reference='cs_first')
    assert wm.process_event(event('payment_intent.succeeded', pi))

    rows = _payments(app, payments)
    assert len(rows) == 1
    assert rows[0].stripe_payment_intent_id == 'pi_first'
    assert rows[0].user_id == user.id


def test_one_time_invoice_resolves_payment_intent_via_invoice_payments_api(env):
    """Flexible billing: the webhook invoice has no payment_intent, so the
    package asks Stripe's InvoicePayment API and keys the row on the real PI."""
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_ip')

    class FakeInvoicePayment:
        @staticmethod
        def list(invoice, limit, **_opts):
            assert invoice == 'in_ip'
            return {'data': [{'status': 'paid', 'payment': {'type': 'payment_intent', 'payment_intent': 'pi_ip'}}]}

    inv = manual_one_time_invoice('in_ip', 'cus_ip')
    with patch('stripe.InvoicePayment', FakeInvoicePayment, create=True):
        assert wm.process_event(event('invoice.payment_succeeded', inv))
    assert wm.process_event(event('payment_intent.succeeded',
                                  payment_intent('pi_ip', customer='cus_ip', order_reference='cs_ip')))

    rows = _payments(app, payments)
    assert len(rows) == 1
    assert (rows[0].stripe_payment_intent_id, rows[0].stripe_invoice_id) == ('pi_ip', 'in_ip')
    assert rows[0].description == 'Invoice payment'


def test_one_time_invoice_failed_does_not_record_subscription_failure(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_fail_once')
    inv = manual_one_time_invoice('in_fail_once', 'cus_fail_once')

    dunning = []
    wm.register_post_commit_callback('invoice.payment_failed', lambda d, m, u: dunning.append(d['id']),
                                     subscription_invoices_only=True)
    assert wm.process_event(event('invoice.payment_failed', inv))
    assert all('Subscription' not in (r.description or '') for r in _payments(app, payments))
    assert dunning == []


# ---------------------------------------------------------------------------
# Flexible billing subscriptions and invoices
# ---------------------------------------------------------------------------

def test_flexible_subscription_periods_and_portal_cancel_at(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_flex')
    start = int(time.time())
    end = start + 30 * 86400

    assert wm.process_event(event('customer.subscription.created',
                                  flexible_subscription('sub_flex', 'cus_flex', start=start, end=end)))
    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert fresh.stripe_subscription_id == 'sub_flex'
    assert fresh.current_period_start == datetime.utcfromtimestamp(start)
    assert fresh.current_period_end == datetime.utcfromtimestamp(end)
    assert fresh.cancel_at_period_end is False
    assert fresh.is_subscribed() is True
    assert fresh.access_type() == 'subscription'

    # Customer Portal "cancel at period end" under flexible billing.
    assert wm.process_event(event('customer.subscription.updated',
                                  flexible_subscription('sub_flex', 'cus_flex', start=start, end=end, cancel_at=end)))
    db.session.expire_all()
    assert User.query.get(user.id).cancel_at_period_end is True


@pytest.mark.parametrize('order', ['pi_first', 'invoice_first'])
def test_flexible_subscription_invoice_and_pi_dedupe_in_either_order(env, order):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_dedupe', stripe_subscription_id='sub_dedupe',
              plan_status='active', plan_name='pro')

    inv = flexible_subscription_invoice('in_dedupe', 'cus_dedupe', 'sub_dedupe')
    pi = payment_intent('pi_dedupe', customer='cus_dedupe', amount=799, order_reference='in_dedupe')
    events = [event('payment_intent.succeeded', pi), event('invoice.payment_succeeded', inv)]
    if order == 'invoice_first':
        events.reverse()
    for e in events:
        assert wm.process_event(e)

    rows = _payments(app, payments)
    assert len(rows) == 1
    assert (rows[0].stripe_payment_intent_id, rows[0].stripe_invoice_id) == ('pi_dedupe', 'in_dedupe')
    assert rows[0].status == 'succeeded'


@pytest.mark.parametrize('order', ['pi_first', 'invoice_first'])
def test_flexible_renewal_without_order_reference_dedupes_via_invoice_payments(env, order):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_noref', stripe_subscription_id='sub_noref',
              plan_status='active', plan_name='pro')

    class FakeInvoicePayment:
        @staticmethod
        def list(invoice, limit, **_opts):
            return {'data': [{'status': 'paid', 'payment': {'payment_intent': 'pi_noref'}}]}

    inv = flexible_subscription_invoice('in_noref', 'cus_noref', 'sub_noref')
    pi = payment_intent('pi_noref', customer='cus_noref', amount=799)  # no order_reference
    events = [event('payment_intent.succeeded', pi), event('invoice.payment_succeeded', inv)]
    if order == 'invoice_first':
        events.reverse()
    with patch('stripe.InvoicePayment', FakeInvoicePayment, create=True):
        for e in events:
            assert wm.process_event(e)
    rows = _payments(app, payments)
    assert len(rows) == 1
    assert (rows[0].stripe_payment_intent_id, rows[0].stripe_invoice_id) == ('pi_noref', 'in_noref')


def test_ignored_subscription_events_do_not_reach_callbacks(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_ign')
    seen = []
    for t in ('customer.subscription.updated', 'customer.subscription.deleted'):
        wm.register_post_commit_callback(t, lambda d, m, u, t=t: seen.append((t, d['id'], u)))
    assert wm.process_event(event('customer.subscription.created', classic_subscription('sub_cur', 'cus_ign')))
    assert wm.process_event(event('customer.subscription.updated',
                                  classic_subscription('sub_x', 'cus_ign', status='incomplete_expired')))
    assert wm.process_event(event('customer.subscription.deleted',
                                  classic_subscription('sub_old2', 'cus_ign', status='canceled')))
    assert seen == [('customer.subscription.updated', 'sub_x', None),
                    ('customer.subscription.deleted', 'sub_old2', None)]


def test_late_delete_after_immediate_cancel_keeps_one_time_pass(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    # /cancel already cleared the subscription; the user then bought a pass.
    user = make_user(db, User, stripe_customer_id='cus_pass2', plan_name='pro', plan_status='active')
    assert wm.process_event(event('customer.subscription.deleted',
                                  classic_subscription('sub_gone', 'cus_pass2', status='canceled')))
    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert (fresh.plan_status, fresh.has_active_access()) == ('active', True)


def test_failed_invoice_retried_with_new_payment_intent_updates_same_row(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_retry', stripe_subscription_id='sub_retry',
              plan_status='past_due', plan_name='pro')

    failed = flexible_subscription_invoice('in_retry', 'cus_retry', 'sub_retry')
    failed['payment_intent'] = 'pi_attempt_1'
    failed['description'] = 'Pro monthly'
    assert wm.process_event(event('invoice.payment_failed', failed))

    paid = flexible_subscription_invoice('in_retry', 'cus_retry', 'sub_retry')
    paid['payment_intent'] = 'pi_attempt_2'
    assert wm.process_event(event('invoice.payment_succeeded', paid))

    rows = _payments(app, payments)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == 'succeeded'
    assert row.stripe_payment_intent_id == 'pi_attempt_2'
    assert row.description == 'Pro monthly'  # not clobbered by the generic default

    # A late duplicate failure for the first attempt never downgrades success.
    assert wm.process_event(event('invoice.payment_failed', failed))
    db.session.expire_all()
    assert payments.payment_model.query.get(row.id).status == 'succeeded'


def test_renewal_invoice_before_subscription_updated_extends_period(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    old_end = datetime.utcnow() + timedelta(days=1)
    user = make_user(db, User, stripe_customer_id='cus_renew', stripe_subscription_id='sub_renew',
                     plan_status='active', plan_name='pro')
    user.current_period_end = old_end
    db.session.commit()

    start = int(time.time())
    new_end = start + 31 * 86400
    inv = flexible_subscription_invoice('in_renew', 'cus_renew', 'sub_renew', start=start, end=new_end,
                                        proration_credit=True)
    assert wm.process_event(event('invoice.payment_succeeded', inv))
    db.session.expire_all()
    # Uses the regular line, not the far-future proration credit line.
    assert User.query.get(user.id).current_period_end == datetime.utcfromtimestamp(new_end)


def test_zero_amount_trial_invoice_does_not_move_period(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    end = datetime.utcnow() + timedelta(days=7)
    user = make_user(db, User, stripe_customer_id='cus_trial0', stripe_subscription_id='sub_trial0',
                     plan_status='trialing', plan_name='pro')
    user.current_period_end = end
    db.session.commit()

    inv = flexible_subscription_invoice('in_trial0', 'cus_trial0', 'sub_trial0', amount=0,
                                        billing_reason='subscription_create',
                                        end=int(time.time()) + 90 * 86400)
    assert wm.process_event(event('invoice.payment_succeeded', inv))
    db.session.expire_all()
    assert User.query.get(user.id).current_period_end == end


# ---------------------------------------------------------------------------
# Out-of-order and foreign subscription events
# ---------------------------------------------------------------------------

def test_old_subscription_deleted_after_resubscribe_keeps_new_subscription(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_resub')

    assert wm.process_event(event('customer.subscription.created', classic_subscription('sub_new', 'cus_resub')))
    assert wm.process_event(event('customer.subscription.deleted',
                                  classic_subscription('sub_old', 'cus_resub', status='canceled')))

    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert fresh.stripe_subscription_id == 'sub_new'
    assert fresh.plan_status == 'active'
    ledger = payments.subscription_event_model.query.filter_by(stripe_subscription_id='sub_old').all()
    assert [e.event_type for e in ledger] == ['canceled']


def test_stale_non_live_update_for_other_subscription_is_ignored(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_abandon')
    assert wm.process_event(event('customer.subscription.created', classic_subscription('sub_live', 'cus_abandon')))
    assert wm.process_event(event('customer.subscription.updated',
                                  classic_subscription('sub_abandoned', 'cus_abandon', status='incomplete_expired')))
    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert (fresh.stripe_subscription_id, fresh.plan_status) == ('sub_live', 'active')


def test_late_active_update_after_delete_does_not_resurrect(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_late')
    sub = classic_subscription('sub_late', 'cus_late')
    assert wm.process_event(event('customer.subscription.created', sub))
    assert wm.process_event(event('customer.subscription.deleted', dict(sub, status='canceled')))
    # Stripe delivers an older "updated: active" event last.
    assert wm.process_event(event('customer.subscription.updated', sub))

    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert fresh.plan_status == 'canceled'
    assert fresh.stripe_subscription_id is None


def test_subscription_before_customer_is_bound_links_by_metadata_for_own_price(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User)  # no stripe_customer_id yet

    sub = flexible_subscription('sub_meta', 'cus_meta', metadata={'user_id': str(user.id)})
    assert wm.process_event(event('customer.subscription.created', sub))
    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert fresh.stripe_customer_id == 'cus_meta'
    assert fresh.stripe_subscription_id == 'sub_meta'


def test_foreign_price_subscription_is_never_linked_by_metadata(env):
    """Shared Stripe account: another app's subscription carries its own user_id."""
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User)

    sub = flexible_subscription('sub_foreign', 'cus_foreign', price='price_other_app',
                                metadata={'user_id': str(user.id)})
    assert wm.process_event(event('customer.subscription.created', sub))
    db.session.expire_all()
    fresh = User.query.get(user.id)
    assert fresh.stripe_customer_id is None
    assert fresh.stripe_subscription_id is None


def test_refetch_option_applies_live_subscription_state():
    app, db, User, payments = build_app(config={'PAYMENTSVC_WEBHOOK_REFETCH_SUBSCRIPTIONS': True})
    with app.app_context():
        wm = payments.webhook_manager
        user = make_user(db, User, stripe_customer_id='cus_refetch')
        stale = classic_subscription('sub_refetch', 'cus_refetch', status='trialing')
        live = classic_subscription('sub_refetch', 'cus_refetch', status='active', price=BIZ_MONTHLY)
        with patch('stripe.Subscription.retrieve', return_value=live) as retrieve:
            assert wm.process_event(event('customer.subscription.updated', stale))
        assert retrieve.call_count == 1
        assert retrieve.call_args.args == ('sub_refetch',)
        # The package sends its own key and API version per request.
        assert retrieve.call_args.kwargs == {'api_key': 'sk_test_dummy', 'stripe_version': '2023-10-16'}
        db.session.expire_all()
        assert User.query.get(user.id).plan_status == 'active'


def test_checkout_completed_retrieves_and_applies_subscription(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_cs')
    session = {'id': 'cs_1', 'object': 'checkout.session', 'mode': 'subscription',
               'customer': 'cus_cs', 'subscription': 'sub_cs', 'metadata': {'user_id': str(user.id)}}
    with patch('stripe.Subscription.retrieve', return_value=flexible_subscription('sub_cs', 'cus_cs')):
        assert wm.process_event(event('checkout.session.completed', session))
    db.session.expire_all()
    assert User.query.get(user.id).stripe_subscription_id == 'sub_cs'


# ---------------------------------------------------------------------------
# Idempotency, retries, session hygiene
# ---------------------------------------------------------------------------

def test_duplicate_delivery_runs_handlers_and_callbacks_once(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_dup')
    calls = []
    wm.register_post_commit_callback('customer.subscription.created', lambda d, m, u: calls.append(1))
    e = event('customer.subscription.created', classic_subscription('sub_dup', 'cus_dup'))
    assert wm.process_event(e)
    assert wm.process_event(e)
    assert calls == [1]
    assert payments.subscription_event_model.query.filter_by(stripe_subscription_id='sub_dup').count() == 1


def test_deadlock_is_retried_then_succeeds(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_dl')
    original = wm._handle_default_event
    attempts = {'n': 0}

    def flaky(event_type, data, commit=False):
        attempts['n'] += 1
        if attempts['n'] == 1:
            raise OperationalError('UPDATE ...', {}, Exception(1213, 'Deadlock found when trying to get lock'))
        return original(event_type, data, commit=commit)

    wm._handle_default_event = flaky
    with patch('time.sleep'):
        assert wm.process_event(event('customer.subscription.created', classic_subscription('sub_dl', 'cus_dl')))
    assert attempts['n'] == 2


def test_non_retryable_operational_error_is_recorded(env):
    app, db, User, payments = env
    wm = payments.webhook_manager

    def broken(event_type, data, commit=False):
        raise OperationalError('SELECT', {}, Exception(1054, "Unknown column 'x'"))

    wm._handle_default_event = broken
    e = event('customer.subscription.created', classic_subscription('sub_err', 'cus_err'))
    assert wm.process_event(e) is False
    row = payments.webhook_event_model.query.filter_by(stripe_event_id=e['id']).one()
    assert row.processed is False
    assert 'Unknown column' in row.error


def test_handler_exception_rolls_back_and_session_stays_usable(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_boom')

    def boom(event_type, data, commit=False):
        u = User.query.get(user.id)
        u.plan_name = 'should-not-persist'
        raise RuntimeError('handler bug')

    wm._handle_default_event = boom
    e = event('customer.subscription.created', classic_subscription('sub_boom', 'cus_boom'))
    assert wm.process_event(e) is False
    db.session.expire_all()
    assert User.query.get(user.id).plan_name == 'free'
    assert payments.webhook_event_model.query.filter_by(stripe_event_id=e['id']).one().error == 'handler bug'


def test_failing_callback_is_isolated_and_session_is_rolled_back(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_cb')
    seen = []

    def bad_callback(data, model, u):
        u.plan_name = 'half-written'
        db.session.flush()
        raise RuntimeError('callback bug')

    wm.register_post_commit_callback('customer.subscription.created', bad_callback)
    wm.register_post_commit_callback('customer.subscription.created', lambda d, m, u: seen.append(u.id))
    # 0.3.0: a failed callback fails the event (500, Stripe redelivers), but
    # the other callbacks still ran and the handler's changes are committed.
    assert wm.process_event(event('customer.subscription.created', classic_subscription('sub_cb', 'cus_cb'))) is False
    assert seen == [user.id]
    db.session.expire_all()
    assert User.query.get(user.id).plan_name == 'pro'


def test_callbacks_see_previous_status_and_cancel_flag(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_prev')
    seen = []
    wm.register_post_commit_callback(
        'customer.subscription.updated',
        lambda d, m, u: seen.append((u._prev_plan_status, u._prev_cancel_at_period_end, u.cancel_at_period_end)))
    start = int(time.time())
    assert wm.process_event(event('customer.subscription.created',
                                  flexible_subscription('sub_prev', 'cus_prev', status='trialing', start=start)))
    assert wm.process_event(event('customer.subscription.updated',
                                  flexible_subscription('sub_prev', 'cus_prev', start=start, cancel_at=start + 99)))
    assert seen == [('trialing', False, True)]


def test_stripe_object_like_events_are_normalized(env):
    """stripe-python 12+ Event/StripeObject are not dicts; only to_dict() is reliable."""
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id='cus_obj')

    class StripeLike:
        def __init__(self, payload):
            self._payload = payload

        def to_dict(self):
            return self._payload

        def get(self, *_):
            raise AttributeError("'get' is a dict method, but a Event is not a dict")

    e = StripeLike(event('customer.subscription.created', flexible_subscription('sub_obj', 'cus_obj')))
    assert wm.process_event(e)
    db.session.expire_all()
    assert User.query.get(user.id).stripe_subscription_id == 'sub_obj'


def test_callbacks_receive_normalized_classic_keys(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_norm', stripe_subscription_id='sub_norm',
              plan_status='active', plan_name='pro')
    seen = {}
    wm.register_post_commit_callback('invoice.payment_succeeded', lambda d, m, u: seen.update(d))
    inv = flexible_subscription_invoice('in_norm', 'cus_norm', 'sub_norm')
    inv['payments'] = {'data': [{'status': 'paid', 'payment': {'payment_intent': 'pi_norm'}}]}
    assert wm.process_event(event('invoice.payment_succeeded', inv))
    assert seen['subscription'] == 'sub_norm'
    assert seen['payment_intent'] == 'pi_norm'


def test_callbacks_receive_refetched_subscription_data(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_refetch', stripe_subscription_id='sub_refetch',
              plan_status='trialing', plan_name='pro')
    seen = []
    wm.register_post_commit_callback('customer.subscription.updated', lambda d, m, u: seen.append(dict(d)))

    stale = flexible_subscription('sub_refetch', 'cus_refetch', status='trialing', start=1000, end=2000)
    live = flexible_subscription('sub_refetch', 'cus_refetch', status='active', start=3000, end=9000)
    with patch('stripe.Subscription.retrieve', return_value=live):
        assert wm.process_event(event('customer.subscription.updated', stale)) is True
    assert len(seen) == 1
    assert seen[0]['status'] == 'active'
    assert seen[0]['current_period_end'] == 9000
