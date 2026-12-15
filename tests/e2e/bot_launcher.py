"""Start the bot in two steps, so the browser tests don't wait for its imports.

Importing the app takes about a second (fastmcp, openai, …). The test
fixtures start this script ahead of time, with the next test's
``ANOTHERBOT_HOME`` already set (``app.config`` reads it at import); it
imports the app and waits. A test then seeds the data directory if it wants
to and writes one JSON line to stdin: environment variables known only now
(the fake model's URL, the port). Then the bot runs exactly as
``python -m app.main -q background`` would. EOF on stdin (a spare left over at
the end of the session) exits without starting.

Run as a script with ``PYTHONPATH`` at the repo root.
"""

import json
import os
import runpy
import sys

# What the bot imports on start, so that the work is done before "go".
import app.main  # noqa: F401  pylint: disable=unused-import
import app.bg_server  # noqa: F401  pylint: disable=unused-import
import app.channels.web_channel  # noqa: F401  pylint: disable=unused-import

line = sys.stdin.readline()
if not line.strip():
    sys.exit(0)
os.environ.update(json.loads(line))
sys.argv = ["app", "-q", "background"]
# app.main's own __main__ block (runner, restart handling); the module body
# re-runs, but everything it imports is loaded already.
runpy.run_module("app.main", run_name="__main__", alter_sys=True)
