# BlastRadius for Claude Code

Claude says "done". Did it break something that worked before? If you can't judge the code yourself, this plugin asks your project's own tests, before Claude finishes.

It runs your tests on the code from the start of the session and on the code now, and compares them. No AI decides the answer, and nothing leaves your computer.

![Claude changes the currency codes, BlastRadius names three tests that broke, and Claude fixes the cause](https://raw.githubusercontent.com/DeepanshuOP/blastradius/main/docs/demo.gif)

*A real session, with some screens held longer so you can read them. Claude was asked not to run anything, so it is the plugin that finds the break. [How it was recorded](https://github.com/DeepanshuOP/blastradius/blob/main/docs/DEMO_RECORDING.md)*

## Install

In a terminal:

```
claude plugin install blastradius --marketplace DeepanshuOP/blastradius-check
```

Then start a new Claude Code session in your project's folder. There is nothing to set up.

You need Linux, macOS or WSL, git, Python 3.9 or newer, and a project tested with [pytest](https://docs.pytest.org).

## Know this first: it runs your tests without asking

Whenever Claude has changed code and is about to finish, your project's tests run. That includes code Claude has just written, even if you normally approve every command yourself, and it happens outside Claude Code's sandbox. The tests run in temporary copies, which are deleted afterwards. Files that git ignores, such as `.env`, are copied too, because tests may need them.

**To turn it off for one project**, run this in the project's folder and start a new session:

```
claude plugin disable blastradius@blastradius --scope local
```

To turn it on again, use `enable` instead of `disable`.

## Know this too: on slow projects most breaks may be missed

If all your tests don't fit in 2 minutes, only a part of them is run after a change, and **most breaks may be missed**. In our first exam with 70 planted bugs, that part found 18. Of 8 random bugs in a larger project, it found 3. You are told every time that only a part was checked. It is never called CHECKED. To try checking everything, type `/blastradius:check`. On a very large project even that can end without an answer.

## How well it works

| Exam | Result | What it doesn't show |
|---|---|---|
| Find a planted bug, and don't blame the change for a bug that was already there | 140 of 140 right | 70 small planted bugs, each asked two ways, in four small Python projects. They aren't mistakes people made. |
| Notice when an edited test hides a bug, and leave harmless test edits alone | 70 of 70 and 70 of 70 | The same bugs and projects. A reviewer found other ways to hide a bug that this exam doesn't contain. |
| Find a planted bug when there is no time for all the tests | 18 of 70 on later checks, 1 of 70 on the first | The same bugs, with the tests slowed down on purpose. After we changed a rule because of this score it was 38 and 29, which is not a fresh result. |

The rules of each exam and every single answer are in [`scripts/`](https://github.com/DeepanshuOP/blastradius/tree/main/scripts) of the main repository.

## What you will see

| Answer | What it means | What happens |
|---|---|---|
| CHECKED | Nothing that worked when the session started is broken. It doesn't mean the code is right. | One line. |
| NOT READY | Something that worked is broken, or a test was removed or skipped. | Claude gets the list and keeps working. If it finishes anyway, you are told what is still broken. |
| NEEDS A LOOK | A test passes only because the test was changed. | Claude explains the change to you once. You decide whether it was wanted. |
| COULD NOT CHECK everything | Your tests need more than 2 minutes, so only the ones most related to the change were run. Nothing is broken in those; the others are unknown. | You are told each time how much was run. |
| COULD NOT CHECK | There is no answer, so something may be broken. | You are told why, once per reason and session. |
| NO TESTS | No tests ran, so nothing was checked. | You are told once per session. |

To check at any time, type:

```
/blastradius:check
```

## Good to know

- **It never traps you.** Claude is sent back at most 3 times for one message of yours, and never twice for the same code. Esc stops a check like anything else.
- **It waits 2 minutes at most.** If all your tests don't fit in that, it runs the ones most related to the change: the test files that were changed, are named after a changed file, or use the name of something that was changed. It stops when those have run, and always says that only a part was checked. A break in the other tests stays unseen unless `/blastradius:check` finds it, which waits up to 40 minutes.
- **It remembers for a week that a project is slow.** The first check of such a project takes the full 2 minutes, because it tries all tests first. Later ones are shorter.
- **Installed in the middle of a session?** Then it compares with your last commit, and tells you that anything committed earlier in the session isn't included.
- **It is quiet when no code changed.** Edits to `.md` and `.rst` files don't count as code.
- **Everything since the start of the session counts as the change**, also a `git pull`, a switch to another branch, and edits you hadn't committed when you started. `/clear` starts a new session.
- **It knows only what your tests know.** What no test covers can break unseen.
- **Your files and your git history are never changed.**

## Remove

```
claude plugin uninstall blastradius@blastradius
```

MIT licence; `lib/tomli` is [tomli](https://github.com/hukkin/tomli), under its own MIT licence. Written in [DeepanshuOP/blastradius](https://github.com/DeepanshuOP/blastradius) under `integrations/claude-code`, where its tests are; please report problems there.
