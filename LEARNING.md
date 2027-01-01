# Learning notes

Each idea in 2-3 lines, then the questions an interviewer may ask.

## 1. Fail closed
If a check cannot run, the answer must be "I don't know", never "fine". v2 treated a diff it could not download as an
empty diff, and passed it.
- **In the code:** `decide()` in `safelane/fabric/verdict.py`, exit code 2 in `safelane/core/check.py`.
- **Q:** What happens if GitHub returns an error halfway? **A:** The result is "inconclusive", and the status is not a success.

## 2. Path traversal
The user controls part of a file path and uses `..` or an absolute path to leave the intended folder. The fix is to
resolve the final path first, then check it is still inside the folder.
- **In the code:** `serve_spa` in `platform_app/server/app.py`.
- **Q:** Why not just block `..`? **A:** Absolute paths, encoding and symlinks get around it. Checking the resolved result covers them all.

## 3. Broken access control
Being logged in is not the same as being allowed. v2 let any user connect any repository.
- **In the code:** `user_administers_repo` asks GitHub and treats every error as "no".
- **Q:** Authentication or authorisation? **A:** Authentication is who you are. Authorisation is what you may do.

## 4. Sandbox: why gVisor
A Docker container shares the host's kernel, so one kernel bug can let code escape. gVisor runs its own kernel in user
space, so untrusted code never talks to the real one directly.
- **In the code:** `safelane/core/sandbox.py`.
- **Q:** Is it perfect? **A:** No. A gVisor bug or a hardware side channel could break it. MicroVMs are stronger but need KVM.
- **Q:** How do you know it works? **A:** Abuse tests, and I removed controls one by one to see the tests fail.

## 5. Test your tests
My network check first asked "does a connection fail?". It passed even with the sandbox opened, because a firewall
blocked the connection anyway. Now it checks which network interfaces exist.
- **Q:** What is mutation testing? **A:** Break the code on purpose. If no test fails, the test was not testing it.

## 6. Check what ships, not what you see
My first push hook checked the files on disk. But git pushes **commits**, and they can differ: a secret can be
committed, then deleted only on disk. Security people call this a gap between the time of check and the time of use (TOCTOU).
- **In the code:** `check_push` in `safelane/core/check.py`.
- **Q:** Why scan every commit, not just the final result? **A:** A secret deleted in a later commit is still readable in the history.

## 7. Prompt injection
Text in a repository can say "ignore your instructions". Filtering words does not stop it reliably; limiting what the
model can do does.
- **In the code:** no tools for models, a random fence around repository text, and models can add leads but never clear any.
- **Q:** What if the model is fooled? **A:** It may miss a lead. It cannot run code or turn a block into a pass.

## 8. Worker and advisor
A cheap model does the work, and a stronger one is asked only when the first is unsure. Most requests stay cheap.
- **In the code:** `Team.ask` in `safelane/ai/team.py`.
- **Q:** How do you control cost? **A:** Limits are checked before each call, context is ranked and capped, and repeat questions come from a cache.

## 9. Context window
More text is not better: it costs more and hides what matters. Files are ranked, kept or dropped whole, and every
dropped file is reported.
- **In the code:** `pack` in `safelane/ai/context.py`.
- **Q:** Why not cut long files to fit? **A:** The cut part would go unchecked without anyone knowing.

## 10. OAuth state
Login starts and ends with a random "state". It must belong to the same browser, or an attacker can make you finish
*their* login.
- **In the code:** the state cookie in `platform_app/server/routers/auth.py`.

## 11. Least privilege
Ask only for the access you need. OAuth's `repo` scope means full read and write to all private code, so v3 asks for
public repositories only until the GitHub App is ready.
- **Q:** Why a GitHub App? **A:** Access per repository, fine-grained permissions, short-lived tokens, and it can create check runs.

## 12. Running a stranger's project safely
Installing a package from source runs its setup code. So SafeLane only **reads** the project's files, installs ready-made
wheels (they are unpacked, not run), and starts the code only inside the sandbox.
- **In the code:** `safelane/core/project.py`, `safelane/core/testrun.py`.
- **Q:** Why ignore the repo's own package index? **A:** Otherwise a pull request could choose where your code comes from. This is a supply-chain attack.
- **Q:** What if a dependency cannot be installed? **A:** Only that one is left out, and the output names it.

## 13. Compare with a baseline
"All tests pass" can be reached by deleting the failing test. Comparing each test before and after shows what broke and
what disappeared.
- **Q:** What about tests that were already failing? **A:** They are not blamed on the change.
- **Q:** And flaky tests? **A:** A new failure is run once more. If it passes, it is listed as flaky.

## 14. Measure on data you did not tune on
I fixed problems while looking at 20 projects, so a good score there proves little. The honest number comes from 20 other
projects I had never looked at.
- **Q:** What is this called? **A:** A held-out test set. Tuning on your test data is overfitting.

## 15. GitHub App or OAuth App
An OAuth App acts **as the user** and gets broad access. A GitHub App acts **as itself**, only on chosen repositories, with
exact permissions and tokens that expire within the hour.
- **In the code:** `platform_app/server/services/github_app.py`.
- **Q:** How does the App log in? **A:** It signs a short message (JWT) with its private key, and GitHub returns a token for one repository.
- **Q:** What if someone steals a token? **A:** It reads one repository and dies within the hour. v2's token opened everything the user had.

## 16. Webhook signatures
Anyone can send a request to a public address. GitHub signs each event with a shared secret (HMAC), so a fake one is refused.
- **In the code:** `receive` in `platform_app/server/routers/webhooks.py`.
- **Q:** Why `compare_digest` and not `==`? **A:** `==` stops at the first wrong character, and that time difference can leak the signature.

## 17. A job queue with leases
The webhook only saves a job and answers fast. A worker "leases" the job for a few minutes. If the worker dies, the lease
ends and another one takes over.
- **In the code:** `claim` in `platform_app/server/services/jobs.py`.
- **Q:** Can two workers take the same job? **A:** No. Claiming is one database update that only succeeds while the job is still free.
- **Q:** Events can arrive twice or out of order. **A:** Each has an id that is accepted once, and the worker always checks the PR's current commit.

## 18. Tenant isolation
Many people share one server, so each must see only their own repositories. SafeLane asks GitHub who can write to what,
and a repository you cannot see looks exactly like one that does not exist.
- **In the code:** `platform_app/server/services/access.py`.

## 19. A check describes the past
A pass compares the change with the main branch **at that moment**. If a security fix lands on main afterwards, an older
pull request can look clean and still undo it.
- **Fix:** require branches to be up to date before merging, so every change is checked against the newest code.
- **Q:** Can your tool enforce that? **A:** No, it is a GitHub setting. SafeLane detects that it is off and says so.

## 20. Proving a fix with the repo's own test
A test that passes proves little: it may pass without the fix too. So SafeLane runs the new test on the **old** code as well.
Failing there and passing with the fix is the proof.
- **In the code:** `learn` in `safelane/core/memory.py`.
- **Q:** Why run it twice? **A:** A flaky test can look like proof once. Two matching results on each side make that unlikely, not impossible.

## 21. Replay the old test, not the new one
If an agent brings a bug back, it can also change the test to match. SafeLane keeps the version that proved the fix and
runs that one.
- **In the code:** `replay` in `safelane/core/memory.py`.
- **Q:** What if the behaviour changed on purpose? **A:** The change is blocked until an admin accepts it. After the merge, the old entry is retired.
- **Q:** What if the bug is already back on main? **A:** The remembered test fails before and after the change, so it is reported but this change is not blamed.

## 22. Resource leaks
Every sandbox run left one mounted file behind. Nothing failed, so no test noticed, until I saw 1,269 leftover folders.
- **Q:** How do you catch this? **A:** Test what is left afterwards, not only the result.

## 23. Writing through a planted link
`safelane learn` writes a file whose name an attacker can predict. A branch could hold a link with that name pointing at a
git hook, and the tool would then overwrite the hook. The fix is to replace the link instead of following it.
- **In the code:** `place` in `safelane/core/memory.py`.
- **Q:** What is this called? **A:** A symlink attack. Any tool that writes into a folder someone else prepared must expect it.

## 24. A demo that can fail
`safelane demo` really runs each step and stops if the result differs from the story. Two tests change the story on purpose
to check that it does. CI runs the demo too, so it cannot quietly go out of date.

## 25. Cheap CI
One job, only on pull requests into main, cancelled when a newer push arrives. The whole check is a script, so the same
thing runs on a laptop.
- **Q:** Why pin the action to a long commit id? **A:** A tag can be moved to new code. A commit id cannot.
