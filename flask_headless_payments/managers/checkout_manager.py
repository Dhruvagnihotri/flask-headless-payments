"""
flask_headless_payments.managers.checkout_manager
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Checkout session management.
"""

import stripe
import logging
from typing import Optional, Dict, Any, List

from flask_headless_payments.stripe_compat import (
    api_version_at_least,
    as_plain,
    effective_api_version,
    metadata_app,
    metadata_user_id,
    object_id,
    request_options,
)

logger = logging.getLogger(__name__)

#: Stripe renamed Checkout's ui_mode values in API 2026-03-25.dahlia
#: ('embedded' -> 'embedded_page', 'hosted' -> 'hosted_page').
_UI_MODE_RENAME_VERSION = '2026-03-25'

DEFAULT_SUCCESS_URL = 'http://localhost:3000/success'
DEFAULT_CANCEL_URL = 'http://localhost:3000/cancel'
DEFAULT_RETURN_URL = 'http://localhost:3000/account'


def _with_session_placeholder(url: str) -> str:
    if '{CHECKOUT_SESSION_ID}' in url:
        return url
    return url + ('&' if '?' in url else '?') + 'session_id={CHECKOUT_SESSION_ID}'


class CheckoutManager:
    """Manages Stripe Checkout sessions."""

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize checkout manager.

        Args:
            config: Flask app configuration
        """
        self.config = config
        self.success_url = config.get('PAYMENTSVC_SUCCESS_URL') or DEFAULT_SUCCESS_URL
        self.cancel_url = config.get('PAYMENTSVC_CANCEL_URL') or DEFAULT_CANCEL_URL

    @property
    def stripe_opts(self) -> Dict[str, str]:
        return request_options(self.config)

    def stripe_ui_mode(self, ui_mode: str) -> str:
        """Stripe's name for a client ui_mode ('hosted' / 'embedded') on the
        API version this package sends. Override with PAYMENTSVC_EMBEDDED_UI_MODE."""
        if ui_mode == 'embedded':
            override = self.config.get('PAYMENTSVC_EMBEDDED_UI_MODE')
            if override:
                return override
            renamed = api_version_at_least(effective_api_version(self.config), _UI_MODE_RENAME_VERSION)
            return 'embedded_page' if renamed else 'embedded'
        return ui_mode

    def create_checkout_session(
        self,
        customer_id: str,
        price_id: str,
        mode: str = 'subscription',
        trial_days: Optional[int] = None,
        metadata: Optional[Dict] = None,
        success_url: Optional[str] = None,
        cancel_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        ui_mode: Optional[str] = None,
        return_url: Optional[str] = None,
        discounts: Optional[List[Dict[str, str]]] = None,
        allow_promotion_codes: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Create a Stripe Checkout session.

        Args:
            customer_id: Stripe customer ID
            price_id: Stripe price ID
            mode: Checkout mode ('subscription' or 'payment')
            trial_days: Trial period in days (subscription mode only)
            metadata: Metadata copied onto the session and onto
                subscription_data / payment_intent_data
            success_url: Custom success URL (hosted mode)
            cancel_url: Custom cancel URL (hosted mode)
            idempotency_key: Stripe idempotency key
            ui_mode: None / 'hosted' (redirect) or 'embedded' (returns a
                client_secret for Stripe's embedded Checkout)
            return_url: where embedded Checkout sends the customer afterwards
                (defaults to the success URL)
            discounts: e.g. ``[{'promotion_code': 'promo_...'}]``
            allow_promotion_codes: show Checkout's promotion code box
                (ignored when ``discounts`` is set; Stripe allows only one)

        Returns:
            dict: Checkout session object
        """
        try:
            session_params = {
                'customer': customer_id,
                'mode': mode,
                'line_items': [{'price': price_id, 'quantity': 1}],
            }

            if ui_mode == 'embedded':
                session_params['ui_mode'] = self.stripe_ui_mode('embedded')
                session_params['return_url'] = _with_session_placeholder(
                    return_url or success_url or self.success_url)
            else:
                session_params['success_url'] = _with_session_placeholder(success_url or self.success_url)
                session_params['cancel_url'] = cancel_url or self.cancel_url

            if mode == 'subscription' and trial_days:
                session_params['subscription_data'] = {
                    'trial_period_days': trial_days
                }

            if metadata:
                session_params['metadata'] = metadata
                if mode == 'subscription':
                    session_params['subscription_data'] = session_params.get('subscription_data', {})
                    session_params['subscription_data']['metadata'] = metadata
                elif mode == 'payment':
                    # Checkout Session metadata is NOT copied onto the
                    # PaymentIntent of a one-time payment; without this the
                    # webhook's metadata.user_id fallback has nothing to read
                    # for a customerless purchase.
                    session_params['payment_intent_data'] = {'metadata': metadata}

            if discounts:
                session_params['discounts'] = discounts
            elif allow_promotion_codes:
                session_params['allow_promotion_codes'] = True

            create_kwargs = dict(self.stripe_opts)
            if idempotency_key:
                create_kwargs['idempotency_key'] = idempotency_key

            session = stripe.checkout.Session.create(**session_params, **create_kwargs)

            logger.info(f"Created checkout session {session.id} for customer {customer_id}")
            return session

        except stripe.error.StripeError as e:
            logger.error(f"Failed to create checkout session: {e}")
            raise

    def expire_open_subscription_sessions(self, customer_id: str, user_id, app_id: Optional[str] = None) -> int:
        """Expire this user's other open subscription-mode Checkout Sessions.

        Two tabs (or a back button) can each open Checkout before either
        completes, and completing both bills two subscriptions. Only sessions
        this package created for the same user (``metadata.user_id`` and,
        with PAYMENTSVC_APP_ID, ``metadata.app``) are touched. Best effort:
        errors are logged and the new checkout goes ahead.
        """
        if not customer_id:
            return 0
        expired = 0
        try:
            page = as_plain(stripe.checkout.Session.list(
                customer=customer_id, status='open', limit=20, **self.stripe_opts))
        except stripe.error.StripeError as e:
            logger.warning(f"Could not list open checkout sessions for {customer_id}: {e}")
            return 0
        for session in (page or {}).get('data') or []:
            if not isinstance(session, dict) or session.get('mode') != 'subscription':
                continue
            if str(metadata_user_id(session) or '') != str(user_id):
                continue
            if app_id and metadata_app(session) != str(app_id):
                continue
            try:
                stripe.checkout.Session.expire(session['id'], **self.stripe_opts)
                expired += 1
                logger.info(f"Expired superseded checkout session {session['id']} for user {user_id}")
            except stripe.error.StripeError as e:
                logger.warning(f"Could not expire checkout session {session.get('id')}: {e}")
        return expired

    def session_price_ids(self, session_id: str) -> set:
        """Price ids on a Checkout Session's line items (one API call)."""
        page = as_plain(stripe.checkout.Session.list_line_items(session_id, limit=10, **self.stripe_opts))
        ids = set()
        for item in (page or {}).get('data') or []:
            price_id = object_id((item or {}).get('price'))
            if price_id:
                ids.add(price_id)
        return ids

    def create_portal_session(
        self,
        customer_id: str,
        return_url: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Create a Stripe Customer Portal session.

        Args:
            customer_id: Stripe customer ID
            return_url: URL to return to after portal session

        Returns:
            dict: Portal session object
        """
        try:
            return_url = return_url or self.config.get('PAYMENTSVC_RETURN_URL') or DEFAULT_RETURN_URL

            session = stripe.billing_portal.Session.create(
                customer=customer_id,
                return_url=return_url,
                **self.stripe_opts,
            )

            logger.info(f"Created portal session for customer {customer_id}")
            return session

        except stripe.error.StripeError as e:
            logger.error(f"Failed to create portal session: {e}")
            raise

    def retrieve_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """
        Retrieve a checkout session.

        Args:
            session_id: Stripe session ID

        Returns:
            dict: Session object or None
        """
        try:
            session = stripe.checkout.Session.retrieve(session_id, **self.stripe_opts)
            return session
        except stripe.error.StripeError as e:
            logger.error(f"Failed to retrieve session: {e}")
            return None
