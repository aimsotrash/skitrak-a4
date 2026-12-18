"""What goes on the wire to the model, and what we read back.

The measurements in the report were taken against tools/mock-llm, which is the only way to make
tail latency, 429s and a dead model reproducible on a laptop. The risk that creates is a client
that has quietly grown compatible with *the mock* rather than with a real provider - at which point
the resilience results describe a protocol nobody else speaks.

So this pins the shape to the OpenAI chat-completions contract that real providers implement:
request fields, auth header, path, and the response fields we read. If someone changes the mock and
the client together, these fail. Swapping in a real endpoint is then LLM_BASE_URL plus LLM_API_KEY,
with no code change - which is what makes "we measured against a mock" a statement about the
measurement rather than about the implementation.
"""

import httpx
import pytest

from skitrak_concierge import config, llm


def _capturing_client(captured, body=None, status=200, headers=None):
    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(status, json=body if body is not None else {
            "id": "chatcmpl-x", "object": "chat.completion", "model": "gpt-4o-mini",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }, headers=headers)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler),
                             base_url="https://api.example.com/v1".rsplit("/v1", 1)[0],
                             headers={"Authorization": "Bearer sk-test"})


@pytest.mark.asyncio
async def test_the_request_is_an_openai_chat_completions_call(monkeypatch):
    captured = {}
    monkeypatch.setattr(llm, "_client", _capturing_client(captured))
    llm.breaker._state, llm.breaker._consecutive_failures = "closed", 0

    await llm.chat(
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"type": "function",
                "function": {"name": "get_skier_stats", "parameters": {"type": "object"}}}],
        max_tokens=128,
    )

    request = captured["request"]
    assert request.url.path.endswith("/v1/chat/completions")
    assert request.method == "POST"
    assert request.headers["Authorization"].startswith("Bearer ")

    import json
    body = json.loads(request.content)
    assert set(body) == {"model", "messages", "max_tokens", "tools", "tool_choice"}
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["tool_choice"] == "auto"
    # the tool schema is the provider-defined envelope, not a shape of our own invention
    assert body["tools"][0]["type"] == "function"
    assert "name" in body["tools"][0]["function"]


@pytest.mark.asyncio
async def test_usage_and_tool_calls_are_read_from_the_standard_fields(monkeypatch):
    captured = {}
    monkeypatch.setattr(llm, "_client", _capturing_client(captured, body={
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "get_skier_stats",
                                         "arguments": '{"skierID": 42}'}}]}}],
        "usage": {"prompt_tokens": 640, "completion_tokens": 24},
    }))
    llm.breaker._state, llm.breaker._consecutive_failures = "closed", 0

    completion = await llm.chat(messages=[{"role": "user", "content": "hi"}])

    assert completion.finish_reason == "tool_calls"
    assert completion.tool_calls[0]["function"]["name"] == "get_skier_stats"
    # the cost model in the report is computed from these two numbers, so they are part of the
    # contract rather than diagnostics
    assert (completion.prompt_tokens, completion.completion_tokens) == (640, 24)
    assert completion.cost_usd == pytest.approx(
        640 / 1000 * config.PRICE_PROMPT_PER_1K + 24 / 1000 * config.PRICE_COMPLETION_PER_1K)


@pytest.mark.asyncio
async def test_a_providers_rate_limit_is_read_from_the_standard_header(monkeypatch):
    """429 + Retry-After is the one piece of provider behaviour we cannot afford to guess at."""
    from skitrak_concierge.resilience import TransientError
    captured = {}
    monkeypatch.setattr(llm, "_client",
                        _capturing_client(captured, body={"error": {"message": "slow down"}},
                                          status=429, headers={"Retry-After": "2"}))
    monkeypatch.setattr(config, "LLM_RETRY_ATTEMPTS", 1)
    llm.breaker._state, llm.breaker._consecutive_failures = "closed", 0

    with pytest.raises(TransientError) as caught:
        await llm.chat(messages=[{"role": "user", "content": "hi"}])
    assert caught.value.status == 429
    assert caught.value.retry_after_ms == 2000
