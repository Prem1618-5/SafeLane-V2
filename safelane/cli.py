"""safelane: check a change before it leaves your machine or coding session."""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from dataclasses import asdict
from pathlib import Path

from safelane import demo
from safelane.ai.config import config_path, load_team, state_dir
from safelane.ai.providers import ProviderError
from safelane.core import memory, sandbox
from safelane.core.check import CheckResult, check, check_push, root
from safelane.core.testrun import compare
from safelane.core.workspace import git, hooks_dir

HOOK_MARK = "# installed by safelane"


def _check(args) -> int:
    team = None
    try:
        team = load_team() if args.ai else None
        if args.pre_push:
            results = check_push(Path(args.path), args.pre_push, sys.stdin.read(), team)
        else:
            results = [check(Path(args.path), args.base, team)]
    except (RuntimeError, OSError, ValueError) as e:
        print(f"Could not analyse: {e}", file=sys.stderr)
        return 2
    code = max((r.exit_code for r in results), key=(0, 2, 1).index, default=0)  # blocked outranks inconclusive
    if args.json:
        print(json.dumps({"exit_code": code, "usage": asdict(team.budget) if team else None, "results": [
            {"verdict": r.verdict, "base": r.base, "files": r.files, "findings": [f.model_dump() for f in r.findings],
             "leads": [x.model_dump() for x in r.leads], "not_analysed": r.not_analysed, "ai_reviewed": r.ai_reviewed}
            for r in results]}, indent=2))
        return code
    for r in results:
        _show(r, team)
    if team:
        b = team.budget
        cost = f"${b.usd:.4f}" + (f" + {b.unpriced_calls} calls of unknown cost" if b.unpriced_calls else "")
        print(f"  AI: {b.calls} calls ({b.advisor_calls} advisor), {b.tokens:,} of {b.max_tokens:,} tokens, {cost}")
    return code


def _safe(text: str) -> str:
    """File names and model text must not be able to move the cursor or repaint the verdict."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _show(r: CheckResult, team) -> None:
    print(f"SafeLane: {r.verdict.upper()}  ({len(r.files)} changed files since {r.base})")
    for f in r.findings:
        print(_safe(f"  {f.severity:8} {f.file}  {f.evidence}"))
    for x in r.leads:
        print(_safe(f"  lead     {x.file}:{x.line}  {x.kind.replace('_', ' ')}, unproven: {x.why}"))
    for reason in r.not_analysed:
        print(_safe(f"  not analysed: {reason}"))
    reviewed = f", AI review of {r.ai_reviewed} files" if team else ""
    print(f"  Checked: risky text in added lines{reviewed}. No attacks were run.")


def _test(args) -> int:
    team = None
    try:
        team = load_team() if args.ai else None
        r = compare(Path(args.path), state_dir(), args.base, team, args.accept_dropped)
    except (RuntimeError, OSError, ValueError) as e:  # includes SandboxUnavailable
        print(f"Could not analyse: {e}", file=sys.stderr)
        return 2
    m = r.replay
    if args.json:
        print(json.dumps({"verdict": r.verdict, "exit_code": r.exit_code, "base": r.base, "broken": r.broken, "dropped": r.dropped,
                          "flaky": sorted(r.flaky), "not_analysed": r.not_analysed, "notes": r.after.notes,
                          "passed_before": len(r.before.passed), "passed_after": len(r.after.passed), "remembered": m.checked,
                          **{name: [g.test for g in getattr(m, name)] for name in ("returned", "unclear", "forgotten", "stale")}}, indent=2))
        return r.exit_code
    print(f"SafeLane tests: {r.verdict.upper()}  (compared with {r.base})")
    print(f"  passed {len(r.before.passed)} -> {len(r.after.passed)}, failed {len(r.before.failed)} -> {len(r.after.failed)}")
    for label, guards in (("came back", m.returned), ("forgotten", m.forgotten), ("outdated", m.stale)):
        for g in guards[:20]:
            print(_safe(f"  {label:9} {g.test}" + (f"  (remembered from: {g.note})" if g.note else "")))
    for label, names in (("broken", r.broken), ("dropped", r.dropped), ("flaky", sorted(r.flaky))):
        for name in names[:20]:
            print(_safe(f"  {label:9} {name}"))
        if len(names) > 20:
            print(f"  {label:9} ... and {len(names) - 20} more")
    for reason in [f"not analysed: {x}" for x in r.not_analysed] + [f"note: {x}" for x in r.after.notes]:
        print(_safe(f"  {reason}"))
    if m.checked:
        print(f"  Checked {m.checked} remembered tests against this change.")
    print("  Ran the repository's own tests in the sandbox. Passing tests do not mean the change is secure.")
    return r.exit_code


def _learn(args) -> int:
    try:
        repo = root(Path(args.path))
        r = compare(repo, state_dir(), args.base, learn=True)
        if r.exit_code:
            print("Nothing was remembered: run `safelane test` and resolve what it reports first.", file=sys.stderr)
            return r.exit_code
        if not r.learned:
            print("Nothing to remember: no changed test fails on the old code and passes on the new.")
            return 0
        note = args.note or git(repo, "log", "-1", "--format=%s").strip()
        added = memory.write_store(repo, r.learned, _safe(note)[:200])
    except (RuntimeError, OSError, ValueError) as e:
        print(f"Could not learn: {e}", file=sys.stderr)
        return 2
    for g in r.learned:
        print(_safe(f"  proves the fix: {g.test}"))
    if r.learned_more:
        print(f"  and {r.learned_more} more that were left out; one change can add {memory.MAX_LEARNED}")
    if any(git(repo, "check-ignore", "--no-index", "-z", "--stdin", ok=(0, 1), stdin="\0".join(
            str(p.relative_to(repo)) for p in (repo / memory.FOLDER).rglob("*")))):
        print(f"Your .gitignore hides parts of {memory.FOLDER}. Add a line with !{memory.FOLDER}/** to it, or the memory will be damaged.", file=sys.stderr)
    print(f"Remembered {added} new. Commit the {memory.FOLDER} folder to keep them for everyone.")
    return 0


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
        print(f"{hook} already exists and is not ours. Add this line to it yourself:\n  safelane check --pre-push \"$1\" || exit 1", file=sys.stderr)
        return 1
    hook.parent.mkdir(parents=True, exist_ok=True)
    # -P keeps the repository off the import path, so it cannot supply its own "safelane" module.
    hook.write_text(f"#!/bin/sh\n{HOOK_MARK}\nexec {shlex.quote(sys.executable)} -P -m safelane check --pre-push \"$1\"{' --ai' if args.ai else ''}\n")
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
    c.add_argument("--pre-push", metavar="REMOTE", help="check the refs git gives a pre-push hook on stdin")
    c.set_defaults(run=_check)
    t = commands.add_parser("test", help="run the repo's tests before and after this change, in the sandbox")
    t.add_argument("path", nargs="?", default=".")
    t.add_argument("--base", help="branch the change will merge into (default: detected)")
    t.add_argument("--ai", action="store_true", help="let your model suggest missing packages if the tests do not start")
    t.add_argument("--json", action="store_true")
    t.add_argument("--accept-dropped", action="store_true", help="the listed tests were removed or skipped on purpose")
    t.set_defaults(run=_test)
    n = commands.add_parser("learn", help="remember the tests that prove this change fixed something")
    n.add_argument("path", nargs="?", default=".")
    n.add_argument("--base", help="branch the change will merge into (default: detected)")
    n.add_argument("--note", help="what was fixed (default: the last commit's subject)")
    n.set_defaults(run=_learn)
    m = commands.add_parser("demo", help="see a real bug proven, fixed, remembered and caught (about a minute, no key needed)")
    m.add_argument("--ai", action="store_true", help="also let your model look for the bug first")
    m.set_defaults(run=lambda args: demo.main(state_dir(), load_team() if args.ai else None))
    d = commands.add_parser("doctor", help="show what works on this machine")
    d.set_defaults(run=_doctor)
    h = commands.add_parser("install-hook", help="check every git push in this repository")
    h.add_argument("path", nargs="?", default=".")
    h.add_argument("--ai", action="store_true")
    h.set_defaults(run=_install_hook)
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except Exception as e:  # Python would exit with 1, which here means "blocked"
        print(f"Could not analyse: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
