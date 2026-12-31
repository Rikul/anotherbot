"""A scripted OpenAI-compatible chat-completions server for the browser tests.

The bot under test runs as a real subprocess with ``LLM_BASE_URL`` pointing
here, so a test decides what the model answers and when. Each request takes
the next scripted step:

    llm.reply("Hello!")                      # answer at once
    llm.tool_call("calculator", {...}, text="Let me work that out")
    step = llm.hold("Done.")                 # answer only once released
    ...
    step.wait_started()                      # the bot is waiting on the model
    step.release()

Auto-naming requests (sent after a conversation's first turn) are answered
with a fixed title, and day keyword requests with fixed keywords; neither
uses a step. A request with no step left, or a
step no request used, fails the test: ``FakeLLM.check()`` raises in teardown.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AUTO_NAME_PREFIX = "Summarize this conversation in 4-6 words"
AUTO_NAME_TITLE = "test conversation"
# Day keyword requests (app.core.day_indexer, after turns) get fixed keywords.
KEYWORDS_PREFIX = "Below are the messages a user exchanged with their assistant on"
KEYWORDS_REPLY = "testing, keywords"

# How long a held step waits for release before giving up (keeps a broken
# test from hanging the server thread forever).
MAX_HOLD_SECS = 60


def _completion(content: str | None, tool_calls: list | None = None) -> dict:
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": "fake-model",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if tool_calls else "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class Step:
    """One scripted model response: a JSON body and HTTP status."""

    def __init__(self, body: dict, status: int = 200, held: bool = False) -> None:
        self.body = body
        self.status = status
        self._released = threading.Event()
        self._started = threading.Event()
        if not held:
            self._released.set()

    def release(self) -> None:
        """Let a held response go out."""
        self._released.set()

    def wait_started(self, timeout: float = 10) -> None:
        """Wait until the bot has sent the request this step answers."""
        if not self._started.wait(timeout):
            raise AssertionError("the bot never called the model for this step")


class FakeLLM:
    """The server and its script. Use the ``fake_llm`` fixture."""

    def __init__(self) -> None:
        self._steps: queue.Queue[Step] = queue.Queue()
        self.requests: list[dict] = []
        self.errors: list[str] = []
        self._held: list[Step] = []
        llm = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                status, payload = llm._answer(self.path, body)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the bot cancelled the request (e.g. /stop)

            def log_message(self, *_args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        for step in self._held:
            step.release()
        self._server.shutdown()
        self._server.server_close()

    # -- script -------------------------------------------------------------

    def reply(self, text: str) -> Step:
        """The model answers ``text`` (the turn's final reply)."""
        return self._add(Step(_completion(text)))

    def tool_call(self, name: str, args: dict, text: str | None = None) -> Step:
        """The model calls one tool, optionally with some text ("thinking")."""
        call = {
            "id": f"call_{self._steps.qsize()}_{len(self.requests)}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        return self._add(Step(_completion(text, [call])))

    def hold(self, text: str = "Done.") -> Step:
        """The model answers ``text``, but only once the test releases it."""
        step = Step(_completion(text), held=True)
        self._held.append(step)
        return self._add(step)

    def fail(self, message: str = "fake model error", status: int = 400) -> Step:
        """The API returns an error. 400, since the SDK retries 5xx with backoff."""
        body = {"error": {"message": message, "type": "invalid_request_error"}}
        return self._add(Step(body, status=status))

    def _add(self, step: Step) -> Step:
        self._steps.put(step)
        return step

    def problems(self) -> list[str]:
        """What went off script: requests that found no step, steps never used."""
        found = list(self.errors)
        if unused := self._steps.qsize():
            found.append(f"{unused} scripted model response(s) never requested")
        return found

    def check(self) -> None:
        """Raise if the script didn't match the requests (too short or too long)."""
        if found := self.problems():
            raise AssertionError("; ".join(found))

    # -- serving ------------------------------------------------------------

    def _answer(self, path: str, body: dict) -> tuple[int, dict]:
        if not path.endswith("/chat/completions"):
            return 404, {"error": {"message": f"unexpected path {path}"}}
        messages = body.get("messages") or []
        last = messages[-1].get("content") if messages else ""
        if isinstance(last, str) and last.startswith(AUTO_NAME_PREFIX):
            return 200, _completion(AUTO_NAME_TITLE)
        if isinstance(last, str) and last.startswith(KEYWORDS_PREFIX):
            return 200, _completion(KEYWORDS_REPLY)
        self.requests.append(body)
        try:
            step = self._steps.get_nowait()
        except queue.Empty:
            self.errors.append(f"unscripted model request: {last!r}")
            return 400, {"error": {"message": "no scripted response left"}}
        step._started.set()  # pylint: disable=protected-access
        step._released.wait(MAX_HOLD_SECS)  # pylint: disable=protected-access
        return step.status, step.body
