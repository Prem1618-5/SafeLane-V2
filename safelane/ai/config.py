"""Choose models from the user's own settings, or from what is already available.

Settings live in the user's home, never in the repository being checked: a `command` provider
names a program to run, so reading it from a repository would let a pull request run code.

    # ~/.config/safelane/config.toml
    [worker]
    provider = "openai"                        # openai | anthropic | command
    model = "qwen3-coder"
    base_url = "http://localhost:11434/v1"

    [advisor]
    provider = "command"                       # uses your signed-in Claude Code by default
    model = "opus"

    [budget]
    max_tokens = 200000
"""
from __future__ import annotations

import os
import shutil
import tomllib
from pathlib import Path

import httpx

from safelane.ai.providers import Anthropic, Command, OpenAICompatible, Provider, ProviderError
from safelane.ai.team import Budget, Team

OLLAMA = "http://localhost:11434/v1"
KINDS = {"openai": OpenAICompatible, "anthropic": Anthropic, "command": Command}


def _home(variable: str, default: str) -> Path:
    return Path(os.environ.get(variable) or Path.home() / default) / "safelane"


def config_path() -> Path:
    return _home("XDG_CONFIG_HOME", ".config") / "config.toml"


def state_dir() -> Path:
    return _home("XDG_STATE_HOME", ".local/state")


def _build(section: dict) -> Provider:
    settings = dict(section)
    kind = settings.pop("provider", None)
    if kind not in KINDS:
        raise ProviderError(f"provider must be one of {', '.join(KINDS)}, not {kind!r}.")
    try:
        return KINDS[kind](**settings)
    except TypeError as e:
        raise ProviderError(f"Bad {kind} settings: {e}") from e


def _detect() -> tuple[dict, dict | None]:
    if shutil.which("claude"):
        return {"provider": "command", "model": "sonnet"}, {"provider": "command", "model": "opus"}
    if os.environ.get("ANTHROPIC_API_KEY"):
        return ({"provider": "anthropic", "model": "claude-sonnet-5-6"}, {"provider": "anthropic", "model": "claude-opus-5-6"})
    try:
        models = httpx.get(f"{OLLAMA}/models", timeout=1).json()["data"]
        return {"provider": "openai", "model": models[0]["id"], "base_url": OLLAMA}, None
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        raise ProviderError(f"No model found. Sign in to an agent CLI, start Ollama, set an API key, or edit {config_path()}.")


def load_team() -> Team:
    path = config_path()
    settings = {}
    if path.is_file():
        try:
            settings = tomllib.loads(path.read_text())
        except tomllib.TOMLDecodeError as e:
            raise ProviderError(f"{path} is not valid TOML: {e}") from e
    if "worker" in settings:
        worker, advisor = settings["worker"], settings.get("advisor")
    else:
        worker, advisor = _detect()
    try:
        budget = Budget(**settings.get("budget", {}))
    except TypeError as e:
        raise ProviderError(f"Bad [budget] settings: {e}") from e
    return Team(_build(worker), _build(advisor) if advisor else None, budget, state_dir())
