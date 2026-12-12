"""
flask_headless_payments.core
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Main PaymentSvc extension class.
"""

from flask import Flask
from typing import Optional, Dict, Any
import logging
import re
import stripe

logger = logging.getLogger(__name__)


def _stripe_api_version_is_library_default() -> bool:
    """True when nobody has changed stripe.api_version from stripe-python's own pin."""
    current = getattr(stripe, 'api_version', None)
    if not current:
        return True
    try:
        from stripe._api_version import _ApiVersion
        return current == _ApiVersion.CURRENT
    except Exception:  # pragma: no cover - very old stripe-python
        return False


class PaymentSvc:
    """
    Main Flask-PaymentSvc extension.
    
    Usage:
        app = Flask(__name__)
        payments = PaymentSvc(app, plans={...})
        
    Or with app factory:
        payments = PaymentSvc()
        payments.init_app(app, plans={...})
    """
    
    def __init__(
        self,
        app: Optional[Flask] = None,
        user_model=None,
        customer_model=None,
        payment_model=None,
        webhook_event_model=None,
        usage_record_model=None,
        subscription_event_model=None,
        plans: Optional[Dict[str, Dict[str, Any]]] = None,
        blueprint_name: str = 'paymentsvc',
        url_prefix: Optional[str] = None,
        webhook_secret: Optional[str] = None,
        trial_days_resolver=None,
        checkout_guard=None,
        current_user_loader=None,
        **kwargs
    ):
        """
        Initialize the extension.
        
        Args:
            app: Flask application instance (optional)
            user_model: Custom User model (must include SubscriptionMixin)
            customer_model: Custom Customer model (optional)
            payment_model: Custom Payment model (optional)
            webhook_event_model: Custom WebhookEvent model (optional)
            usage_record_model: Custom UsageRecord model (optional)
            subscription_event_model: Custom SubscriptionEvent model (optional):
                append-only subscription history ledger, populated automatically
                from customer.subscription.created/updated/deleted webhooks
            plans: Plan configuration dictionary
            blueprint_name: Unique name for the blueprint (default: 'paymentsvc')
            url_prefix: URL prefix for routes (default: from config or '/api/payments')
            webhook_secret: Stripe webhook secret for this instance (for monorepo support)
            trial_days_resolver: optional fn(user, plan_name, billing_interval,
                default_days) -> int deciding the trial length for /checkout
                (0 or None means no trial). The client can never raise it.
            checkout_guard: optional fn(user, plan_name, billing_interval)
                returning None to continue or (body, status) to reject a
                /checkout or /upgrade request (for example blocked accounts).
            current_user_loader: optional fn() -> user or None. When set, the
                payment routes and decorators use it to find the signed-in
                user instead of flask-jwt-extended (whose identity may be an
                id or an email). Return None to answer 401.
            **kwargs: Additional configuration options
        """
        self.app = None
        self.db = None
        
        # Store model classes
        self.user_model = user_model
        self.customer_model = customer_model
        self.payment_model = payment_model
        self.webhook_event_model = webhook_event_model
        self.usage_record_model = usage_record_model
        self.subscription_event_model = subscription_event_model
        
        # Store plan configuration
        self.plans = plans or {}
        
        # Store blueprint configuration
        self.blueprint_name = blueprint_name
        self.url_prefix = url_prefix
        self.webhook_secret = webhook_secret
        self.trial_days_resolver = trial_days_resolver
        self.checkout_guard = checkout_guard
        self.current_user_loader = current_user_loader
        self.cors_origins = []
        
        # Managers
        self.subscription_manager = None
        self.checkout_manager = None
        self.webhook_manager = None
        self.plan_manager = None
        
        if app is not None:
            self.init_app(app, plans=plans, **kwargs)
    
    def init_app(self, app: Flask, plans: Optional[Dict[str, Dict[str, Any]]] = None, **kwargs):
        """
        Initialize the extension with Flask app.
        
        Args:
            app: Flask application instance
            plans: Plan configuration dictionary
            **kwargs: Additional configuration options
        """
        self.app = app
        self.config = app.config
        
        # Load default configuration
        self._load_config(app)
        
        # Validate required configuration
        self._validate_config(app)
        
        # Use provided plans or from kwargs
        if plans:
            self.plans = plans
        
        # Extract url_prefix, blueprint_name, and webhook_secret from kwargs if provided
        # This allows overriding via init_app for app factory pattern
        if 'url_prefix' in kwargs and not self.url_prefix:
            self.url_prefix = kwargs['url_prefix']
        if 'blueprint_name' in kwargs and self.blueprint_name == 'paymentsvc':
            self.blueprint_name = kwargs['blueprint_name']
        if 'webhook_secret' in kwargs and not self.webhook_secret:
            self.webhook_secret = kwargs['webhook_secret']
        if kwargs.get('trial_days_resolver') is not None:
            self.trial_days_resolver = kwargs['trial_days_resolver']
        if kwargs.get('checkout_guard') is not None:
            self.checkout_guard = kwargs['checkout_guard']
        if kwargs.get('current_user_loader') is not None:
            self.current_user_loader = kwargs['current_user_loader']
        self.url_prefix = self.url_prefix or app.config.get('PAYMENTSVC_URL_PREFIX', '/api/payments')

        # Initialize database
        self._init_database(app)
        
        # Initialize Stripe
        self._init_stripe(app)
        
        # Initialize managers
        self._init_managers(app)
        
        # Initialize CORS
        self._init_cors(app)
        
        # Register routes (and, by default, blueprint-scoped error handlers)
        self._init_routes(app)

        # App-wide error handlers only with PAYMENTSVC_ERROR_HANDLER_SCOPE='app'.
        self._init_error_handlers(app)

        self._warn_on_default_urls(app)

        # Store in app.extensions
        if not hasattr(app, 'extensions'):
            app.extensions = {}
        app.extensions['paymentsvc'] = self
        
        logger.info("Flask-PaymentSvc initialized successfully")
    
    def _load_config(self, app):
        """Load default configuration."""
        from flask_headless_payments.config import DEFAULT_CONFIG
        
        for key, value in DEFAULT_CONFIG.items():
            app.config.setdefault(key, value)
    
    def _validate_config(self, app):
        """Validate required configuration."""
        stripe_key = app.config.get('STRIPE_API_KEY')
        if not stripe_key:
            logger.warning("STRIPE_API_KEY not configured - payment functionality will not work")
        
        webhook_secret = (app.config.get(f'STRIPE_WEBHOOK_SECRET_{self.blueprint_name.upper()}') or 
                          app.config.get('STRIPE_WEBHOOK_SECRET'))
        if not webhook_secret:
            logger.warning("STRIPE_WEBHOOK_SECRET not configured - webhooks will not work")
    
    def _init_database(self, app):
        """Initialize database."""
        from flask_headless_payments import extensions
        
        # ALWAYS use existing db if available (priority order)
        if 'sqlalchemy' in app.extensions:
            logger.info("Using existing SQLAlchemy from app.extensions['sqlalchemy']")
            self.db = app.extensions['sqlalchemy']
            extensions.set_db(self.db)
        elif hasattr(app, 'db') and app.db:
            logger.info("Using existing SQLAlchemy from app.db")
            self.db = app.db
            extensions.set_db(self.db)
        else:
            logger.info("Creating new SQLAlchemy instance")
            self.db = extensions.get_db()
            self.db.init_app(app)
        
        # Create default models for any slot the caller hasn't already
        # overridden. Must be skip_X=True keyed off whether X_model was
        # actually passed in, NOT a "does a table named paymentsvc_X
        # already exist" guess (see create_default_models' own docstring):
        # every real app's custom models use their own table names
        # (pdfcourt's are bare 'customers', 'payments', ...), never
        # 'paymentsvc_*', so a name-collision check never fires and the
        # full unused default set kept getting created via db.create_all()
        # on every single start regardless.
        # Customer is additionally skipped whenever user_model already
        # carries its own stripe_customer_id (SubscriptionMixin puts one
        # there). Every real consumer of this package uses that mixin,
        # and subscription_manager.py's get_or_create_customer/
        # recreate_stale_customer now read and write that field directly
        # in preference to a separate Customer row when it's present. A
        # dedicated Customer table only earns its keep for apps whose
        # user model does NOT carry stripe_customer_id itself (e.g. a
        # billing model where one Stripe customer maps to multiple
        # internal users). Confirmed via a real audit that pdfcourt's
        # own Customer usage was otherwise 100% redundant with the field
        # already on its User model: every webhook handler resolves the
        # customer_id -> user mapping via user_model.query.filter_by(
        # stripe_customer_id=...), never via Customer at all, and 8 of
        # Customer's 12 columns (payment method, address, tax) were never
        # read or written anywhere; Stripe's own hosted Customer Portal
        # is what actually manages that data.
        from flask_headless_payments.models import create_default_models
        (default_customer, default_payment, default_webhook_event,
         default_usage_record, default_subscription_event) = create_default_models(
            self.db,
            skip_customer=(
                self.customer_model is not None
                or (self.user_model is not None and hasattr(self.user_model, 'stripe_customer_id'))
            ),
            skip_payment=self.payment_model is not None,
            skip_webhook_event=self.webhook_event_model is not None,
            skip_usage_record=self.usage_record_model is not None,
            skip_subscription_event=self.subscription_event_model is not None,
        )

        # Use custom models where provided, defaults otherwise
        self.customer_model = self.customer_model or default_customer
        self.subscription_event_model = self.subscription_event_model or default_subscription_event
        self.payment_model = self.payment_model or default_payment
        self.webhook_event_model = self.webhook_event_model or default_webhook_event
        self.usage_record_model = self.usage_record_model or default_usage_record
        
        # User model must be provided or exist
        if not self.user_model:
            # Try to get from app extensions (flask-headless-auth)
            auth_svc = app.extensions.get('authsvc')
            if auth_svc and hasattr(auth_svc, 'user_model'):
                self.user_model = auth_svc.user_model
                logger.info("Using User model from flask-headless-auth")
            else:
                raise ValueError(
                    "user_model is required. Either provide it explicitly or ensure "
                    "flask-headless-auth is initialized first."
                )
        
        # Verify User model has SubscriptionMixin
        from flask_headless_payments.mixins import SubscriptionMixin
        if not any(isinstance(base, type) and issubclass(base, SubscriptionMixin) 
                   for base in self.user_model.__mro__):
            logger.warning(
                "User model does not include SubscriptionMixin. "
                "Please add SubscriptionMixin to your User model for subscription tracking. "
                "Example: class User(db.Model, SubscriptionMixin): ..."
            )
        
        # Validate custom models have required fields
        self._validate_models()
        
        # Create tables
        with app.app_context():
            self.db.create_all()
            logger.info("Payment database tables created")
    
    def _validate_models(self):
        """
        Validate that custom models have all required fields.
        
        This prevents runtime errors when the webhook_manager or other
        components try to access expected fields.
        """
        errors = []
        warnings = []
        
        # Required fields for WebhookEvent model (used by webhook_manager)
        webhook_required = {
            'stripe_event_id': 'String - Stripe event ID',
            'event_type': 'String - Event type (e.g., checkout.session.completed)',
            'data': 'JSON - Event data payload (MUST be named "data", not "event_data")',
            'processed': 'Boolean - Whether event has been processed',
            'error': 'Text - Error message if processing failed',
        }
        
        if self.webhook_event_model:
            model_columns = {c.name for c in self.webhook_event_model.__table__.columns}
            for field, description in webhook_required.items():
                if field not in model_columns:
                    errors.append(
                        f"WebhookEvent model missing required field '{field}' ({description})"
                    )
        
        # Required fields for Customer model
        customer_required = {
            'stripe_customer_id': 'String - Stripe customer ID',
            'user_id': 'Integer - Reference to User',
            'email': 'String - Customer email',
        }
        
        if self.customer_model:
            model_columns = {c.name for c in self.customer_model.__table__.columns}
            for field, description in customer_required.items():
                if field not in model_columns:
                    errors.append(
                        f"Customer model missing required field '{field}' ({description})"
                    )
        
        # Required fields for Payment model
        payment_required = {
            'user_id': 'Integer - Reference to User',
            'amount': 'Integer - Amount in cents',
            'status': 'String - Payment status',
        }
        
        if self.payment_model:
            model_columns = {c.name for c in self.payment_model.__table__.columns}
            for field, description in payment_required.items():
                if field not in model_columns:
                    warnings.append(
                        f"Payment model missing field '{field}' ({description})"
                    )
        
        # Log errors and warnings
        for warning in warnings:
            logger.warning(f"⚠️ {warning}")
        
        for error in errors:
            logger.error(f"❌ {error}")
        
        if errors:
            logger.error(
                "\n" + "="*60 + "\n"
                "FLASK-HEADLESS-PAYMENTS MODEL VALIDATION FAILED\n"
                "="*60 + "\n"
                "Your custom models are missing required fields.\n\n"
                "SOLUTION: Either:\n"
                "1. Inherit from the mixins (they auto-create columns):\n"
                "   class MyWebhookEvent(db.Model, WebhookEventMixin):\n"
                "       __tablename__ = 'my_webhook_events'\n"
                "       id = db.Column(db.Integer, primary_key=True)\n"
                "       # Mixin adds: data, processed, error, etc.\n\n"
                "2. Or don't pass custom models (use package defaults):\n"
                "   PaymentSvc(app, user_model=User)  # Uses default tables\n"
                "="*60
            )
    
    def _init_stripe(self, app):
        """Initialize Stripe.

        Every call this package makes passes ``api_key`` and
        ``stripe_version`` per request (stripe_compat.request_options), so
        it does not depend on the process-global settings. The globals are
        still filled in when the host app left them unset
        (PAYMENTSVC_SET_GLOBAL_STRIPE_CONFIG, default True), because host code
        written against 0.2.x may rely on this package having set them. A key
        or version the host already set is never overwritten.
        """
        from flask_headless_payments.stripe_compat import configured_api_version
        stripe_key = app.config.get('STRIPE_API_KEY')
        if not stripe_key:
            logger.warning("Stripe API key not configured")
            return
        if not app.config.get('PAYMENTSVC_SET_GLOBAL_STRIPE_CONFIG', True):
            logger.info("Stripe initialized (per-request key and version only)")
            return
        if not stripe.api_key:
            stripe.api_key = stripe_key
        elif stripe.api_key != stripe_key:
            logger.warning(
                "stripe.api_key is already set to a different key by the host app; leaving it. "
                "This PaymentSvc instance sends its own STRIPE_API_KEY on every call."
            )
        version = configured_api_version(app.config)
        if version and _stripe_api_version_is_library_default():
            stripe.api_version = version
        elif version and stripe.api_version != version:
            logger.info(
                f"stripe.api_version was set by the host app ({stripe.api_version}); leaving it. "
                f"This package sends {version} on its own calls."
            )
        logger.info("Stripe initialized")
    
    def _init_managers(self, app):
        """Initialize manager instances."""
        from flask_headless_payments.managers import (
            SubscriptionManager, CheckoutManager, WebhookManager, PlanManager
        )
        
        # Subscription Manager
        self.subscription_manager = SubscriptionManager(
            db=self.db,
            user_model=self.user_model,
            customer_model=self.customer_model,
            payment_model=self.payment_model,
            config=app.config,
        )
        
        # Checkout Manager
        self.checkout_manager = CheckoutManager(config=app.config)
        
        # Plan Manager
        if not self.plans:
            logger.warning("No plans configured. Define plans for subscription management.")
            self.plans = {'free': {'name': 'Free', 'price_id': None}}
        
        self.plan_manager = PlanManager(plans=self.plans)
        self.subscription_manager.plan_manager = self.plan_manager
        
        # Webhook Manager
        self.webhook_manager = WebhookManager(
            db=self.db,
            user_model=self.user_model,
            webhook_event_model=self.webhook_event_model,
            subscription_manager=self.subscription_manager,
            payment_model=self.payment_model,
            subscription_event_model=self.subscription_event_model,
            plan_manager=self.plan_manager,
            config=app.config,
        )

        logger.info("Payment managers initialized")
    
    def _init_cors(self, app):
        """Initialize CORS."""
        from flask_cors import CORS

        cors_origins = app.config.get('PAYMENTSVC_CORS_ORIGINS')
        if not cors_origins or cors_origins == ['*']:
            # Prefer the auth package's explicit allowlist when the payments
            # one was left at its wildcard default.
            auth_origins = app.config.get('AUTHSVC_CORS_ORIGINS')
            if auth_origins and auth_origins not in ('*', ['*']):
                cors_origins = auth_origins
        cors_origins = cors_origins or ['*']
        if isinstance(cors_origins, str):
            cors_origins = [o.strip() for o in cors_origins.split(',') if o.strip()]
        self.cors_origins = list(cors_origins)

        # A wildcard origin combined with credentials makes flask-cors echo
        # back ANY Origin with Allow-Credentials, letting any website read
        # cookie-authenticated responses. Wildcard stays usable for bearer
        # token apps, but without credentials.
        wildcard = '*' in cors_origins
        if wildcard:
            logger.warning(
                "PAYMENTSVC_CORS_ORIGINS is '*': payments CORS will not allow credentials. "
                "Set explicit origins if the frontend uses cookie auth."
            )

        # Scope to this blueprint's routes. Registering on the whole app
        # used to override the host app's own CORS policy for every route.
        # Exact boundary regex prevents /api/payments from matching /api/payments_v2.
        prefix_clean = self.url_prefix.rstrip('/')
        resource = rf"^{re.escape(prefix_clean)}(?:/.*)?$"
        CORS(
            app,
            resources={resource: {'origins': cors_origins}},
            supports_credentials=not wildcard,
            # X-Request-ID: consuming apps' own frontends now send this on
            # every request (see e.g. pdfwiz's apiClient.ts) so their
            # backend's request-id-correlated logging picks it up here too,
            # not just on their main app's own separately-registered CORS.
            # Must be allow_headers'd (inbound, needs preflight permission)
            # AND expose_headers'd (the response echo is otherwise hidden
            # from cross-origin JS even though it's genuinely on the wire).
            allow_headers=['Content-Type', 'Authorization', 'X-Requested-With', 'X-Request-ID'],
            expose_headers=['X-Request-ID'],
            methods=['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS'],
        )
        self._install_cors_guard(app, cors_origins)
        logger.info("CORS initialized for payments")

    def _install_cors_guard(self, app, cors_origins):
        """Strip CORS grants on payment routes for origins we did not allow.

        Another CORS registration on the same app (for example an auth
        package that reflects any Origin with credentials) can add
        Access-Control-Allow-Origin to our responses after flask-cors has
        run. This hook runs after every other app-level after_request
        handler (it is inserted first; Flask runs them in reverse) and, for
        paths under our URL prefix only, removes Allow-Origin and
        Allow-Credentials when the request Origin is not in our allowlist.
        With a '*' allowlist only Allow-Credentials is removed.
        """
        from flask import request

        prefix = self.url_prefix.rstrip('/')
        wildcard = '*' in cors_origins
        literal_allowed = set()
        regex_allowed = []
        _regex_hints = set('*+?^$[](){}|\\')
        for entry in cors_origins:
            if entry == '*':
                continue
            if isinstance(entry, re.Pattern):
                regex_allowed.append(entry)
            elif isinstance(entry, str):
                if any(ch in _regex_hints for ch in entry):
                    try:
                        regex_allowed.append(re.compile(entry, re.IGNORECASE))
                    except re.error:
                        literal_allowed.add(entry.rstrip('/').lower())
                else:
                    literal_allowed.add(entry.rstrip('/').lower())

        def _origin_permitted(raw_origin: str) -> bool:
            normalized = raw_origin.rstrip('/').lower()
            if normalized in literal_allowed:
                return True
            return any(pat.match(raw_origin) or pat.match(normalized) for pat in regex_allowed)

        def _payments_cors_guard(response):
            path = request.path or ''
            if not (path == prefix or path.startswith(prefix + '/')):
                return response
            if wildcard:
                response.headers.pop('Access-Control-Allow-Credentials', None)
                return response
            raw_origin = (request.headers.get('Origin') or '').strip()
            if raw_origin and not _origin_permitted(raw_origin):
                response.headers.pop('Access-Control-Allow-Origin', None)
                response.headers.pop('Access-Control-Allow-Credentials', None)
            return response

        app.after_request_funcs.setdefault(None, []).insert(0, _payments_cors_guard)
    
    def _init_routes(self, app):
        """Register payment routes."""
        from flask_headless_payments.routes import create_payment_blueprint
        
        # Use provided url_prefix or fall back to config or default
        url_prefix = self.url_prefix or app.config.get('PAYMENTSVC_URL_PREFIX', '/api/payments')

        # Create payment blueprint with unique name and instance-level webhook secret
        payment_bp = create_payment_blueprint(
            user_model=self.user_model,
            customer_model=self.customer_model,
            payment_model=self.payment_model,
            webhook_event_model=self.webhook_event_model,
            subscription_manager=self.subscription_manager,
            checkout_manager=self.checkout_manager,
            webhook_manager=self.webhook_manager,
            plan_manager=self.plan_manager,
            config=app.config,
            blueprint_name=self.blueprint_name,  # Pass unique blueprint name
            webhook_secret=self.webhook_secret,  # Pass instance-level webhook secret
            trial_days_resolver=self.trial_days_resolver,
            checkout_guard=self.checkout_guard,
            current_user_loader=self.current_user_loader,
        )

        if app.config.get('PAYMENTSVC_REGISTER_ERROR_HANDLERS', True) and \
                (app.config.get('PAYMENTSVC_ERROR_HANDLER_SCOPE') or 'blueprint') != 'app':
            from flask_headless_payments.errors import register_error_handlers
            register_error_handlers(payment_bp, db_model=self.user_model)

        self.blueprint = payment_bp
        app.register_blueprint(payment_bp, url_prefix=url_prefix)
        
        logger.info(f"Payment routes registered at {url_prefix} with blueprint '{self.blueprint_name}'")
    
    def _init_error_handlers(self, app):
        """App-wide error handlers, only with PAYMENTSVC_ERROR_HANDLER_SCOPE='app'.

        Since 0.3.0 the handlers are registered on the payments blueprint by
        default (see _init_routes), so the host app's own 404/405/500
        handling is untouched. user_model is passed so the handlers roll the
        session back on a DB exception.
        """
        from flask_headless_payments.errors import register_error_handlers
        if not app.config.get('PAYMENTSVC_REGISTER_ERROR_HANDLERS', True):
            logger.info("PAYMENTSVC_REGISTER_ERROR_HANDLERS=False: not registering payment error handlers")
            return
        if (app.config.get('PAYMENTSVC_ERROR_HANDLER_SCOPE') or 'blueprint') == 'app':
            register_error_handlers(app, db_model=self.user_model)

    def _warn_on_default_urls(self, app):
        """The redirect URLs default to http://localhost:3000; outside debug
        and testing that sends real customers to a dead page after paying."""
        if app.debug or app.testing:
            return
        for key in ('PAYMENTSVC_SUCCESS_URL', 'PAYMENTSVC_CANCEL_URL', 'PAYMENTSVC_RETURN_URL'):
            value = app.config.get(key) or ''
            if '://localhost' in value or '://127.0.0.1' in value:
                logger.error(
                    f"{key} is {value!r}. Stripe will send customers there after Checkout or the "
                    f"portal. Set it to your frontend URL."
                )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def process_event(self, event, run_callbacks: bool = True) -> bool:
        """Process a (verified) Stripe event: handlers, commit, callbacks.

        The public entry point for reconcile and replay jobs. Idempotent per
        event id; an event without an id is processed without an
        idempotency row. Returns False when the event should be retried.
        ``run_callbacks=False`` applies the handlers only.
        """
        return self.webhook_manager.process_event(event, run_callbacks=run_callbacks)

    def _usage_model_columns(self):
        model = self.usage_record_model
        if model is None or not hasattr(model, '__table__'):
            return None
        return {c.name: c for c in model.__table__.columns}

    def record_usage(self, user, metric: str, quantity: int = 1, metadata: Optional[Dict[str, Any]] = None,
                     commit: bool = True):
        """Write a UsageRecord row (no Stripe metered billing).

        Uses whichever of the usual columns the usage model has: ``action``
        (or ``metric``) for the metric name, ``quantity``, ``user_id``,
        ``timestamp`` and ``usage_metadata`` / ``usage_metadata_json``.
        Returns the row, or None when no usage model is configured.
        """
        columns = self._usage_model_columns()
        if columns is None:
            logger.info(f"Usage (not stored, no usage_record_model): user={getattr(user, 'id', user)} "
                        f"{metric}={quantity}")
            return None
        user_id = getattr(user, 'id', user)
        values = {'user_id': user_id, 'quantity': int(quantity)}
        values['metric' if 'metric' in columns and 'action' not in columns else 'action'] = metric
        if 'subscription_item_id' in columns:
            col = columns['subscription_item_id']
            values['subscription_item_id'] = getattr(user, 'stripe_subscription_id', None) or (
                '' if not col.nullable else None)
        for name in ('usage_metadata', 'usage_metadata_json'):
            if name in columns and metadata is not None:
                values[name] = metadata
                break
        row = self.usage_record_model(**values)
        self.db.session.add(row)
        if commit:
            try:
                self.db.session.commit()
            except Exception:
                self.db.session.rollback()
                raise
        return row

    def get_usage(self, user, metric: str, since=None) -> int:
        """Total quantity recorded for ``metric`` (optionally since a datetime)."""
        columns = self._usage_model_columns()
        if columns is None:
            return 0
        from sqlalchemy import func
        model = self.usage_record_model
        metric_col = getattr(model, 'action' if 'action' in columns else 'metric')
        query = self.db.session.query(func.coalesce(func.sum(model.quantity), 0)).filter(
            model.user_id == getattr(user, 'id', user), metric_col == metric)
        if since is not None:
            time_col = getattr(model, 'timestamp', None) or getattr(model, 'created_at', None)
            if time_col is not None:
                query = query.filter(time_col >= since)
        return int(query.scalar() or 0)

    def register_webhook_handler(self, event_type: str, handler):
        """
        Register a custom webhook handler.
        
        Usage:
            def my_handler(event_data, db, user_model):
                # Custom logic
                pass
            
            payments.register_webhook_handler('invoice.paid', my_handler)
        
        Args:
            event_type: Stripe event type
            handler: Handler function
        """
        if self.webhook_manager:
            self.webhook_manager.register_handler(event_type, handler)

