# SafeLane v3

SafeLane checks code changes before they ship, whether a person or a coding agent wrote them.
It runs inside your coding session (Claude Code, Antigravity, Codex, or any tool that uses git),
on your laptop or in a cloud session.

> **Status: in development.** See [what works today](#what-works-today). SafeLane never calls
> code "safe". It tells you what it checked, what it found, and what it could not check.

## See it work in a minute

Install SafeLane and gVisor as shown below, then run `safelane demo`. It takes a real bug that SafeLane v2 shipped,
proves it, fixes it, remembers it, and catches it when a later change brings it back and edits the test to hide it.
No account or API key is needed.

## Quick start

You need Python 3.12+ and git.

```bash
git clone -b v3 https://github.com/Prem1618-5/SafeLane-V2.git
pip install ./SafeLane-V2

cd your-project
safelane check            # check everything since you left the main branch
safelane check --ai       # also ask your model where to look more closely
safelane test             # run the tests before and after your change, in a sandbox
safelane learn            # remember the tests that prove your fix
safelane install-hook     # check every `git push`, whoever or whatever runs it
safelane demo             # watch a real bug being proven, fixed and caught again
safelane doctor           # show what works on this machine
```

| Exit code | Meaning |
|---|---|
| 0 | Nothing blocking was found in the checks that ran. Read any warnings and leads it lists |
| 1 | Blocked: something critical was found |
| 2 | Could not analyse everything. This is never treated as a pass |

The hook checks the commits being pushed, not the files on disk, and also finds secrets that a later
commit removed. An agent can skip a git hook with `--no-verify`. The hook gives fast feedback; the required check
on GitHub is what will actually hold a merge.

## Did the change break or drop any tests?

`safelane test` works on Python repositories it has never seen. It reads what the project needs, installs it from
PyPI, and runs the project's own tests twice inside the sandbox: on the version you branched from, and on your change.

- It blocks when a test that used to pass now **fails, is skipped or is gone**. Coding agents sometimes reach green
  that way. If a removal is intended, a person can add `--accept-dropped`.
- Tests that already failed before are not blamed on the change.
- If the tests do not start, the result is "inconclusive", never a pass. With `--ai`, your model may suggest missing
  package names and dummy settings; it cannot run anything.

Limits: Python only. There is no network or database inside, so tests that need one fail both before and after. The
results are printed by the tested code, so this catches mistakes and shortcuts, not deliberate forgery. Passing tests
do not mean the change is secure.

## Fixed bugs stay fixed

When a change fixes a bug and adds a test for it, `safelane learn` checks that the test really **fails on the old code and
passes on the new**. If so, it remembers that exact version of the test in a `.safelane` folder. Commit it with the fix.

From then on, `safelane test` replays the remembered version on every change. Editing, weakening or deleting the test
does not help a change that brings the bug back. A change also cannot edit the memory it is judged by.

If an intended change no longer fits an old test, a person removes that entry from `.safelane/guards.json` and adds
`--accept-dropped`. Without that flag, removing an entry is itself blocked. The GitHub App does all of this by itself when a fix is merged.

## Choose your model

With no settings, `--ai` uses the first of these it finds: a signed-in Claude Code, then
`ANTHROPIC_API_KEY`, then a local Ollama. To choose, edit `~/.config/safelane/config.toml`:

```toml
[worker]                                  # does the work
provider = "openai"                       # any OpenAI-compatible server
model = "qwen3-coder"
base_url = "http://localhost:11434/v1"    # add api_key_env = "NAME_OF_VARIABLE" for hosted ones

[advisor]                                 # asked only when the worker is unsure
provider = "command"                      # a signed-in agent CLI; Claude Code by default
model = "opus"                            # for another CLI, add argv = ["tool", "--model", "{model}"]

[budget]                                  # hard limits for each run
max_tokens = 200000
max_calls = 20
max_advisor_calls = 2
```

`--ai` sends the full text of changed Python files to that model. With a custom `argv`, turn that
tool's own file and shell access off.

## The sandbox

Untrusted code runs only inside [gVisor](https://gvisor.dev), without Docker. It gets its own
kernel, no network, none of your files or secrets, and hard limits on time, memory and output. If
gVisor is missing, SafeLane refuses to run the code.

gVisor needs Linux (WSL2 on Windows, a Linux VM on macOS). On Debian or Ubuntu:

```bash
curl -fsSL https://gvisor.dev/archive.key | sudo gpg --dearmor -o /usr/share/keyrings/gvisor.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor.gpg] https://storage.googleapis.com/gvisor/releases release main" | sudo tee /etc/apt/sources.list.d/gvisor.list
sudo apt-get update && sudo apt-get install -y runsc
```

Ubuntu 23.10 and later stop ordinary users from creating sandboxes. If `safelane doctor` reports the sandbox as missing
there, allow it for gVisor only:

```bash
printf 'abi <abi/4.0>,\ninclude <tunables/global>\nprofile runsc /usr/bin/runsc flags=(unconfined) {\n  userns,\n}\n' | sudo tee /etc/apparmor.d/runsc
sudo systemctl reload apparmor
```

## What works today

| Part | State |
|---|---|
| `safelane check`, git hook, model choice, budgets, audit log | Works |
| `safelane test` and the sandbox | Works for Python |
| GitHub App, blocking check, dashboard | Built and tested against a simulated GitHub; not yet against the real one |
| `safelane learn` and regression memory | Works, for bugs that have a test |
| Attack tests that prove a bug, automatic fixes | Not built; see [the plan](Docs/V3.md) |
| Evals against Semgrep and a plain agent | Not built yet |

## GitHub App: a check that can block a merge

The App checks every pull request in the repositories you choose, and reports a pass or fail. It can read code and pull
requests and write checks, and nothing else. The App's own tokens last under an hour and are never stored. When you sign
in to the dashboard, your sign-in token is stored encrypted, and signing out deletes it.

You need a server with a public https address. For a try-out, a tunnel to your computer works, such as
`cloudflared tunnel --url http://localhost:8000`.

```bash
git clone -b v3 https://github.com/Prem1618-5/SafeLane-V2.git && cd SafeLane-V2
pip install -r requirements.txt && cp .env.example .env      # set ENCRYPTION_KEY and JWT_SECRET
(cd platform_app/frontend && npm ci && npm run build)
python -m platform_app.setup_github_app --url https://your-address   # creates the App, one click
uvicorn platform_app.server.app:app --env-file .env --port 8000
```

1. Install the App on a repository from the link the setup shows at the end.
2. Open a pull request. A **SafeLane** check appears on it. Pull requests that were already open are picked up within ten minutes.
3. To let it block merges, open the repository's Settings, then Rules, and require the status check `SafeLane` with your
   App as its source. Also require branches to be **up to date before merging**: a pass describes the change against the
   branch as it was. Until both are on, the check says the branch is not fully protected. Private repositories may need a paid GitHub plan
   for this.

**When the check fails**, a repository admin can press **Accept the risk** on GitHub. It applies to that commit only, and
their name is recorded. Set `REQUIRE_SECOND_PERSON=true` so nobody who pushed, opened or wrote the change can accept it.

**To also run each repository's tests**, set `RUN_REPO_TESTS=true` and `WORKER_IN_WEB=false`, and start a worker on a Linux machine with gVisor:
`python -m platform_app.run_worker`. It reads the same `.env` and must reach the same database.

With repository tests on, the App also **remembers fixed bugs**: the tests that prove a merged fix are replayed on every
later pull request. The dashboard lists them, and an admin can retire one.

Pull requests into other branches get a check named `SafeLane (branch)`. Merge queues are not supported yet.

## Development

```bash
scripts/ci.sh        # everything CI checks: tests, sandbox, dashboard build and the demo
```

There is one CI workflow. It runs on pull requests into `main`, not on every push, to save GitHub minutes.

Plan and decisions: [Docs/V3.md](Docs/V3.md). Concepts and interview questions: [LEARNING.md](LEARNING.md).
Other files in `Docs/` describe v2.
