"""
Unit tests for stripe_compat (classic vs flexible billing readers) and the
retry / circuit breaker utilities.
"""

from datetime import datetime
from unittest.mock import patch

import pytest
import stripe

from flask_headless_payments import stripe_compat as sc
from flask_headless_payments.utils.retry import (
    CircuitBreaker,
    CircuitOpenError,
    retry_with_backoff,
)

from conftest import flexible_subscription, flexible_subscription_invoice, manual_one_time_invoice


# ---------------------------------------------------------------------------
# stripe_compat
# ---------------------------------------------------------------------------

def test_subscription_period_classic_and_flexible_mixed_items():
    classic = {'current_period_start': 10, 'current_period_end': 20}
    assert sc.subscription_period(classic) == (10, 20)
    flex = {'items': {'data': [
        {'current_period_start': 100, 'current_period_end': 200},
        {'current_period_start': 90, 'current_period_end': 400},
    ]}}
    assert sc.subscription_period(flex) == (90, 400)


@pytest.mark.parametrize('payload,expected', [
    ({'status': 'active', 'cancel_at_period_end': True}, True),
    ({'status': 'active', 'cancel_at_period_end': False, 'cancel_at': 123}, True),
    ({'status': 'active', 'cancel_at_period_end': False, 'cancel_at': None}, False),
    ({'status': 'canceled', 'cancel_at_period_end': False, 'cancel_at': 123}, False),
])
def test_cancel_schedule(payload, expected):
    assert sc.subscription_cancel_schedule(payload)[0] is expected


def test_invoice_kind_classification():
    assert sc.invoice_kind(manual_one_time_invoice('in_1', 'cus')) == 'one_time'
    assert sc.invoice_kind(flexible_subscription_invoice('in_2', 'cus', 'sub_2')) == 'subscription'
    assert sc.invoice_kind({'id': 'in_3', 'subscription': 'sub_3'}) == 'subscription'
    assert sc.invoice_kind({'id': 'in_4', 'billing_reason': 'subscription_update'}) == 'subscription'
    line_only = {'id': 'in_5', 'lines': {'data': [
        {'parent': {'type': 'subscription_item_details',
                    'subscription_item_details': {'subscription': 'sub_5'}}}]}}
    assert sc.invoice_kind(line_only) == 'subscription'
    assert sc.invoice_subscription_id(line_only) == 'sub_5'
    # Too sparse to classify: callers keep historical behavior.
    assert sc.invoice_kind({'id': 'in_6'}) == 'unknown'
    assert sc.is_non_subscription_invoice({'id': 'in_6'}) is False


def test_invoice_payment_intent_from_payments_list_prefers_paid():
    inv = {'payments': {'data': [
        {'status': 'open', 'payment': {'payment_intent': 'pi_old'}},
        {'status': 'paid', 'payment': {'payment_intent': {'id': 'pi_paid'}}},
    ]}}
    assert sc.invoice_payment_intent_id(inv) == 'pi_paid'
    assert sc.invoice_payment_intent_id({'payment_intent': 'pi_direct'}) == 'pi_direct'


def test_payment_intent_invoice_only_accepts_invoice_order_reference():
    assert sc.payment_intent_invoice_id({'payment_details': {'order_reference': 'in_1'}}) == 'in_1'
    assert sc.payment_intent_invoice_id({'payment_details': {'order_reference': 'cs_1'}}) is None
    assert sc.payment_intent_invoice_id({'invoice': {'id': 'in_2'}}) == 'in_2'


def test_invoice_period_end_skips_one_time_and_proration_lines():
    assert sc.invoice_period_end(manual_one_time_invoice('in_p', 'cus')) is None
    inv = flexible_subscription_invoice('in_q', 'cus', 'sub_q', start=1_000, end=2_000, proration_credit=True)
    assert sc.invoice_period_end(inv) == datetime.utcfromtimestamp(2_000)


def test_normalize_event_object_backfills_classic_keys_without_mutating_input():
    sub = flexible_subscription('sub_n', 'cus', start=10, end=20, cancel_at=20)
    normalized = sc.normalize_event_object('customer.subscription.updated', sub)
    assert (normalized['current_period_start'], normalized['current_period_end']) == (10, 20)
    assert normalized['cancel_at_period_end'] is True
    assert 'current_period_start' not in sub

    inv = flexible_subscription_invoice('in_n', 'cus', 'sub_n')
    assert sc.normalize_event_object('invoice.paid', inv)['subscription'] == 'sub_n'
    pi = {'id': 'pi', 'object': 'payment_intent', 'payment_details': {'order_reference': 'in_n'}}
    assert sc.normalize_event_object('payment_intent.succeeded', pi)['invoice'] == 'in_n'


def test_as_plain_handles_stripe_objects_and_decimals():
    from decimal import Decimal

    class Obj:
        def to_dict(self):
            return {'q': Decimal('1.5'), 'nested': [{'x': Decimal('2')}]}

    assert sc.as_plain(Obj()) == {'q': '1.5', 'nested': [{'x': '2'}]}


def test_metadata_user_id_sources():
    assert sc.metadata_user_id({'metadata': {'user_id': 5}}) == '5'
    assert sc.metadata_user_id({'subscription_details': {'metadata': {'user_id': '6'}}}) == '6'
    assert sc.metadata_user_id({'parent': {'subscription_details': {'metadata': {'user_id': '7'}}}}) == '7'
    assert sc.metadata_user_id({'client_reference_id': '8'}) == '8'
    assert sc.metadata_user_id({}) is None


# ---------------------------------------------------------------------------
# retry / circuit breaker
# ---------------------------------------------------------------------------

def test_user_caused_stripe_errors_never_open_the_circuit():
    breaker = CircuitBreaker(failure_threshold=2)

    def declined():
        raise stripe.error.CardError('declined', param=None, code='card_declined')

    def stale_customer():
        raise stripe.error.InvalidRequestError('No such customer', param='customer')

    for fn in [declined, stale_customer] * 5:
        with pytest.raises(stripe.error.StripeError):
            breaker.call(fn)
    assert breaker.state == 'CLOSED'
    assert breaker.call(lambda: 'ok') == 'ok'


def test_transient_errors_open_circuit_and_fail_fast():
    breaker = CircuitBreaker(failure_threshold=2, timeout=60)

    def down():
        raise stripe.error.APIConnectionError('down')

    for _ in range(2):
        with pytest.raises(stripe.error.APIConnectionError):
            breaker.call(down)
    assert breaker.state == 'OPEN'
    with pytest.raises(CircuitOpenError):
        breaker.call(lambda: 'never called')


def test_retry_reuses_one_generated_idempotency_key():
    keys = []

    @retry_with_backoff(max_retries=2)
    def create(customer, idempotency_key=None):
        keys.append(idempotency_key)
        if len(keys) < 3:
            raise stripe.error.APIConnectionError('timeout')
        return 'created'

    with patch('time.sleep'):
        assert create('cus') == 'created'
    assert len(keys) == 3
    assert keys[0] and keys[0].startswith('paymentsvc_retry_')
    assert len(set(keys)) == 1


def test_retry_keeps_caller_idempotency_key_and_skips_non_transient():
    calls = []

    @retry_with_backoff(max_retries=3)
    def create(idempotency_key=None):
        calls.append(idempotency_key)
        raise stripe.error.InvalidRequestError('bad', param='x')

    with pytest.raises(stripe.error.InvalidRequestError):
        create(idempotency_key='caller-key')
    assert calls == ['caller-key']


def test_retry_does_not_sleep_on_open_circuit():
    @retry_with_backoff(max_retries=3)
    def call():
        raise CircuitOpenError()

    with patch('time.sleep') as sleep, pytest.raises(CircuitOpenError):
        call()
    sleep.assert_not_called()


def test_plan_manager_interval_prices_and_trial_days():
    from flask_headless_payments.managers.plan_manager import PlanManager
    from conftest import PLANS, PRO_MONTHLY, PRO_YEARLY, BIZ_MONTHLY

    pm = PlanManager(PLANS)
    assert pm.get_price_id('pro') == PRO_MONTHLY
    assert pm.get_price_id('pro', 'year') == PRO_YEARLY
    assert pm.get_price_id('business', 'year') is None
    assert pm.get_trial_days('pro') == 7
    assert pm.get_trial_days('business') == 0
    assert pm.get_trial_days('free') is None
    assert pm.all_price_ids() == {PRO_MONTHLY, PRO_YEARLY, BIZ_MONTHLY}
    assert pm.plan_for_price_id(PRO_YEARLY) == 'pro'
    assert pm.plan_exists(['pro']) is False
