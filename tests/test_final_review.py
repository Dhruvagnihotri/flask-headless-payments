"""
Regression tests for defects found in the final 0.3.0 review pass.
"""

from conftest import event, flexible_subscription_invoice, make_user, payment_intent


def test_late_payment_events_do_not_erase_a_refund_or_dispute(env):
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_late')
    pm = payments.payment_model

    pi_ok = payment_intent('pi_late_ok', customer='cus_late', amount=1000)
    assert wm.process_event(event('payment_intent.succeeded', pi_ok))
    assert wm.process_event(event('charge.refunded', {
        'id': 'ch_late', 'object': 'charge', 'payment_intent': 'pi_late_ok',
        'amount': 1000, 'amount_refunded': 1000, 'refunded': True}))
    # A redelivered (new event id) or late success for the same PaymentIntent.
    assert wm.process_event(event('payment_intent.succeeded', pi_ok))
    assert pm.query.filter_by(stripe_payment_intent_id='pi_late_ok').one().status == 'refunded'

    pi_disp = payment_intent('pi_late_disp', customer='cus_late', amount=799)
    assert wm.process_event(event('payment_intent.succeeded', pi_disp))
    assert wm.process_event(event('charge.dispute.created', {
        'id': 'dp_late', 'object': 'dispute', 'charge': 'ch_x', 'payment_intent': 'pi_late_disp'}))
    invoice = flexible_subscription_invoice('in_late', 'cus_late', 'sub_late', amount=799)
    invoice['payment_intent'] = 'pi_late_disp'
    assert wm.process_event(event('invoice.payment_succeeded', invoice))
    assert wm.process_event(event('invoice.payment_failed', invoice))
    assert pm.query.filter_by(stripe_payment_intent_id='pi_late_disp').one().status == 'disputed'


def _portal_switch(sub_id, customer, price):
    """A subscription whose price has no plan_name metadata (Customer Portal switch)."""
    from conftest import classic_subscription
    sub = classic_subscription(sub_id, customer, price=price)
    sub['items']['data'][0]['price'] = {'id': price, 'metadata': {}}
    return sub


def _plan_change_seen(payments, db, User, customer):
    from conftest import BIZ_MONTHLY, PRO_MONTHLY
    wm = payments.webhook_manager
    user = make_user(db, User, stripe_customer_id=customer, plan_name='pro')
    seen = []
    # The PDFCourt pattern: compare the plan in the payload with user.plan_name
    # (and, since 0.3.0, the stashed _prev_plan_name).
    wm.register_post_commit_callback('customer.subscription.updated', lambda d, m, u: seen.append(
        (u.plan_name, getattr(u, '_prev_plan_name', 'missing'))))
    assert wm.process_event(event('customer.subscription.created', _portal_switch('sub_pc', customer, PRO_MONTHLY)))
    assert wm.process_event(event('customer.subscription.updated', _portal_switch('sub_pc', customer, BIZ_MONTHLY)))
    return seen


def test_callbacks_can_see_the_plan_before_a_portal_plan_change(env):
    app, db, User, payments = env
    assert _plan_change_seen(payments, db, User, 'cus_pc1') == [('business', 'pro')]


def test_plan_from_price_config_can_be_turned_off_for_callback_driven_apps():
    from conftest import build_app
    app, db, User, payments = build_app(config={'PAYMENTSVC_PLAN_FROM_PRICE_CONFIG': False})
    with app.app_context():
        # 0.2.x behavior: plan_name is left for the app's callback to change.
        assert _plan_change_seen(payments, db, User, 'cus_pc2') == [('pro', 'pro')]


def test_prev_plan_name_survives_a_callback_retry(env):
    from conftest import BIZ_MONTHLY, PRO_MONTHLY
    app, db, User, payments = env
    wm = payments.webhook_manager
    make_user(db, User, stripe_customer_id='cus_pc3', plan_name='pro')
    assert wm.process_event(event('customer.subscription.created', _portal_switch('sub_pc3', 'cus_pc3', PRO_MONTHLY)))
    seen = []

    def flaky(d, m, u):
        seen.append(getattr(u, '_prev_plan_name', 'missing'))
        if len(seen) == 1:
            raise RuntimeError('boom')

    wm.register_post_commit_callback('customer.subscription.updated', flaky)
    e = event('customer.subscription.updated', _portal_switch('sub_pc3', 'cus_pc3', BIZ_MONTHLY))
    assert wm.process_event(e) is False
    db.session.expunge_all()  # the redelivery loads a fresh user instance
    assert wm.process_event(e) is True
    assert seen == ['pro', 'pro']


def test_payment_with_a_customer_checkout_just_created_links_by_metadata(env):
    """PDFCourt's pass flow: a payment-mode session with invoice creation makes
    Stripe create a Customer the app has not stored yet. 0.2.x recorded the
    Payment for metadata.user_id; 0.3.0 must keep doing so by default."""
    app, db, User, payments = env
    wm = payments.webhook_manager
    user = make_user(db, User)
    assert wm.process_event(event('payment_intent.succeeded', payment_intent(
        'pi_new_cus', customer='cus_created_by_checkout', metadata={'user_id': str(user.id)})))
    assert payments.payment_model.query.filter_by(stripe_payment_intent_id='pi_new_cus').one().user_id == user.id
