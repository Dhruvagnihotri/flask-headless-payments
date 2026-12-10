"""
flask_headless_payments.utils.retry
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Retry logic with exponential backoff, and a circuit breaker, for Stripe API calls.
"""

import inspect
import logging
import random
import threading
import time
import uuid
from functools import wraps
from typing import Callable, Tuple, Type

import stripe

logger = logging.getLogger(__name__)

#: Errors that mean "Stripe or the network is unhealthy". Only these are
#: retried and only these count toward opening the circuit. Card declines,
#: invalid requests (for example a stale customer id) and permission errors
#: are caused by the request itself; retrying them is pointless and letting
#: them trip a process-wide breaker turned a handful of user mistakes into
#: a 60 second outage for every user.
TRANSIENT_STRIPE_ERRORS: Tuple[Type[Exception], ...] = (
    stripe.error.RateLimitError,
    stripe.error.APIConnectionError,
    stripe.error.APIError,
)


class CircuitOpenError(stripe.error.APIConnectionError):
    """Raised instead of calling Stripe while the circuit breaker is open.

    Subclasses APIConnectionError so existing ``except stripe.error.StripeError``
    handlers and the package's 503 error handler treat it as a connectivity
    problem rather than an unexpected 500.
    """

    def __init__(self, message="Stripe is temporarily unavailable (circuit breaker open)"):
        super().__init__(message)


def _accepts_idempotency_key(func: Callable) -> bool:
    try:
        return 'idempotency_key' in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


def retry_with_backoff(
    max_retries: int = 3,
    backoff_factor: float = 2.0,
    exceptions: Tuple[Type[Exception], ...] = TRANSIENT_STRIPE_ERRORS,
    base_delay: float = 1.0,
):
    """
    Decorator to retry function calls with exponential backoff and jitter.

    If the wrapped function takes an ``idempotency_key`` argument and the
    caller did not pass one, a single key is generated up front and reused
    for every attempt. Without this, retrying a create call after a timeout
    (where Stripe may already have created the object) produced duplicates,
    for example two subscriptions for one checkout.

    Usage:
        @retry_with_backoff(max_retries=3)
        def create_customer(..., idempotency_key=None):
            return stripe.Customer.create(..., idempotency_key=idempotency_key)
    """
    def decorator(func: Callable):
        injects_key = _accepts_idempotency_key(func)

        @wraps(func)
        def wrapper(*args, **kwargs):
            if injects_key and not kwargs.get('idempotency_key'):
                kwargs['idempotency_key'] = f"paymentsvc_retry_{uuid.uuid4().hex}"

            attempt = 0
            delay = base_delay
            while True:
                try:
                    return func(*args, **kwargs)
                except exceptions as e:
                    if isinstance(e, CircuitOpenError):
                        # The breaker is open; sleeping and retrying only
                        # holds the request thread for seconds to fail anyway.
                        raise
                    attempt += 1
                    if attempt > max_retries:
                        logger.error(f"Failed after {max_retries} retries: {func.__name__}. Error: {e}")
                        raise
                    sleep_time = delay * (0.9 + 0.2 * random.random())
                    logger.warning(
                        f"Retry {attempt}/{max_retries} for {func.__name__} "
                        f"after {sleep_time:.2f}s. Error: {e}"
                    )
                    time.sleep(sleep_time)
                    delay *= backoff_factor

        return wrapper
    return decorator


class CircuitBreaker:
    """
    Circuit breaker for Stripe API calls.

    States: CLOSED (normal) -> OPEN (failing) -> HALF_OPEN (testing).
    Only ``expected_exceptions`` (transient infrastructure errors) count as
    failures; any other exception passes through without touching state.
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        timeout: float = 60.0,
        expected_exceptions: Tuple[Type[Exception], ...] = TRANSIENT_STRIPE_ERRORS,
        expected_exception: Type[Exception] = None,
    ):
        self.failure_threshold = failure_threshold
        self.timeout = timeout
        # ``expected_exception`` is the pre-0.3 keyword; keep accepting it.
        if expected_exception is not None:
            expected_exceptions = (expected_exception,)
        self.expected_exceptions = expected_exceptions
        self.failure_count = 0
        self.last_failure_time = None
        self.state = 'CLOSED'
        self._lock = threading.Lock()

    def call(self, func: Callable, *args, **kwargs):
        with self._lock:
            if self.state == 'OPEN':
                if self._should_attempt_reset():
                    self.state = 'HALF_OPEN'
                    logger.info("Circuit breaker entering HALF_OPEN state")
                else:
                    raise CircuitOpenError()

        try:
            result = func(*args, **kwargs)
        except CircuitOpenError:
            raise
        except self.expected_exceptions:
            self._on_failure()
            raise
        self._on_success()
        return result

    def _on_success(self):
        with self._lock:
            if self.state == 'HALF_OPEN':
                logger.info("Circuit breaker reset to CLOSED state")
            self.state = 'CLOSED'
            self.failure_count = 0
            self.last_failure_time = None

    def _on_failure(self):
        with self._lock:
            self.failure_count += 1
            self.last_failure_time = time.time()
            if self.state == 'HALF_OPEN' or self.failure_count >= self.failure_threshold:
                self.state = 'OPEN'
                logger.error(f"Circuit breaker OPENED after {self.failure_count} failures")

    def _should_attempt_reset(self) -> bool:
        if self.last_failure_time is None:
            return True
        return (time.time() - self.last_failure_time) >= self.timeout

    def reset(self):
        """Force the breaker closed (useful in tests and admin tooling)."""
        with self._lock:
            self.state = 'CLOSED'
            self.failure_count = 0
            self.last_failure_time = None


# Global circuit breaker instance
_stripe_circuit_breaker = CircuitBreaker()


def get_circuit_breaker() -> CircuitBreaker:
    """Return the process-wide Stripe circuit breaker."""
    return _stripe_circuit_breaker


def with_circuit_breaker(func: Callable):
    """
    Decorator to protect function with circuit breaker.

    Usage:
        @with_circuit_breaker
        def stripe_operation():
            return stripe.Customer.create(...)
    """
    @wraps(func)
    def wrapper(*args, **kwargs):
        return _stripe_circuit_breaker.call(func, *args, **kwargs)
    return wrapper
