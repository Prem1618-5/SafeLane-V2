"""A cheap worker does the work; a stronger advisor is asked only when that pays for itself.

The advisor is called when the worker's answer is unusable twice, or when the worker says it is
unsure. It sees the same small context plus the worker's draft, never the worker's history, so a
second opinion costs one short request. Identical questions are answered from a cache for free.

The budget is checked before every call, using the largest answer allowed. A CLI that ignores the
answer limit can overshoot once, by that one answer; the next call is then refused.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from safelane.ai.context import fence
from safelane.ai.providers import Provider, ProviderError, Reply, estimate_tokens


class BudgetExceeded(RuntimeError):
    """Stopping here is a result ("not analysed"), not a pass."""


@dataclass
class Budget:
    max_tokens: int = 200_000  # input + output, all calls together
    max_calls: int = 20
    max_advisor_calls: int = 2
    max_usd: float | None = None
    tokens: int = 0
    calls: int = 0
    advisor_calls: int = 0
    usd: float = 0.0
    unpriced_calls: int = 0  # calls whose cost is unknown; `usd` leaves them out

    def check(self, tokens_needed: int, advisor: bool = False) -> None:
        if self.calls >= self.max_calls:
            raise BudgetExceeded(f"Call limit reached ({self.max_calls}).")
        if advisor and self.advisor_calls >= self.max_advisor_calls:
            raise BudgetExceeded(f"Advisor call limit reached ({self.max_advisor_calls}).")
        if self.tokens + tokens_needed > self.max_tokens:
            raise BudgetExceeded(f"Token limit reached ({self.tokens:,} of {self.max_tokens:,} used).")
        if self.max_usd is not None and self.unpriced_calls:
            raise BudgetExceeded("A cost limit is set, but the cost of an earlier call is unknown.")
        if self.max_usd is not None and self.usd >= self.max_usd:
            raise BudgetExceeded(f"Cost limit reached (${self.usd:.2f}).")

    def start(self, advisor: bool) -> None:
        self.calls += 1
        self.advisor_calls += advisor

    def record(self, reply: Reply) -> None:
        self.tokens += reply.input_tokens + reply.output_tokens
        if reply.cost_usd is None:
            self.unpriced_calls += 1
        else:
            self.usd += reply.cost_usd


class Answer(BaseModel):
    """Base for every structured answer."""
    unsure: bool = False  # the worker sets this to ask for the advisor

    def merge(self, draft: "Answer") -> "Answer":
        """Combine the advisor's answer (self) with the worker's draft."""
        return self


A = TypeVar("A", bound=Answer)


@dataclass
class Team:
    worker: Provider
    advisor: Provider | None = None
    budget: Budget = field(default_factory=Budget)
    state_dir: Path | None = None  # cache and audit log; None keeps both off
    max_output_tokens: int = 8_000

    def ask(self, purpose: str, instructions: str, context: str, answer: type[A]) -> A:
        """Get a validated answer, or raise ProviderError / BudgetExceeded."""
        system = (f"{instructions}\n\nReply with one JSON object and nothing else, matching this JSON Schema. "
                  f"Set \"unsure\" to true if the context is not enough to answer well.\n"
                  f"{json.dumps(answer.model_json_schema(), sort_keys=True, separators=(',', ':'))}")
        draft, problem, prompt = None, "", context
        for _ in range(2):
            text = self._call("worker", self.worker, purpose, system, prompt)
            try:
                draft = answer.model_validate_json(_json_part(text))
                break
            except ValidationError as e:
                problem = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:5])
                prompt = f"{context}\n\nYour previous answer was not valid: {problem}. Answer again."
        if draft and not draft.unsure:
            return draft
        if self.advisor is None:
            if draft:
                return draft  # still marked unsure; the caller decides what that is worth
            raise ProviderError(f"The model gave no valid answer: {problem}")
        note = f"A junior reviewer was unsure. Their draft follows. {fence(draft.model_dump_json())}" if draft else \
            "A junior reviewer failed to give a valid answer."
        try:
            text = self._call("advisor", self.advisor, purpose, system, f"{context}\n\n{note}")
            final = answer.model_validate_json(_json_part(text))
            return final.merge(draft) if draft else final
        except (ValidationError, ProviderError, BudgetExceeded):
            if draft:
                return draft
            raise

    def _call(self, role: str, provider: Provider, purpose: str, system: str, prompt: str) -> str:
        key = hashlib.sha256("\0".join([provider.name, provider.model, system, _unfenced(prompt)]).encode()).hexdigest()
        cached = self.state_dir and self.state_dir / "cache" / f"{key}.json"
        if cached and cached.is_file():
            self._log(role, provider, purpose, key, "cached")
            return json.loads(cached.read_text())["text"]
        self.budget.check(estimate_tokens(system + prompt) + self.max_output_tokens, role == "advisor")
        self.budget.start(role == "advisor")
        start = time.monotonic()
        try:
            reply = provider.ask(system, prompt, self.max_output_tokens)
        except ProviderError as e:
            # A failed call may still have been billed: count it at the estimate.
            self.budget.record(Reply("", estimate_tokens(system + prompt), 0, None, provider.model))
            self._log(role, provider, purpose, key, f"failed: {e}")
            raise
        self.budget.record(reply)
        self._log(role, provider, purpose, key, "ok", reply, time.monotonic() - start)
        if cached:
            cached.parent.mkdir(parents=True, exist_ok=True)
            cached.write_text(json.dumps({"text": reply.text}))
        return reply.text

    def _log(self, role, provider, purpose, key, status, reply: Reply | None = None, seconds: float = 0) -> None:
        """Append-only audit trail. It records what was asked by hash, never the code itself."""
        if not self.state_dir:
            return
        entry = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "role": role, "provider": provider.name,
                 "model": provider.model, "purpose": purpose, "request": key, "status": status}
        if reply:
            entry |= {k: v for k, v in asdict(reply).items() if k != "text"} | {"seconds": round(seconds, 2)}
        self.state_dir.mkdir(parents=True, exist_ok=True)
        with open(self.state_dir / "audit.jsonl", "a") as f:
            f.write(json.dumps(entry) + "\n")


def _json_part(text: str) -> str:
    """Models often wrap JSON in a code fence or a sentence."""
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if start != -1 < end else text


def _unfenced(prompt: str) -> str:
    """The context fence is random per request; drop it from the cache key."""
    return re.sub(r"DATA-[0-9a-f]{16}", "DATA", prompt)
