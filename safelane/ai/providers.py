"""One small interface over every way to reach a model.

- openai:    any OpenAI-compatible server: Ollama, LM Studio, vLLM, OpenRouter, Groq, Gemini...
- anthropic: the Claude API through its official SDK (`pip install 'safelane[anthropic]'`).
- command:   an agent CLI already signed in to the user's own account (Claude Code, Codex,
             Gemini, ...). The prompt goes in on stdin and the answer comes back on stdout.

Models only ever return text here: no provider is given tools, so text in a repository cannot
make a model run anything.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Protocol

import httpx


class ProviderError(RuntimeError):
    """The model gave no usable answer: unreachable, refused, or cut off."""


@dataclass(frozen=True)
class Reply:
    text: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None  # None means unknown, which is not the same as free
    model: str


class Provider(Protocol):
    name: str
    model: str

    def ask(self, system: str, prompt: str, max_output_tokens: int) -> Reply: ...


def estimate_tokens(text: str) -> int:
    """Deliberately high: code runs to 3-4 characters per token. Bytes, because one emoji or
    Chinese character is often a whole token or more."""
    return len(text.encode("utf-8", "replace")) // 3 + 1


class OpenAICompatible:
    name = "openai"

    def __init__(self, model: str, base_url: str, api_key_env: str | None = None,
                 transport: httpx.BaseTransport | None = None, timeout: float = 300):
        self.model, self.base_url = model, base_url.rstrip("/")
        self._key = os.environ.get(api_key_env, "") if api_key_env else ""
        if api_key_env and not self._key:
            raise ProviderError(f"{api_key_env} is not set.")
        self._client = httpx.Client(transport=transport, timeout=timeout)

    def ask(self, system: str, prompt: str, max_output_tokens: int) -> Reply:
        try:
            response = self._client.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self._key}"} if self._key else {},
                json={"model": self.model, "max_tokens": max_output_tokens,
                      "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]})
            if response.status_code != 200:
                raise ProviderError(f"{self.base_url} answered HTTP {response.status_code}.")
            body = response.json()
            choice = body["choices"][0]
            text = choice["message"]["content"] or ""
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
            raise ProviderError(f"{self.base_url}: {type(e).__name__}") from e
        if choice.get("finish_reason") == "length":
            raise ProviderError("The answer was cut off at the output limit.")
        usage = body.get("usage") or {}
        return Reply(text, usage.get("prompt_tokens") or estimate_tokens(system + prompt),
                     usage.get("completion_tokens") or estimate_tokens(text), None, self.model)


# USD per million tokens (input, output), list prices as of 2026-12-10.
CLAUDE_PRICES = {"claude-opus-5-6": (4.0, 20.0), "claude-sonnet-5-6": (2.0, 10.0), "claude-haiku-5-5": (0.1, 0.5)}


class Anthropic:
    name = "anthropic"

    def __init__(self, model: str, effort: str = "medium", client=None):
        if client is None:
            try:
                import anthropic
            except ImportError as e:
                raise ProviderError("Install the SDK with: pip install 'safelane[anthropic]'") from e
            client = anthropic.Anthropic()
        self.model, self.effort, self._client = model, effort, client

    def ask(self, system: str, prompt: str, max_output_tokens: int) -> Reply:
        import anthropic
        request = dict(model=self.model, max_tokens=max_output_tokens, system=system,
                       messages=[{"role": "user", "content": prompt}],
                       output_config={"effort": self.effort}, cache_control={"type": "ephemeral"})
        if "haiku" not in self.model:  # Haiku has no server-side fallback for refused requests
            request |= {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        try:
            message = self._client.beta.messages.create(**request)
        except anthropic.APIStatusError as e:
            raise ProviderError(f"Claude API answered HTTP {e.status_code}.") from e
        except anthropic.APIConnectionError as e:
            raise ProviderError("Could not reach the Claude API.") from e
        if message.stop_reason != "end_turn":
            raise ProviderError(f"The model stopped early ({message.stop_reason}).")
        u = message.usage
        fresh, read, written = u.input_tokens, u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0
        price = CLAUDE_PRICES.get(message.model)
        cost = price and ((fresh + 1.25 * written + 0.1 * read) * price[0] + u.output_tokens * price[1]) / 1e6
        text = "".join(b.text for b in message.content if b.type == "text")
        return Reply(text, fresh + read + written, u.output_tokens, cost, message.model)


# Claude Code with every tool, hook, MCP server and setting off: a plain question and answer.
CLAUDE_CODE = ["claude", "-p", "--model", "{model}", "--output-format", "json", "--tools", "", "--strict-mcp-config",
               "--setting-sources", "", "--disable-slash-commands", "--no-session-persistence",
               "--system-prompt", "{system}"]


class Command:
    """Run a signed-in agent CLI. `{model}` and `{system}` in argv are filled in; if argv has no
    `{system}`, the system text is put in front of the prompt."""
    name = "command"

    def __init__(self, model: str, argv: list[str] | None = None, timeout: float = 300):
        self.model, self.argv, self.timeout = model, argv or CLAUDE_CODE, timeout
        if not shutil.which(self.argv[0]):
            raise ProviderError(f"{self.argv[0]} is not installed.")

    def ask(self, system: str, prompt: str, max_output_tokens: int) -> Reply:
        argv = [a.replace("{model}", self.model).replace("{system}", system) for a in self.argv]
        if "{system}" not in "".join(self.argv):
            prompt = f"{system}\n\n{prompt}"
        # An empty folder: agent CLIs load instructions from wherever they start, and the
        # project being checked must not get to supply any.
        with tempfile.TemporaryDirectory(prefix="safelane-ai-") as empty:
            try:
                done = subprocess.run(argv, input=prompt, cwd=empty, capture_output=True, text=True, timeout=self.timeout,
                                      # Claude Code honours this; other CLIs have no common way to cap an answer.
                                      env={**os.environ, "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_output_tokens)})
            except subprocess.TimeoutExpired as e:
                raise ProviderError(f"{argv[0]} took longer than {self.timeout:.0f} s.") from e
        if done.returncode:
            raise ProviderError(f"{argv[0]} exited with code {done.returncode}.")
        try:
            body = json.loads(done.stdout)
        except ValueError:
            body = None
        if not isinstance(body, dict) or body.get("type") != "result":  # a CLI that prints plain text
            return Reply(done.stdout, estimate_tokens(system + prompt), estimate_tokens(done.stdout), None, self.model)
        if body.get("is_error") or body.get("stop_reason") not in (None, "end_turn"):
            raise ProviderError(f"The model stopped early ({body.get('stop_reason') or body.get('subtype')}).")
        u = body.get("usage") or {}
        read = sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        return Reply(body.get("result") or "", read, u.get("output_tokens") or 0, body.get("total_cost_usd"), self.model)
