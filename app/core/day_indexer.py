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
MAX_MESSAGE_CHARS = 300
MAX_DAY_CHARS = 12_000

_PROMPT = (
    "Below are the messages a user exchanged with their assistant on {day}, "
    "from {conversations} conversation(s). List up to {max_keywords} short "
    "keywords (one to three words each) that best describe what was discussed: "
    "topics, projects, tools, places, people. Most important first. Reply with "
    "the keywords only, comma-separated, nothing else.\n\n{transcript}"
)


class _State:  # pylint: disable=too-few-public-methods  # mutable module state
    enabled = False
    task: asyncio.Task | None = None
    again = False  # a turn ended during the run: run once more when it's done


_state = _State()
_rejected: set[str] = set()


def enable() -> None:
    """Let ``schedule()`` start runs, and start the first one (backfill)."""
    _state.enabled = True
    schedule()


def schedule() -> None:
    """Start a background run, or ask the running one to go again when done."""
    if not _state.enabled:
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
    models = [m for m in cheap if m not in _rejected]
    if main not in models:
        models.append(main)
    return models


def build_transcript(messages: list[dict]) -> str:
    """The day's messages as ``[conv N] role: text`` lines within MAX_DAY_CHARS."""
    lines = [
        f"[conv {m['conversation_id']}] {m['role']}: "
        + " ".join(m["content"].split())[:MAX_MESSAGE_CHARS]
        for m in messages
    ]
    total = sum(len(line) + 1 for line in lines)
    if total <= MAX_DAY_CHARS:
        return "\n".join(lines)
    # Keep an even spread across the day (first to last message) rather than
    # only its start.
    keep = max(1, int(len(lines) * MAX_DAY_CHARS / total))
    if keep == 1:
        return lines[0][:MAX_DAY_CHARS]
    last = len(lines) - 1
    picked = sorted({round(i * last / (keep - 1)) for i in range(keep)})
    return "\n".join(lines[i] for i in picked)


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
            if model == models[-1]:
                raise
            log.warning("Keyword model %s rejected (%s); trying the next one", model, e)
            _rejected.add(model)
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
        log.warning("No keywords for %s", day)
        return False
    await asyncio.to_thread(day_index.save_keywords, day, keywords, len(messages))
    log.info("Indexed %s: %s", day, ", ".join(keywords))
    return True


async def index_due_days(client) -> int:
    """Index every day that needs it. Returns how many were stored."""
    days = await asyncio.to_thread(day_index.days_to_index)
    if not days:
        return 0
    log.info("Indexing conversation keywords for %d day(s)", len(days))
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(day: str) -> bool:
        async with sem:
            try:
                return await index_day(client, day)
            except Exception as e:  # pylint: disable=broad-exception-caught  # best-effort, keep going
                log.warning("Indexing conversation keywords for %s failed: %s", day, e)
                return False

    results = await asyncio.gather(*(one(d) for d in days))
    return sum(results)


async def _run() -> None:
    # Lazy: client imports config at call time; keep import cost off startup.
    from .client import Client  # pylint: disable=import-outside-toplevel

    try:
        client = Client().get_client()
        while True:
            _state.again = False
            await index_due_days(client)
            if not _state.again:
                break
    except Exception as e:  # pylint: disable=broad-exception-caught  # background, best-effort
        log.warning("Conversation keyword indexing failed: %s", e)
