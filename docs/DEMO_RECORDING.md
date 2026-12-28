# How the demo was recorded

![A Claude Code session in which BlastRadius finds three broken tests and Claude fixes the cause](demo.gif)

This is one real Claude Code session, recorded on 2026-12-28. It was the first and only try. Nothing Claude or the plugin wrote was edited.

- **The request**, in full: "Write the currency codes in RATES in shop/cart.py in upper case: USD, GBP and EUR. Only edit that file, and don't run anything."
- **"Don't run anything"** is there on purpose. Otherwise Claude might have run the tests itself and found the break without the plugin. We knew from earlier sessions that this request breaks something.
- **What happened**: Claude changed the codes and warned that code asking for `usd` would now fail, without checking whether any does. Before it could finish, BlastRadius ran the tests on the old and the new code and named three that had stopped working. Claude fixed the cause, and the second check said CHECKED.
- **The time**: from the request to the end took 19 seconds. Four screens are held longer, 15 seconds together, so that you can read them. The start of Claude Code and the time after the end are cut off. The project has seven quick tests; with more tests the wait is longer, up to 2 minutes for each check.
- **The project** is a tiny shop: `tests/fixtures/check/example/before`, without the tests in it that fail, flip or need a settings file on purpose, and with the wrong euro rate corrected.
- **Versions**: Claude Code 2.1.358 with Opus 5.6, the plugin 0.2.0, pytest 9.1.1, Python 3.11. No other plugin was loaded. Edits were accepted automatically.
- **Tools**: recorded with asciinema 2.4.0, made into a picture with agg 1.9.0.
