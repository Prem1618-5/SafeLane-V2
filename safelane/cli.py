"""safelane: check a change before it leaves your machine or coding session."""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from dataclasses import asdict
from pathlib import Path

from safelane.ai.config import config_path, load_team
from safelane.ai.providers import ProviderError
from safelane.core import sandbox
from safelane.core.check import check
from safelane.core.workspace import hooks_dir

HOOK_MARK = "# installed by safelane"


def _check(args) -> int:
    team = None
    try:
        team = load_team() if args.ai else None
        result = check(Path(args.path), args.base, team)
    except (RuntimeError, OSError) as e:
        print(f"Could not analyse: {e}", file=sys.stderr)
        return 2
    if args.json:
        out = {"verdict": result.verdict, "base": result.base, "files": result.files,
               "findings": [f.model_dump() for f in result.findings], "leads": [x.model_dump() for x in result.leads],
               "not_analysed": result.not_analysed, "usage": asdict(team.budget) if team else None}
        print(json.dumps(out, indent=2))
        return result.exit_code
    print(f"SafeLane: {result.verdict.upper()}  ({len(result.files)} changed files since {result.base})")
    for f in result.findings:
        print(f"  {f.severity:8} {f.file}  {f.evidence}")
    for x in result.leads:
        print(f"  lead     {x.file}:{x.line}  {x.kind.replace('_', ' ')}, unproven: {x.why}")
    for reason in result.not_analysed:
        print(f"  not analysed: {reason}")
    if team:
        b = team.budget
        cost = f"${b.usd:.4f}" + (f" + {b.unpriced_calls} calls of unknown cost" if b.unpriced_calls else "")
        print(f"  AI: {b.calls} calls ({b.advisor_calls} advisor), {b.tokens:,} of {b.max_tokens:,} tokens, {cost}")
    print("  Checked: risky text in added lines" + (", AI review for leads" if team else "") + ". No attacks were run.")
    return result.exit_code


def _doctor(args) -> int:
    ok = True
    try:
        print(f"sandbox  ready   gVisor: {', '.join(sorted(sandbox.self_test()))}")
    except (sandbox.SandboxUnavailable, OSError) as e:
        ok = False
        print(f"sandbox  missing {e}")
        if sys.platform != "linux":
            print("                 gVisor needs Linux: use WSL2 on Windows or a Linux VM (e.g. Lima) on macOS.")
    try:
        team = load_team()
        for role, p in (("worker", team.worker), ("advisor", team.advisor)):
            print(f"{role:8} {'ready   ' + p.name + ': ' + p.model if p else 'none    (optional)'}")
        print(f"budget           {team.budget.max_tokens:,} tokens, {team.budget.max_calls} calls, "
              f"{team.budget.max_advisor_calls} advisor calls per run")
    except ProviderError as e:
        print(f"model    missing {e}\n                 `safelane check` works without one.")
    print(f"config           {config_path()}")
    return 0 if ok else 1


def _install_hook(args) -> int:
    try:
        hook = hooks_dir(Path(args.path)) / "pre-push"
    except RuntimeError as e:
        print(e, file=sys.stderr)
        return 2
    if hook.exists() and HOOK_MARK not in hook.read_text(errors="replace"):
        print(f"{hook} already exists and is not ours. Add this line to it yourself:\n  safelane check || exit 1", file=sys.stderr)
        return 1
    hook.parent.mkdir(parents=True, exist_ok=True)
    # -P keeps the repository off the import path, so it cannot supply its own "safelane" module.
    hook.write_text(f"#!/bin/sh\n{HOOK_MARK}\nexec {shlex.quote(sys.executable)} -P -m safelane check{' --ai' if args.ai else ''}\n")
    hook.chmod(0o755)
    print(f"Installed {hook}. Every `git push` is now checked first, whichever agent or person runs it.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="safelane", description=__doc__)
    commands = parser.add_subparsers(required=True)
    c = commands.add_parser("check", help="check this change (exit 0 nothing found, 1 blocked, 2 could not analyse)")
    c.add_argument("path", nargs="?", default=".")
    c.add_argument("--base", help="branch the change will merge into (default: detected)")
    c.add_argument("--ai", action="store_true", help="also ask your configured model for leads")
    c.add_argument("--json", action="store_true")
    c.set_defaults(run=_check)
    d = commands.add_parser("doctor", help="show what works on this machine")
    d.set_defaults(run=_doctor)
    h = commands.add_parser("install-hook", help="check every git push in this repository")
    h.add_argument("path", nargs="?", default=".")
    h.add_argument("--ai", action="store_true")
    h.set_defaults(run=_install_hook)
    args = parser.parse_args(argv)
    return args.run(args)
