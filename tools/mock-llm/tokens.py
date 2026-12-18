"""Token accounting for the mock.

The concierge counts tokens with exactly the same function (concierge/skitrak_concierge/tokens.py);
keeping the two identical is what makes the cost model in the report add up: the budget the agent
enforces before it sends a prompt is the number the mock bills it for.

The rule is the usual rough one, four characters to a token, with a floor of one token per
non-empty string. It is not a real BPE tokenizer and does not need to be: every number in the
report is relative (cost per 1K requests, before and after caching), so a constant factor would
cancel out. What matters is that both sides agree.
"""


def count(text: str) -> int:
    if not text:
        return 0
    return max(1, round(len(text) / 4))


def count_messages(messages) -> int:
    """Prompt tokens for a chat request: every message's content plus a small per-message overhead
    for the role and the delimiters, the same way the OpenAI cookbook approximates it."""
    total = 0
    for m in messages:
        total += 4                                  # role + framing
        total += count(m.get("content") or "")
        for call in m.get("tool_calls") or []:
            total += count(call.get("function", {}).get("name", ""))
            total += count(call.get("function", {}).get("arguments", ""))
    return total + 2                                # priming for the reply
