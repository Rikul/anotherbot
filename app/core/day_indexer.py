"""Make the per-day conversation keywords (``infra.day_index``) in the background.

After each stored turn ``schedule()`` starts one background run (if none is
running) that indexes every day ``day_index.days_to_index()`` returns: all of
the history on the first run, then today every few turns and a past day
whenever its messages changed. Each day is one request, with no tools, to a
cheap model for the provider (``CHEAP_MODELS``, tried in order, then the
main model). Nothing runs until ``enable()`` (called by ``main()`` for the
interactive CLI and the background server, not for ``-p`` or tests).
Everything here is best-effort: failures are logged, never raised.
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
import uuid
from urllib.parse import urlparse

import openai

from .. import config
from ..infra import day_index
from ..infra.app_logging import log
from . import runtime

# Cheap models for keyword making, by API host, tried in order. A model the
# provider rejects (unknown or retired id) is skipped for the rest of the
# process; when none works, or the host isn't listed (a local server), the
# main model (``/model``) is used.
CHEAP_MODELS: dict[str, tuple[str, ...]] = {
    "openrouter.ai": (
        "anthropic/claude-haiku-5.5",
        "google/gemini-2.5-flash-lite",
        "google/gemini-3.1-flash-lite",
        "deepseek/deepseek-v4-flash",
    ),
    "api.openai.com": ("gpt-5-nano", "gpt-4.1-nano"),
    "api.deepseek.com": ("deepseek-chat",),
    "generativelanguage.googleapis.com": (
        "gemini-2.5-flash-lite",
        "gemini-3.1-flash-lite",
    ),
    "api.anthropic.com": ("claude-haiku-5-5",),
    "api.x.ai": ("grok-4-fast-non-reasoning",),
    "api.mistral.ai": ("mistral-small-latest",),
    "api.groq.com": ("llama-3.1-8b-instant",),
}

# Days indexed at the same time (the first run backfills the whole history).
CONCURRENCY = 4
# Transcript sent for one day: each message cut to this many characters, and
# the whole day to MAX_DAY_CHARS (messages spread evenly across the day).
MAX_MESSAGE_CHARS = 1_000
MAX_DAY_CHARS = 32_000

# A day that fails (error, empty reply, no keywords) waits before it is tried
# again: RETRY_BASE_SECS, doubling per failure up to RETRY_MAX_SECS (kept in
# memory, so a restart tries again). After MAX_CONSECUTIVE_FAILURES in a row
# (bad key, provider down) the run stops and runs pause for RETRY_BASE_SECS.
RETRY_BASE_SECS = 300
RETRY_MAX_SECS = 6 * 3600
MAX_CONSECUTIVE_FAILURES = 8

# 400 messages that mean the model id itself is unknown (not that one request
# was refused): OpenRouter, OpenAI, Google and others' wording.
_UNKNOWN_MODEL = re.compile(
    r"(not a valid model|invalid model(?:[ _-]?(?:id|name))?"
    r"(?![ _-]?(?:param|response|output|input|config|setting|format))"
    r"|model[ _-]?not[ _-]?found|unknown model|no such model"
    r"|model .{0,80}(does not exist|not available"
    r"|has been deprecated|was decommissioned)|no endpoints found)",
    re.IGNORECASE,
)

_PROMPT = (
    "Below are the messages a user exchanged with their assistant on {day}, "
    "from {conversations} conversation(s). List up to {max_keywords} keywords "
    "(one to three words each) that would let someone find this day again "
    "among hundreds of others.\n"
    "Use specific names: projects, repositories, products, files, functions, "
    "features, bugs, error messages, tools, libraries, models, places, people "
    'and subjects (e.g. "stripe webhooks", "invoice parser", '
    '"postgres migration", "nvidia driver downgrade").\n'
    "Leave out generic activities that could describe almost any day, alone or "
    "as the whole keyword: code review, refactoring, test coverage, unit tests, "
    "bug fixes, git pull, restart, pr review, documentation, grammar or writing "
    "edits, rewording, feedback, phrasing. Name what the activity was about "
    'instead ("invoice parser refactor", not "refactoring").\n'
    "Fewer is better than vague: a quiet day may need only two or three. Most "
    "distinctive first. Reply with the keywords only, comma-separated, nothing "
    "else.\n\n{transcript}"
)


class _State:  # pylint: disable=too-few-public-methods,too-many-instance-attributes  # mutable module state
    enabled = False
    task: asyncio.Task | None = None
    again = False  # a turn ended during the run: run once more when it's done
    paused_until = 0.0  # monotonic time; set when a run hit too many failures

    def __init__(self) -> None:
        self.failures: dict[str, tuple[int, float]] = {}  # day -> (count, retry at)
        self.retry: asyncio.TimerHandle | None = None  # the one pending retry
        self.run_failures = 0  # whole runs failed in a row (backs off the pause)
        # The last pass gave up with due days it never tried: retry them when
        # the pause ends, not at the failed days' (possibly hours-long) backoff.
        self.untried = False
        self.warned_fallback = 0.0  # monotonic: next main-model fallback warning


_state = _State()
# This process's name on day claims (see day_index.claim_day).
_OWNER = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
# Cheap models an unknown-model error ruled out -> when to try them again. Not
# forever: OpenRouter's "no endpoints found" can also be a passing routing or
# account limit, and the fallback may be the full-price main model.
_rejected: dict[str, float] = {}
REJECT_SECS = 3600


def enable() -> None:
    """Let ``schedule()`` start runs, and start the first one (backfill)."""
    _state.enabled = True
    schedule()


def schedule() -> None:
    """Start a background run, or ask the running one to go again when done."""
    if not _state.enabled:
        return
    if time.monotonic() < _state.paused_until:
        # Paused: (re)arm the one retry for the pause's end, so a timer that
        # fired a little early isn't lost until the next turn.
        try:
            _schedule_retry()
        except RuntimeError:  # no running loop
            pass
        return
    if _state.task and not _state.task.done():
        _state.again = True
        return
    try:
        _state.task = asyncio.get_running_loop().create_task(_run())
    except RuntimeError:  # no running loop
        _state.task = None


def candidate_models() -> list[str]:
    """Models to try for keywords: the host's cheap ones, then the main model."""
    host = (urlparse(config.get("base_url", "") or "").hostname or "").lower()
    cheap = CHEAP_MODELS.get(host, ())
    main = runtime.get("model", config.get("model", "deepseek/deepseek-v4.1-flash"))
    now = time.monotonic()
    models = [m for m in cheap if _rejected.get(m, 0) <= now]
    if cheap and not models and _state.warned_fallback <= now:
        # Every listed cheap model was ruled out (e.g. renamed ids): say so
        # once an hour, since keywords now cost main-model prices.
        log.warning(
            "No cheap keyword model available for %s; using the main model %s",
            host,
            main,
        )
        _state.warned_fallback = now + REJECT_SECS
    if main not in models:
        models.append(main)
    return models


def build_transcript(messages: list[dict]) -> str:
    """The day's messages as ``[conv N] role: text`` lines within MAX_DAY_CHARS."""
    lines = [
        f"[conv {m['conversation_id']}] {m['role']}: "
        + " ".join((m["content"] or "").split())[:MAX_MESSAGE_CHARS]
        for m in messages
    ]
    total = sum(len(line) + 1 for line in lines)
    if total <= MAX_DAY_CHARS:
        return "\n".join(lines)
    # Keep an even spread across the day (first to last message) rather than
    # only its start.
    keep = max(1, int(len(lines) * MAX_DAY_CHARS / total))
    last = len(lines) - 1
    while keep > 1:
        picked = sorted({round(i * last / (keep - 1)) for i in range(keep)})
        text = "\n".join(lines[i] for i in picked)
        if len(text) <= MAX_DAY_CHARS:
            return text
        # The sample held longer lines than the average: take fewer.
        keep = min(keep - 1, int(keep * MAX_DAY_CHARS / len(text)))
    return lines[0][:MAX_DAY_CHARS]


def parse_keywords(text: str | None) -> list[str]:
    """Keywords from the model's reply (comma- or line-separated)."""
    if not text:
        return []
    parts = text.replace("\n", ",").split(",")
    return day_index.clean_keywords(parts)


async def _ask(client, prompt: str) -> str | None:
    """Send ``prompt`` to the first model that accepts it."""
    models = candidate_models()
    for model in models:
        try:
            chat = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
            )
        except (openai.NotFoundError, openai.BadRequestError) as e:
            # A 400 can be about this request (content filter, size) and a 404
            # about a path or proxy, not the model: only an error that says
            # the model is unknown rules it out.
            unknown_model = _UNKNOWN_MODEL.search(str(e))
            if model == models[-1] or not unknown_model:
                raise
            log.warning("Keyword model %s rejected (%s); trying the next one", model, e)
            _rejected[model] = time.monotonic() + REJECT_SECS
            continue
        if not chat.choices:
            return None
        return chat.choices[0].message.content
    return None


async def index_day(client, day: str) -> bool:
    """Make and store one day's keywords. Returns whether it stored any."""
    messages = await asyncio.to_thread(day_index.day_messages, day)
    if not messages:
        return False
    prompt = _PROMPT.format(
        day=day,
        conversations=len({m["conversation_id"] for m in messages}),
        max_keywords=day_index.MAX_KEYWORDS,
        transcript=build_transcript(messages),
    )
    keywords = parse_keywords(await _ask(client, prompt))
    if not keywords:
        raise ValueError("the model returned no keywords")
    await asyncio.to_thread(day_index.save_keywords, day, keywords, len(messages))
    log.info("Indexed %s: %s", day, ", ".join(keywords))
    return True


async def index_due_days(client) -> int:
    """Index every day that needs it. Returns how many were stored."""
    now = time.monotonic()
    due = await asyncio.to_thread(day_index.days_to_index)
    # Forget failures of days no longer due (deleted, or done meanwhile), so
    # no retry is armed for a day that will never run.
    for day in set(_state.failures) - set(due):
        del _state.failures[day]
    days = [d for d in due if _state.failures.get(d, (0, 0.0))[1] <= now]
    _state.untried = False
    if not days:
        return 0
    log.info("Indexing conversation keywords for %d day(s)", len(days))
    sem = asyncio.Semaphore(CONCURRENCY)
    streak = [0]  # failures in a row
    # Set once the streak hits the limit and never cleared in this pass: a
    # request already in flight that then succeeds resets the streak, but
    # must not let queued days start during the pause.
    stopped = [False]

    async def one(day: str) -> bool:
        async with sem:
            if stopped[0]:
                _state.untried = True
                return False  # the run has given up
            try:
                claimed = await asyncio.to_thread(day_index.claim_day, day, _OWNER)
            except sqlite3.Error as e:
                # E.g. "database is locked": retry this day later rather than
                # failing the whole gather while sibling days keep running.
                _note_failure(day)
                log.warning("Could not claim %s for keyword indexing: %s", day, e)
                return False
            if not claimed:
                return False  # another process is indexing it
            try:
                stored = await index_day(client, day)
            except Exception as e:  # pylint: disable=broad-exception-caught  # best-effort, keep going
                _note_failure(day)
                streak[0] += 1
                log.warning("Indexing conversation keywords for %s failed: %s", day, e)
                if streak[0] >= MAX_CONSECUTIVE_FAILURES and not stopped[0]:
                    stopped[0] = True
                    _state.paused_until = time.monotonic() + RETRY_BASE_SECS
                    log.warning(
                        "Conversation keyword indexing paused for %d s after %d "
                        "failures in a row",
                        RETRY_BASE_SECS,
                        streak[0],
                    )
                return False
            finally:
                await asyncio.to_thread(_release, day)
            streak[0] = 0
            _state.failures.pop(day, None)
            return stored

    results = await asyncio.gather(*(one(d) for d in days))
    return sum(results)


def _release(day: str) -> None:
    try:
        day_index.release_day(day, _OWNER)
    except sqlite3.Error as e:  # the claim lapses after CLAIM_SECS anyway
        log.warning("Could not release the keyword claim on %s: %s", day, e)


def _schedule_retry() -> None:
    """Without waiting for a turn, run again when the next failed day (or the
    pause) is due, so a failed backfill finishes while the app is idle."""
    if _state.retry:
        _state.retry.cancel()  # keep a single pending retry
        _state.retry = None
    now = time.monotonic()
    retries = [retry for _, retry in _state.failures.values()]
    target = min(retries) if retries else None
    if _state.paused_until > now:  # nothing runs before the pause ends
        if _state.untried:
            target = _state.paused_until  # untried days are due then
        else:
            target = max(target or 0.0, _state.paused_until)
    if target is None:
        return
    _state.retry = asyncio.get_running_loop().call_later(
        max(1.0, target - now), schedule
    )


def _note_failure(day: str) -> None:
    """Record a failed day so it waits (with backoff) before its next try."""
    count = _state.failures.get(day, (0, 0.0))[0] + 1
    wait = min(RETRY_BASE_SECS * 2 ** (count - 1), RETRY_MAX_SECS)
    _state.failures[day] = (count, time.monotonic() + wait)


async def _run() -> None:
    # Lazy: client imports config at call time; keep import cost off startup.
    from .client import Client  # pylint: disable=import-outside-toplevel

    try:
        client = Client().get_client()
        while True:
            _state.again = False
            await index_due_days(client)
            # A pause set during this pass also stops the queued re-run.
            if not _state.again or time.monotonic() < _state.paused_until:
                break
        _state.run_failures = 0
    except Exception as e:  # pylint: disable=broad-exception-caught  # background, best-effort
        # E.g. "database is locked" while channels write, or a missing API
        # key: try the run again after a pause, doubling up to RETRY_MAX_SECS
        # while it keeps failing, instead of waiting for the next turn.
        wait = min(RETRY_BASE_SECS * 2**_state.run_failures, RETRY_MAX_SECS)
        _state.run_failures += 1
        log.warning("Conversation keyword indexing failed (retry in %ds): %s", wait, e)
        _state.paused_until = time.monotonic() + wait
    _schedule_retry()
