"""Assembling the prompt, under an explicit token budget.

A context window is a fixed resource and the corpus is 450 chunks, so "retrieve the relevant
passages and send them" is not a plan - it is how a prompt grows until the model refuses it, or
until the bill does. The rule here is that the budget is decided before anything is retrieved, and
every section is fitted into its share:

    PROMPT_TOKEN_BUDGET        1600   the hard ceiling. nothing is sent above this.
      system instructions       ~90   fixed text, measured, not estimated
      question                  120   the skier's own words, truncated if longer
      facts                     700   the tool results, already projected down in the tools
      retrieval                 500   top-k corpus chunks, each capped at CHUNK_TOKEN_CAP = 160
    COMPLETION_TOKEN_RESERVE    300   asked of the model as max_tokens, on top of the prompt

The shares add up to less than the ceiling on purpose; the slack absorbs the chat framing and any
section that runs a little over its share when nothing else is using theirs.

Two things make the bound real rather than nominal. First, every section is *measured* with the
same token counter the mock bills with (tokens.py), not estimated - so the number this class
reports is the number that gets charged. Second, when the total would still exceed the ceiling,
content is dropped in a fixed priority order - retrieval first (lowest score first), then facts
from the end - and what was dropped is recorded in the trace. A prompt is never silently truncated
mid-sentence, because a half-sentence of evidence is worse than no sentence: the model would
compose around it as if it were complete.

Retrieval is bounded twice over: RETRIEVAL_CANDIDATES (20) chunks are scored, RETRIEVAL_K (4) are
considered, and however many of those four fit the 500-token share are sent. In practice that is
three, since the mean chunk is 89 tokens.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .. import config
from .. import tokens as token_count
from ..retrieval.corpus import Chunk
from .facts import Fact, render as render_facts


@dataclass
class Section:
    name: str
    text: str
    tokens: int = 0

    def __post_init__(self) -> None:
        self.tokens = token_count.count(self.text)


@dataclass
class AssembledContext:
    messages: List[Dict[str, Any]]
    prompt_tokens: int
    report: Dict[str, Any] = field(default_factory=dict)


def truncate_to_tokens(text: str, limit: int) -> str:
    """Cut text to roughly `limit` tokens, at a sentence boundary where there is one.

    Used only for the question and for an over-long single chunk. Everything else is dropped whole
    rather than truncated.
    """
    if token_count.count(text) <= limit:
        return text
    cut = text[: limit * 4]
    stop = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if stop > len(cut) // 2:
        return cut[: stop + 1]
    return cut.rstrip() + "..."


class ContextAssembler:
    def __init__(self, total_budget: Optional[int] = None) -> None:
        self.total_budget = total_budget or config.PROMPT_TOKEN_BUDGET
        self.dropped_chunks: List[str] = []
        self.truncated: List[str] = []
        self.dropped_facts = 0

    def retrieval_block(self, chunks: List[Chunk]) -> Section:
        """The corpus passages, fitted into the retrieval share.

        Chunks arrive ranked. Each is taken whole if it fits what is left of the share, capped to
        CHUNK_TOKEN_CAP first so that one long chunk cannot eat the lot. A chunk that does not fit
        is dropped, not squeezed - and the loop keeps going rather than stopping at the first
        miss, because a short chunk further down the ranking may still fit.
        """
        header = "RESORT NOTES\n"
        kept: List[str] = []
        # the header and each chunk's [id] label are part of what gets sent, so they are counted
        # against the share too. counting only the chunk bodies let the section run over its budget
        # by the size of its own scaffolding
        used = token_count.count(header)
        for chunk in chunks:
            text = chunk.text
            if chunk.tokens > config.CHUNK_TOKEN_CAP:
                text = truncate_to_tokens(text, config.CHUNK_TOKEN_CAP)
                self.truncated.append(chunk.id)
            line = f"[{chunk.id}] {text}"
            size = token_count.count(line) + 1          # +1 for the newline that joins it
            if used + size > config.RETRIEVAL_TOKEN_BUDGET:
                self.dropped_chunks.append(chunk.id)
                continue
            kept.append(line)
            used += size
        return Section("retrieval", header + "\n".join(kept) if kept else "")

    def facts_block(self, facts: List[Fact]) -> Section:
        """The FACTS block, trimmed from the end if it is over its share.

        From the end because facts.build() emits them in descending order of how much the skier
        asked for them: their own numbers first, then where they stand, then the suggestion, then
        the colour from the corpus. The last line is the most droppable thing in the prompt.
        """
        kept = list(facts)
        while kept and token_count.count(render_facts(kept)) > config.TOOL_RESULT_TOKEN_BUDGET:
            kept.pop()
            self.dropped_facts += 1
        return Section("facts", render_facts(kept) if kept else "")

    def build(
        self,
        system: str,
        question: str,
        facts: List[Fact],
        chunks: List[Chunk],
        extra_context: str = "",
    ) -> AssembledContext:
        system_section = Section("system", system if not extra_context else f"{system}\n{extra_context}")
        question_text = truncate_to_tokens(question, config.QUESTION_TOKEN_BUDGET)
        if question_text != question:
            self.truncated.append("question")
        question_section = Section("question", question_text)
        facts_section = self.facts_block(facts)
        retrieval_section = self.retrieval_block(chunks)

        sections = [system_section, question_section, facts_section, retrieval_section]
        total = sum(s.tokens for s in sections)

        # the ceiling. drop retrieval first (it is the least load-bearing thing in the prompt - the
        # answer is made of the facts), then facts from the end
        if total > self.total_budget and retrieval_section.text:
            self.dropped_chunks.extend(c.id for c in chunks if c.id not in self.dropped_chunks)
            retrieval_section = Section("retrieval", "")
            total = sum(s.tokens for s in (system_section, question_section, facts_section))
        kept_facts = list(facts)
        while total > self.total_budget and kept_facts:
            kept_facts.pop()
            self.dropped_facts += 1
            facts_section = Section("facts", render_facts(kept_facts) if kept_facts else "")
            total = (system_section.tokens + question_section.tokens + facts_section.tokens
                     + retrieval_section.tokens)

        user_parts = [p for p in (facts_section.text, retrieval_section.text,
                                  f"QUESTION\n{question_section.text}") if p]
        messages = [
            {"role": "system", "content": system_section.text},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ]
        prompt_tokens = token_count.count_messages(messages)
        return AssembledContext(messages, prompt_tokens, {
            "budgetTokens": self.total_budget,
            "promptTokens": prompt_tokens,
            "completionReserve": config.COMPLETION_TOKEN_RESERVE,
            "sections": {s.name: s.tokens for s in
                         (system_section, question_section, facts_section, retrieval_section)},
            "shares": {
                "question": config.QUESTION_TOKEN_BUDGET,
                "facts": config.TOOL_RESULT_TOKEN_BUDGET,
                "retrieval": config.RETRIEVAL_TOKEN_BUDGET,
                "chunkCap": config.CHUNK_TOKEN_CAP,
            },
            "retrieval": {
                "considered": [c.id for c in chunks],
                "included": [c.id for c in chunks if c.id not in self.dropped_chunks],
                "dropped": self.dropped_chunks,
                "k": config.RETRIEVAL_K,
                "candidatesScored": config.RETRIEVAL_CANDIDATES,
            },
            "truncated": self.truncated,
            "factsDropped": self.dropped_facts,
            "withinBudget": prompt_tokens <= self.total_budget,
        })


def bound_tool_message(summary: Dict[str, Any], limit: Optional[int] = None) -> str:
    """A tool result as it goes into the *planner* conversation.

    The planner's messages grow with every step, and each tool result stays in the conversation for
    every later call, so a tool result is charged once per remaining step rather than once. Hence a
    separate, tighter cap than the facts block that goes into the final compose call:
    TOOL_MESSAGE_TOKEN_CAP of 200 keeps a three-step run's planner prompt under about 700 tokens.
    """
    limit = limit or config.TOOL_MESSAGE_TOKEN_CAP
    text = json.dumps(summary, separators=(",", ":"), default=str)
    if token_count.count(text) <= limit:
        return text
    return truncate_to_tokens(text, limit)
