---
name: check
description: Check what the code changes of this session broke, by running the project's tests on the old and the new code
argument-hint: "[--base COMMIT] [--python PATH]"
disable-model-invocation: true
allowed-tools: Bash(sh "${CLAUDE_PLUGIN_ROOT}/scripts/run.sh" check *)
---

The person wants to know whether anything is broken. They may not be able to read code.

Run exactly this command with the longest timeout you can set (600000 ms). It changes nothing in the project. If it is still running after that, let it go on in the background and wait for it.

```
sh "${CLAUDE_PLUGIN_ROOT}/scripts/run.sh" check "${CLAUDE_PLUGIN_DATA}" $ARGUMENTS
```

Then answer:

1. Start with the last line of the report, the one that begins with "Verdict:", word for word.
2. Say in a few plain sentences what it means for them. Name what is broken by what it does in their project, not only by the test's name.
3. NEEDS A LOOK means that a test passes only because it was edited, or that nobody can tell. Say what the test checked before and what it checks now, and ask whether that change was wanted.
4. COULD NOT CHECK and NO TESTS mean that nothing is known. Never present them as good news. If the report says that only a part of the tests were run, say how many, and that the others may hide something broken.
5. CHECKED means that nothing that worked before is broken. It doesn't mean that the code is right.

Don't change any files. If something is broken, offer to fix it.
