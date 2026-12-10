"""
flask_headless_payments.stripe_compat
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

One place that knows how to read Stripe objects across API versions.

Stripe's flexible billing release (API ``2025-03-31.basil`` and later)
moved several fields this package depends on:

* ``subscription.current_period_start`` / ``current_period_end`` now live
  on each item in ``subscription.items.data[]``.
* The Customer Portal schedules cancellation with ``cancel_at`` and leaves
  ``cancel_at_period_end`` false.
* ``invoice.payment_intent`` is gone; the PaymentIntent is reachable via
  ``invoice.payments.data[].payment.payment_intent`` (only when expanded).
* ``invoice.subscription`` is gone; it moved to
  ``invoice.parent.subscription_details.subscription`` and to each line's
  ``parent.subscription_item_details.subscription``.
* ``payment_intent.invoice`` is gone; Stripe sets
  ``payment_intent.payment_details.order_reference`` to the invoice id.

The webhook payload shape is decided by the API version pinned on the
webhook endpoint in the Stripe dashboard, not by ``stripe.api_version``,
so a single deployment routinely sees both shapes. Every reader in this
package goes through the helpers below, and ``normalize_event_object``
backfills the classic top-level keys so code written against the classic
shape (including consumers' post-commit callbacks) keeps working.

All helpers accept a StripeObject or a plain dict and never raise on
missing or oddly shaped fields.
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, Optional, Tuple

#: Subscription statuses that still represent a live recurring relationship.
LIVE_SUBSCRIPTION_STATUSES = ('active', 'trialing', 'past_due')

#: Statuses that grant access (the historical meaning of ``is_subscribed``).
ACCESS_GRANTING_STATUSES = ('active', 'trialing')

#: Statuses after which a subscription can never become active again.
TERMINAL_SUBSCRIPTION_STATUSES = ('canceled', 'incomplete_expired')


def json_safe(obj):
    """Recursively replace Decimal values with str so the payload can be
    stored in a JSON column. Newer stripe-python parses ``*_decimal`` fields
    as Decimal, which json.dumps rejects."""
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [json_safe(v) for v in obj]
    return obj


def as_plain(obj):
    """Convert a StripeObject (recursively) into plain dicts and lists.

    stripe-python 12+ StripeObjects are no longer dict subclasses, so
    ``.get()`` raises on them. Convert once at the boundary.
    """
    if obj is None or isinstance(obj, (str, bytes, int, float, bool)):
        return obj
    to_dict = getattr(obj, 'to_dict', None)
    if callable(to_dict):
        obj = to_dict()
    if isinstance(obj, dict):
        return json_safe({k: as_plain(v) for k, v in obj.items()})
    if isinstance(obj, (list, tuple)):
        return [as_plain(v) for v in obj]
    return json_safe(obj)


def _dict(value) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list_data(value) -> list:
    """Return ``value['data']`` for a Stripe list object, else []."""
    data = _dict(value).get('data')
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def object_id(value) -> Optional[str]:
    """Return the id of an expandable field (string id or expanded object)."""
    if isinstance(value, str) and value:
        return value
    if isinstance(value, dict):
        inner = value.get('id')
        if isinstance(inner, str) and inner:
            return inner
    return None


def _is_ts(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def from_stripe_ts(ts) -> Optional[datetime]:
    """Convert a Stripe Unix timestamp to a naive UTC datetime (or None)."""
    if not _is_ts(ts):
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------

def subscription_period(sub) -> Tuple[Optional[int], Optional[int]]:
    """Return ``(current_period_start, current_period_end)`` as Unix seconds.

    Classic payloads carry them at the top level. Flexible billing carries
    them per item; items can have different periods (mixed intervals), so
    use the earliest start and the latest end.
    """
    plain = _dict(as_plain(sub))
    start = plain.get('current_period_start')
    end = plain.get('current_period_end')
    if _is_ts(start) and _is_ts(end):
        return start, end

    item_starts = []
    item_ends = []
    for item in _list_data(plain.get('items')):
        if _is_ts(item.get('current_period_start')):
            item_starts.append(item['current_period_start'])
        if _is_ts(item.get('current_period_end')):
            item_ends.append(item['current_period_end'])

    if not _is_ts(start):
        start = min(item_starts) if item_starts else None
    if not _is_ts(end):
        end = max(item_ends) if item_ends else None
    return start, end


def subscription_cancel_schedule(sub) -> Tuple[bool, Optional[int]]:
    """Return ``(cancel_at_period_end, cancel_at)``.

    Under flexible billing the portal sets ``cancel_at`` with
    ``cancel_at_period_end=false``. For a subscription that is still live,
    either signal means "this subscription will end on its own".
    """
    plain = _dict(as_plain(sub))
    cancel_at = plain.get('cancel_at') if _is_ts(plain.get('cancel_at')) else None
    flag = bool(plain.get('cancel_at_period_end'))
    status = plain.get('status')
    if status in LIVE_SUBSCRIPTION_STATUSES or status is None:
        return (flag or cancel_at is not None), cancel_at
    return flag, cancel_at


def subscription_price_ids(sub) -> set:
    """All price ids on a subscription's items."""
    ids = set()
    for item in _list_data(_dict(as_plain(sub)).get('items')):
        price_id = object_id(item.get('price')) or object_id(item.get('plan'))
        if price_id:
            ids.add(price_id)
    return ids


def normalize_subscription(sub) -> Dict[str, Any]:
    """Plain subscription dict with classic top-level fields backfilled."""
    plain = as_plain(sub)
    if not isinstance(plain, dict):
        return plain
    normalized = dict(plain)
    start, end = subscription_period(normalized)
    if not _is_ts(normalized.get('current_period_start')) and start is not None:
        normalized['current_period_start'] = start
    if not _is_ts(normalized.get('current_period_end')) and end is not None:
        normalized['current_period_end'] = end
    cancel_flag, _ = subscription_cancel_schedule(normalized)
    normalized['cancel_at_period_end'] = cancel_flag
    return normalized


# ---------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------

def invoice_subscription_id(invoice) -> Optional[str]:
    """Subscription id linked to an invoice on classic or flexible payloads."""
    plain = _dict(as_plain(invoice))
    direct = object_id(plain.get('subscription'))
    if direct:
        return direct
    parent = _dict(plain.get('parent'))
    from_parent = object_id(_dict(parent.get('subscription_details')).get('subscription'))
    if from_parent:
        return from_parent
    for line in _list_data(plain.get('lines')):
        line_parent = _dict(line.get('parent'))
        for candidate in (
            line.get('subscription'),
            _dict(line_parent.get('subscription_item_details')).get('subscription'),
            _dict(line_parent.get('invoice_item_details')).get('subscription'),
        ):
            sub_id = object_id(candidate)
            if sub_id:
                return sub_id
    return None


def invoice_kind(invoice) -> str:
    """Classify an invoice as ``'subscription'``, ``'one_time'`` or ``'unknown'``.

    ``'one_time'`` covers manual invoices, invoices Stripe creates for a
    ``mode='payment'`` Checkout Session with ``invoice_creation`` enabled,
    and anything else positively identified as not belonging to a
    subscription. ``'unknown'`` means the payload is too sparse to say
    (for example a hand-built test payload with only an id); callers
    should treat it with the package's historical behavior.
    """
    plain = _dict(as_plain(invoice))
    if not plain:
        return 'unknown'
    if invoice_subscription_id(plain):
        return 'subscription'

    reason = plain.get('billing_reason')
    if isinstance(reason, str) and reason.startswith('subscription'):
        return 'subscription'

    parent = plain.get('parent')
    if isinstance(parent, dict) and parent.get('type') == 'subscription_details':
        return 'subscription'

    lines = _list_data(plain.get('lines'))
    for line in lines:
        if line.get('type') == 'subscription':
            return 'subscription'
        if _dict(line.get('parent')).get('type') == 'subscription_item_details':
            return 'subscription'

    # Positive evidence of a non-subscription invoice.
    if isinstance(reason, str) and reason:
        # 'manual', 'upcoming', 'quote_accept', 'automatic_pending_invoice_item_invoice', ...
        return 'one_time'
    if lines and all(
        _dict(line.get('parent')).get('type') == 'invoice_item_details'
        or line.get('type') == 'invoiceitem'
        for line in lines
    ):
        return 'one_time'
    if 'parent' in plain and plain.get('parent') is None and 'subscription' in plain:
        return 'one_time'
    return 'unknown'


def is_subscription_invoice(invoice) -> bool:
    """True only when the invoice is positively linked to a subscription."""
    return invoice_kind(invoice) == 'subscription'


def is_non_subscription_invoice(invoice) -> bool:
    """True only when the invoice is positively identified as one-time.

    Use this in ``invoice.payment_succeeded`` / ``invoice.payment_failed``
    callbacks before touching subscription state, quotas or expiry, so a
    one-time purchase that happens to generate an invoice never looks like
    a renewal or a failed renewal.
    """
    return invoice_kind(invoice) == 'one_time'


def invoice_payment_intent_id(invoice) -> Optional[str]:
    """PaymentIntent id for an invoice on classic or flexible payloads.

    Flexible payloads only carry it in ``payments`` when that list was
    expanded, so this can legitimately return None.
    """
    plain = _dict(as_plain(invoice))
    direct = object_id(plain.get('payment_intent'))
    if direct:
        return direct
    fallback = None
    for entry in _list_data(plain.get('payments')):
        payment = _dict(entry.get('payment'))
        candidate = object_id(entry.get('payment_intent')) or object_id(payment.get('payment_intent'))
        if not candidate:
            continue
        if entry.get('status') == 'paid' or entry.get('is_default'):
            return candidate
        if fallback is None:
            fallback = candidate
    return fallback


def _is_proration_line(line: dict) -> bool:
    if line.get('proration'):
        return True
    details = _dict(_dict(line.get('parent')).get('subscription_item_details'))
    return bool(details.get('proration'))


def invoice_period_end(invoice) -> Optional[datetime]:
    """End of the billed subscription period on an invoice, as naive UTC.

    Prefers non-proration lines so a downgrade credit line does not mask the
    real cycle end, skips point-in-time lines (``start == end``, typical of
    one-time items) and returns None for one-time invoices.
    """
    plain = _dict(as_plain(invoice))
    if not plain or invoice_kind(plain) == 'one_time':
        return None
    regular = []
    every = []
    for line in _list_data(plain.get('lines')):
        line_parent = _dict(line.get('parent'))
        if (
            line_parent.get('type') == 'invoice_item_details'
            and not _dict(line_parent.get('invoice_item_details')).get('subscription')
        ):
            continue
        period = _dict(line.get('period'))
        start, end = period.get('start'), period.get('end')
        if not _is_ts(end):
            continue
        if _is_ts(start) and end <= start:
            continue
        every.append(end)
        if not _is_proration_line(line):
            regular.append(end)
    chosen = regular or every
    return from_stripe_ts(max(chosen)) if chosen else None


def normalize_invoice(invoice) -> Dict[str, Any]:
    """Plain invoice dict with ``payment_intent`` and ``subscription`` backfilled."""
    plain = as_plain(invoice)
    if not isinstance(plain, dict):
        return plain
    normalized = dict(plain)
    if not object_id(normalized.get('payment_intent')):
        pi_id = invoice_payment_intent_id(normalized)
        if pi_id:
            normalized['payment_intent'] = pi_id
    if not object_id(normalized.get('subscription')):
        sub_id = invoice_subscription_id(normalized)
        if sub_id:
            normalized['subscription'] = sub_id
    return normalized


# ---------------------------------------------------------------------------
# PaymentIntents
# ---------------------------------------------------------------------------

def payment_intent_invoice_id(payment_intent) -> Optional[str]:
    """Invoice id for a PaymentIntent on classic or flexible payloads.

    ``payment_details.order_reference`` can also hold a Checkout Session id
    (``cs_...``) for one-time payments, so only ``in_`` values count.
    """
    plain = _dict(as_plain(payment_intent))
    direct = object_id(plain.get('invoice'))
    if direct:
        return direct
    order_ref = _dict(plain.get('payment_details')).get('order_reference')
    if isinstance(order_ref, str) and order_ref.startswith('in_'):
        return order_ref
    return None


def normalize_payment_intent(payment_intent) -> Dict[str, Any]:
    """Plain PaymentIntent dict with ``invoice`` backfilled as a string id."""
    plain = as_plain(payment_intent)
    if not isinstance(plain, dict):
        return plain
    normalized = dict(plain)
    if not object_id(normalized.get('invoice')):
        inv_id = payment_intent_invoice_id(normalized)
        if inv_id:
            normalized['invoice'] = inv_id
    return normalized


def normalize_event_object(event_type: str, obj) -> Dict[str, Any]:
    """Normalize ``event.data.object`` for classic and flexible API shapes."""
    plain = as_plain(obj)
    if not isinstance(plain, dict):
        return plain
    obj_type = plain.get('object')
    event_type = event_type or ''
    if event_type.startswith('customer.subscription.') or obj_type == 'subscription':
        return normalize_subscription(plain)
    if event_type.startswith('invoice.') or obj_type == 'invoice':
        return normalize_invoice(plain)
    if event_type.startswith('payment_intent.') or obj_type == 'payment_intent':
        return normalize_payment_intent(plain)
    return plain


def metadata_user_id(stripe_object) -> Optional[str]:
    """``metadata.user_id`` from the object or its subscription details.

    Subscription invoices carry the subscription's metadata in
    ``subscription_details.metadata`` (classic) or
    ``parent.subscription_details.metadata`` (flexible).
    """
    plain = _dict(as_plain(stripe_object))
    candidates = (
        _dict(plain.get('metadata')),
        _dict(_dict(plain.get('subscription_details')).get('metadata')),
        _dict(_dict(_dict(plain.get('parent')).get('subscription_details')).get('metadata')),
    )
    for meta in candidates:
        raw = meta.get('user_id')
        if raw not in (None, ''):
            return str(raw)
    client_ref = plain.get('client_reference_id')
    if isinstance(client_ref, str) and client_ref:
        return client_ref
    return None


def metadata_app(stripe_object) -> Optional[str]:
    """``metadata.app`` (PAYMENTSVC_APP_ID stamp) from the object or its
    subscription details, or None when no app stamp is present."""
    plain = _dict(as_plain(stripe_object))
    candidates = (
        _dict(plain.get('metadata')),
        _dict(_dict(plain.get('subscription_details')).get('metadata')),
        _dict(_dict(_dict(plain.get('parent')).get('subscription_details')).get('metadata')),
    )
    for meta in candidates:
        raw = meta.get('app')
        if raw not in (None, ''):
            return str(raw)
    return None


def subscription_price(sub) -> Optional[Dict[str, Any]]:
    """The first item's price object (plans are single-item subscriptions)."""
    for item in _list_data(_dict(as_plain(sub)).get('items')):
        price = item.get('price') or item.get('plan')
        if isinstance(price, dict):
            return price
        if isinstance(price, str):
            return {'id': price}
    return None


def price_interval(price) -> Optional[str]:
    """``'month'`` / ``'year'`` (or another Stripe interval) for a recurring price."""
    plain = _dict(as_plain(price))
    recurring = _dict(plain.get('recurring'))
    interval = recurring.get('interval') or plain.get('interval')
    return interval if isinstance(interval, str) and interval else None


# ---------------------------------------------------------------------------
# Request options and API versions
# ---------------------------------------------------------------------------

def configured_api_version(config) -> Optional[str]:
    """The Stripe API version this package should send, or None."""
    config = config or {}
    return config.get('PAYMENTSVC_STRIPE_API_VERSION') or config.get('STRIPE_API_VERSION') or None


def request_options(config) -> Dict[str, str]:
    """Per-request ``api_key`` / ``stripe_version`` for this package's calls.

    Passing them per call means the package never depends on (or fights
    over) the process-global ``stripe.api_key`` / ``stripe.api_version``,
    so two PaymentSvc instances with different keys, or a host app pinned
    to another API version, do not interfere. Empty when nothing is
    configured, in which case stripe-python's globals apply.
    """
    config = config or {}
    opts = {}
    key = config.get('STRIPE_API_KEY')
    if key:
        opts['api_key'] = key
    version = configured_api_version(config)
    if version:
        opts['stripe_version'] = version
    return opts


def effective_api_version(config=None) -> Optional[str]:
    """API version a call made with ``request_options(config)`` will use."""
    import stripe
    return configured_api_version(config) or getattr(stripe, 'api_version', None)


def api_version_at_least(version: Optional[str], minimum: str) -> bool:
    """Compare Stripe API versions by their date prefix (``YYYY-MM-DD``)."""
    if not version:
        return False
    return str(version)[:10] >= minimum[:10]


__all__ = [
    'LIVE_SUBSCRIPTION_STATUSES',
    'ACCESS_GRANTING_STATUSES',
    'TERMINAL_SUBSCRIPTION_STATUSES',
    'as_plain',
    'json_safe',
    'object_id',
    'from_stripe_ts',
    'subscription_period',
    'subscription_cancel_schedule',
    'subscription_price_ids',
    'normalize_subscription',
    'invoice_subscription_id',
    'invoice_kind',
    'is_subscription_invoice',
    'is_non_subscription_invoice',
    'invoice_payment_intent_id',
    'invoice_period_end',
    'normalize_invoice',
    'payment_intent_invoice_id',
    'normalize_payment_intent',
    'normalize_event_object',
    'metadata_user_id',
    'metadata_app',
    'subscription_price',
    'price_interval',
    'configured_api_version',
    'request_options',
    'effective_api_version',
    'api_version_at_least',
]
