import pytest

from app.integrations.headscale.client import _headscale_circuit_breaker
from app.utils.circuit_breaker import CircuitState


@pytest.fixture(autouse=True)
def reset_headscale_circuit_breaker():
    """Evita vazamento de estado do Circuit Breaker global do Headscale entre testes."""
    _headscale_circuit_breaker._state = CircuitState.CLOSED
    _headscale_circuit_breaker._failure_count = 0
    _headscale_circuit_breaker._last_failure_time = None
    yield
    _headscale_circuit_breaker._state = CircuitState.CLOSED
    _headscale_circuit_breaker._failure_count = 0
    _headscale_circuit_breaker._last_failure_time = None
