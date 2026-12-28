# BlastRadius

**Claude says "done". Did it break something that worked before?**

[![Check and plugin tests](https://github.com/DeepanshuOP/blastradius/actions/workflows/check.yml/badge.svg?branch=main)](https://github.com/DeepanshuOP/blastradius/actions/workflows/check.yml)
[![Dataset DOI](https://img.shields.io/badge/dataset-10.5281%2Fzenodo.23688064-blue)](https://doi.org/10.5281/zenodo.23688064)
[![Code DOI](https://img.shields.io/badge/code-10.5281%2Fzenodo.23690493-blue)](https://doi.org/10.5281/zenodo.23690493)

AI writes code faster than most people can check it. BlastRadius runs your project's own tests on the code from before and on the code now, and tells you what the change broke. As a [Claude Code](https://code.claude.com) plugin it does this before Claude finishes, and sends Claude back to fix what it broke.

```
claude plugin install blastradius --marketplace DeepanshuOP/blastradius-check
```

Then start a new Claude Code session in your project. It is for Python projects tested with [pytest](https://docs.pytest.org), on Linux, macOS or WSL, with git and Python 3.9 or newer. It runs your tests without asking first; [what that means and how to turn it off](integrations/claude-code/README.md#know-this-first-it-runs-your-tests-without-asking).

![Claude changes the currency codes, BlastRadius names three tests that broke, and Claude fixes the cause](docs/demo.gif)

*A real session, with some screens held longer so you can read them. Claude was asked not to run anything, so it is the plugin that finds the break. [How it was recorded](docs/DEMO_RECORDING.md)*

## How it works

1. When a session starts, the plugin notes the commit your code is at.
2. When Claude has changed code and is about to finish, your tests run on the old code and on the new code, in temporary copies. Your files and your git history are never changed.
3. A test that worked before and fails now is run three times on each side, so a test that fails only now and then isn't blamed on the change.
4. If Claude edited a test, the old version of that test runs on the new code too. That is how it notices a test that was weakened until it passed.

| Answer | What it means |
|---|---|
| CHECKED | Nothing that worked before is broken. It doesn't mean the code is right. |
| NOT READY | Something that worked is broken, or a test was removed or skipped. Claude gets the list and keeps working, at most 3 times for one message. |
| NEEDS A LOOK | A test passes only because the test was changed. You decide whether that was wanted. |
| COULD NOT CHECK | There is no full answer, and it says why. |
| NO TESTS | No tests ran, so nothing was checked. |

Only tests decide the answer, never an AI model, and nothing leaves your computer. The same check works without Claude, as the command `blastradius check`: [how to run it](docs/CHECK.md).

## How well it works, and where it fails

| Exam | Result | What it doesn't show |
|---|---|---|
| Find a planted bug, and don't blame the change for a bug that was already there | [140 of 140 right](scripts/check_exam_first_score.txt) | 70 small planted bugs, each asked two ways, in four small Python projects. They aren't mistakes people made. |
| Notice when an edited test hides a bug, and leave harmless test edits alone | [70 of 70 and 70 of 70](scripts/check_edit_exam_first_score.txt) | The same bugs and projects. A reviewer found other ways to hide a bug that this exam doesn't contain. |
| Find a planted bug when there is no time for all the tests | [18 of 70 on later checks, 1 of 70 on the first](scripts/check_part_exam_first_score.txt) | The same bugs, with the tests slowed down on purpose. After we changed a rule because of this score it was [38 and 29](scripts/check_part_exam_second_score.txt), which is not a fresh result. |
| Find random bugs in this repository, whose tests don't fit in 2 minutes | [3 of 8 on later checks, 2 of 8 on the first](docs/DECISIONS.md) (D-75) | Only 8 bugs, in one project. |

**On slow projects most breaks may be missed.** If all your tests don't fit in 2 minutes, only the ones most related to the change run. You are told so every time, and it is never called CHECKED.

It also knows only what your tests know: what no test covers can break unseen. More limits are in the [plugin's README](integrations/claude-code/README.md#good-to-know) and in [decisions D-72 to D-75](docs/DECISIONS.md).

## The research behind it

BlastRadius began as a research question: which tests does a code change really break? We collected GitHub Actions runs of open-source Java and Python projects and linked each change to the tests that failed because of it. The result is a public dataset, **[BR-Bench](https://doi.org/10.5281/zenodo.23688064)**: 762 failed runs with 4,168 test failures traced to their change. The labels come from what CI ran at the time; we didn't run the tests again.

| Question | Answer | Limit |
|---|---|---|
| Is the dataset as big as planned? | No: 4,168 labels | The goal was 5,000. |
| Do files that usually change together point to the tests that fail? | Rarely: 4.64% of failing tests found, against 39.44% from the tests' failure history | 576 runs, 10 guesses each |
| Can a trained model predict which tests fail? | Not better than simpler methods: 0.525 against 0.522 (Recall@10) | 148 runs, Java only; the difference is not significant |
| Can a program tell your failures from old and flaky ones? | Not reliably | Only 18 such failures in the test set |
| Does showing a language model the change help it repair a bug? | Yes: 50 of 70 fixed, against 33 of 70 | Small planted bugs in the same four projects, nearly always inside the change the model is shown. A fix counts when all tests pass. |

[The research in detail](docs/RESEARCH.md): all results, the demo site, commands and a map of this repository. [Datasheet](docs/DATASHEET.md), [data schema](docs/SCHEMAS.md) and [how to reproduce the numbers](docs/REPRODUCE.md).

## Team

Deepanshu, Sanskriti Singh and Prisha Vadhavkar, guided by Dr. Yoga Raja C A. School of Computer Science Engineering and Information Systems, VIT Vellore, 2026.

To cite BlastRadius or BR-Bench, see [CITATION.cff](CITATION.cff). Code: MIT. Data: CC BY 4.0. The included copy of [Graphify](vendor/graphify-br/): Apache-2.0, with parts under MIT.
