"""Test wiring: both downstream services are mounted in-process.

The tools and the model client both talk HTTP, and that is the part worth keeping - the retries,
the status-code mapping and the timeouts are all about HTTP. So rather than stubbing the clients
out, the tests swap their transports for ASGI transports pointed at the fake SkiTrak app and at
the real mock LLM. Every byte still goes through httpx and through the same error mapping; nothing
goes over a socket, so the suite runs in a couple of seconds and needs no Postgres, no RabbitMQ and
no Tomcat.
"""

import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "concierge"))
sys.path.insert(0, str(ROOT / "tools" / "mock-llm"))

from skitrak_concierge import llm                      # noqa: E402
from skitrak_concierge.tools import skitrak as tools   # noqa: E402
from tests import fake_skitrak                         # noqa: E402


@pytest.fixture
def fake_services(monkeypatch):
    import app as mock_llm

    skitrak_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fake_skitrak.app),
        base_url="http://skitrak.test",
        timeout=httpx.Timeout(2.0),
    )
    llm_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mock_llm.app),
        base_url="http://llm.test",
        timeout=httpx.Timeout(6.0),
    )
    monkeypatch.setattr(tools, "_client", skitrak_client)
    monkeypatch.setattr(llm, "_client", llm_client)

    # fast and deterministic: the tests are about control flow, not about generation time
    mock_llm.knobs.base_latency_ms = 1
    mock_llm.knobs.latency_jitter_ms = 0
    mock_llm.knobs.tail_rate = 0.0
    mock_llm.knobs.error_rate = 0.0
    mock_llm.knobs.rate_limit_rate = 0.0
    fake_skitrak.faults.update({"failRate": 0.0, "latencyMs": 0, "down": False, "status": 503})
    llm.breaker._state = "closed"
    llm.breaker._consecutive_failures = 0

    yield {"mock_llm": mock_llm, "fake_skitrak": fake_skitrak}
