## Overview

A Python-based AI agent that can execute prompts, interact with the filesystem, run shell commands, fetch web content, search the web, and manage scheduled tasks. Built on the OpenAI SDK against OpenRouter (defaulting to DeepSeek).

- **Interactive CLI**: Terminal UI with markdown replies, completion, history and tool permission prompts
- **Background Agent**: Runs as a persistent bot, receiving and sending messages via channels
- **Web UI**: Browser-based chat interface (plain HTML/CSS/JS in `app/channels/frontend/`, talking to a Starlette + uvicorn JSON/WebSocket API) — dark/light theme, collapsible conversation sidebar, full conversation history
- **Telegram Integration**: Built-in Telegram bot — receive messages, respond, run tools, deliver results
- **Discord Integration**: Discord bot — same agent loop, per-channel message isolation, owner DM fallback for scheduled tasks
- **Slack Integration**: Slack bot over Socket Mode — no public webhook needed
- **Scheduled Tasks**: SQLite-backed task scheduler — run prompts on a recurring or one-shot schedule and deliver results to a channel
- **MCP Servers**: Connect any [Model Context Protocol](https://modelcontextprotocol.io) server via `mcp_servers.json` — tools are auto-discovered and available alongside built-ins
- **Tool Calling**: File I/O, shell commands, web fetch, web search (text/images/video/news/books), calculator, Hacker News, todo list
- **Skills**: Step-by-step guides the agent loads on demand — `browser` (Playwright), `code-review`, `planning`, `long-tasks` — plus your own in `~/.anotherbot/skills/`; run one with `/<skill> [request]`
- **Persistent History**: Per-channel SQLite message history at `~/.anotherbot/app.db` (shared with scheduled tasks)


## Prerequisites

- OpenRouter API key (or any OpenAI-compatible API)
- Docker with Compose, **or** Python 3.12+ and the `uv` package manager to run without Docker

## Quickstart

1. Copy the example env file:

   ```bash
   cp app/.env.example .env
   ```

2. Open `.env` and set your API key:

   ```env
   LLM_API_KEY=sk-or-your-key-here
   WEB_PASSWORD=pick-a-long-password    # login for the web UI
   ```

   Optionally set `TELEGRAM_BOT_TOKEN` / `DISCORD_BOT_TOKEN` / `SLACK_BOT_TOKEN` + `SLACK_APP_TOKEN` (and their `*_ALLOW_FROM`) to enable those channels. See [Configuration](#configuration) for all variables.

3. Build and start it:

   ```bash
   docker compose up --build
   ```

4. Open `http://localhost:8765/` and log in with `WEB_PASSWORD`. Stop with `Ctrl+C` (or run with `-d` to keep it in the background).

**Without Docker** (needs Python 3.12+ and `uv`): after steps 1–2, run

```bash
uv sync
./anbot.sh                     # interactive terminal UI
./anbot.sh -p "your prompt"    # one prompt, plain output, then exit
./anbot.sh background          # Telegram / Discord / Slack / web UI server
./anbot.sh restart             # restart a running server to load new code
```

`background` needs at least one channel: set `WEBSOCKET_HOST=127.0.0.1` in `.env` for the web UI at `http://localhost:8765/`, and/or a Telegram, Discord or Slack token.

To load new code (e.g. after a `git pull`) without stopping the bot, send `/restart` from any channel or run `./anbot.sh restart` (the bot can run it itself). Either one lets running turns and scheduled tasks finish (new messages get a "send that again" reply meanwhile), then the process re-executes itself in place with the same PID — so it also works in Docker and under process supervisors — after running `uv sync` for any new dependencies. `anbot.sh restart` returns immediately and logs to `$ANOTHERBOT_HOME/restart.log`; it starts the bot if none is running, and stops and restarts a bot from before this feature.

## Configuration

All configuration comes from environment variables. Put them in a `.env` file, or set them in the shell or container; real environment variables always win over `.env` values. Two `.env` files are read at startup:

1. The nearest `.env` found from `app/` upwards — normally `.env` in the repo root.
2. `$ANOTHERBOT_HOME/.env` (default `~/.anotherbot/.env`).

Start from the template:

```bash
cp app/.env.example .env   # then set LLM_API_KEY
```

| Env var | Default | Description |
|---|---|---|
| `LLM_API_KEY` | — (**required**) | OpenRouter / OpenAI-compatible API key |
| `LLM_BASE_URL` | `https://openrouter.ai/api/v1` | API base URL |
| `LLM_MODEL` | `deepseek/deepseek-v4.1-flash` | Model string |
| `MAX_ITERATIONS` | `250` | Max agentic loop iterations (CLI `-i` overrides) |
| `TELEGRAM_BOT_TOKEN` | — | Telegram bot token from @BotFather |
| `TELEGRAM_ALLOW_FROM` | — | Comma-separated Telegram user IDs |
| `DISCORD_BOT_TOKEN` | — | Discord bot token |
| `DISCORD_ALLOW_FROM` | — | Comma-separated Discord user IDs (empty = allow all) |
| `SLACK_BOT_TOKEN` | — | Slack bot token (`xoxb-...`); needs `SLACK_APP_TOKEN` too |
| `SLACK_APP_TOKEN` | — | Slack app-level token (`xapp-...`) with the `connections:write` scope, for Socket Mode |
| `SLACK_ALLOW_FROM` | — | Comma-separated Slack user IDs such as `U123ABC` (empty = deny all) |
| `WEBSOCKET_HOST` | — | Bind host for the web UI; setting it enables the web channel (`0.0.0.0` in Docker) |
| `WEBSOCKET_PORT` | `8765` | Port for the web UI + WebSocket |
| `WEB_PASSWORD` | — | Web UI login password. Required when `WEBSOCKET_HOST` isn't localhost; without it the web channel is disabled |
| `ANOTHERBOT_HOME` | `~/.anotherbot` | Data directory (SQLite DB, logs, uploads, `mcp_servers.json`, optional `.env`) |

Invalid values (e.g. a non-integer `WEBSOCKET_PORT` or `MAX_ITERATIONS`) stop startup with an error.

Message history and conversations are stored in `$ANOTHERBOT_HOME/app.db` (SQLite). Logs go to `$ANOTHERBOT_HOME/logs/app.log`.

## Usage

```bash
./anbot.sh [options]                # CLI agent: interactive terminal UI, or one prompt with -p
./anbot.sh [options] background     # Telegram / Discord / Slack / web UI server
./anbot.sh restart                  # restart the running background server

# Options
-p, --prompt          Run this prompt once, print the reply as plain text and exit
                      (omit to start the terminal UI)
-y, --auto-approve    Skip tool permission prompts
-q, --quiet           Don't print log messages to the console (still written to the log file)
-i, --max-iterations  Max agentic loop iterations (default: MAX_ITERATIONS or 250)
--trace               Trace LLM calls to JSONL files (also /trace on|off)
--tracedir DIR        Trace output directory (default: $ANOTHERBOT_HOME/trace)
```

There is no `cli` subcommand: running without a command starts the CLI agent. `-p`, `-y` and `-i` apply to the CLI agent only and are rejected with `background`; `-q`, `--trace` and `--tracedir` work with both. Options go before `background` (e.g. `./anbot.sh -q background`).

### Examples

```bash
# Interactive terminal UI
./anbot.sh

# Terminal UI with tools auto-approved (toggle later with Shift+Tab or /yolo)
./anbot.sh -y

# Single-shot, auto-approved
./anbot.sh -p "Create a hello world script" -y

# Quiet, auto-approved (only the agent's output on the console)
./anbot.sh -p "Summarize this repo" -y -q
```

### Terminal UI

`./anbot.sh` in a terminal opens a full-screen TUI: it takes over the whole terminal window (the terminal's alternate screen), not the OS window. The conversation so far fills the screen (scrollable), the input box sits at the bottom between two rules, and a status bar sits under it. While a turn runs, a spinner line shows the elapsed time and the running tool, and you can already type your next message: Enter queues it for after the turn. On exit the terminal's previous contents come back. Each directory has its own conversation: the CLI resumes the conversation last used from the CLI in the current directory (switching with `/load` and sending a message there moves that conversation to this directory), and in a directory it hasn't been used in it opens your most recent CLI conversation, as before. When input or output is not a terminal it falls back to a plain line-by-line REPL, and `-p` always prints plain text.

| Key / input | Action |
|---|---|
| Enter | Send (or accept the highlighted completion); queued while a turn runs |
| Ctrl+Enter (sent as Ctrl+J by most terminals), Ctrl+J, or `\` at the end of a line | New line. Ctrl+J and a trailing `\` work in every terminal. Alt+Enter also works where the terminal passes it through, but not in Windows Terminal, which uses Alt+Enter to toggle its own fullscreen mode |
| Tab | Complete `/commands`, conversation ids after `/load`, `/fork`, `/rename`, `/export`, `/delete`, and `@paths` |
| `@path/to/file` | Attach that file to the message (images are sent as images) |
| Up / Down, Ctrl+R | Prompt history (kept in `$ANOTHERBOT_HOME/cli_history`) |
| Shift+Tab | Toggle auto-approve for tool calls |
| Ctrl+C | Interrupt the running turn (kills a running `bash` command; a file or web tool already running is left to finish, and the next tool call waits for it); otherwise clear the input, twice to quit |
| Ctrl+D | Quit (on an empty input) |
| Wheel or touchpad swipe, PageUp / PageDown | Scroll the conversation |
| Ctrl+L | Clear the conversation pane |
| `//text` | Send a message that starts with `/` |

The TUI captures the mouse so the wheel and touchpad can scroll the conversation. Drag over the conversation to select text: releasing the button copies it to the clipboard (via OSC 52, like `/copy`) and clears the highlight. Dragging to the top or bottom edge of the conversation scrolls it. Shift+drag is still your terminal's own selection, for anything outside the conversation. Ctrl+wheel doesn't zoom in the TUI, so use your terminal's keyboard shortcut for that.

Tool permission prompts replace the input box and take one key: `y` yes, `n` no (Enter and Escape don't answer, so a message being sent can't approve a tool), `a` always allow this tool for the session, `!` approve everything, Ctrl+C interrupts the turn. The status bar shows the model, the conversation, the approval mode and the session's token count; each turn ends with its duration, steps and tokens.

Besides the shared slash commands (`/help` lists them), the TUI has `/history [n]` (recent messages; switching conversations with `/load`, `/fork`, `/new` or `/delete` redraws the pane with that conversation's history), `/copy` (last reply to the clipboard via OSC 52, works over SSH in most terminals), `/raw` (toggle markdown rendering), `/yolo` (toggle auto-approve), `/clear` and `/exit`.

The `bash` tool runs commands without a terminal or stdin, so commands that prompt (sudo, ssh/git passwords) fail instead of waiting; the model is told to use non-interactive flags.

### Web UI

The background agent can serve a browser-based chat UI on the same port as the WebSocket endpoint. Enable it by setting the `WEBSOCKET_*` env vars (in `.env` or the shell):

```bash
# Start the background server with the web channel enabled
WEBSOCKET_HOST=127.0.0.1 WEBSOCKET_PORT=8765 LLM_API_KEY=... ./anbot.sh background
```

Then open `http://localhost:8765/` in a browser.

The UI is static HTML/CSS/JS in `app/channels/frontend/` (no build step), served by the same server. It talks to the backend only through JSON over HTTP (`/api/conversations`, `/api/messages`, `/api/status`, `/api/upload`, `/api/login`, `/api/logout`) and JSON frames on the `/ws` WebSocket, so you can edit it and just reload the page.

**Login:** set `WEB_PASSWORD` to require a password. The UI, REST API, uploads and the WebSocket are all behind the login (a signed `HttpOnly` session cookie, valid 30 days; changing the password logs everyone out). Without `WEB_PASSWORD` the web channel only starts when bound to localhost; on any other host it is disabled with an error. The web UI is an admin interface — the agent can run shell commands — so use a long password and put HTTPS in front (e.g. Caddy, Tailscale) if it is reachable over a network.

**Features:**
- Dark/light theme toggle (persisted in `localStorage`)
- Current model shown in the header (click it to switch with `/model`)
- Copy button on every bot reply (copies the original markdown)
- Slash-command autocomplete: type `/` for commands with their arguments; after `/load`, `/fork`, `/rename`, `/export` or `/delete` it suggests conversations (by ID or name). Tab/Enter accept, arrows move, Escape closes
- Collapsible sidebar listing conversations from **all** channels (web, Telegram, Discord, CLI), each tagged with a channel badge — click to load history
- `⋯` menu on each conversation: **Rename** (inline), **Fork** (copies it as "<name> (fork)", "(fork 2)", … and switches to the copy), **Export** (downloads it as JSON), **Delete** (asks for a second click; deleting the open conversation switches to your most recent other one, or starts a new one if none is left)
- `+ New` button and `/new` command to start a fresh conversation
- Attach files with the paperclip, or paste them into the message box (screenshots, files copied in a file manager); sent images show as thumbnails (click for a full-size view), other files as download links
- `/help`, `/status`, `/whoami`, `/stop` answered instantly without an LLM call
- **Stop** button next to Send while the agent is working (same as `/stop`): the agent finishes its current step — model call or tool batch — then stops
- All other slash commands (`/model`, `/load`, `/fork`, `/rename`, `/export`, `/delete`) forwarded to the agent

### Background Agent (Telegram / Discord / Slack)

Configure one or more channels in `.env`:

```env
TELEGRAM_BOT_TOKEN=123456:ABC-your-bot-token
TELEGRAM_ALLOW_FROM=123456789        # comma-separated user IDs

DISCORD_BOT_TOKEN=your-discord-bot-token
DISCORD_ALLOW_FROM=                  # comma-separated user IDs; empty = allow all

SLACK_BOT_TOKEN=xoxb-...             # bot token (OAuth & Permissions)
SLACK_APP_TOKEN=xapp-...             # app-level token with connections:write (Socket Mode)
SLACK_ALLOW_FROM=U123ABC             # comma-separated Slack user IDs; empty = deny all
```

For Slack, enable Socket Mode in the app settings, subscribe the bot to the `message.im` (and, for channels, `message.channels`) events, and give it the `chat:write` scope. In channels the bot only answers messages that start with an @mention of it; in DMs it answers everything. Slash commands such as `/stop` reach the bot when typed as a message; to use them from Slack's own command menu, add each one under **Slash Commands** in the app settings.

```bash
./anbot.sh background
```

Each channel gets its own message queue and agent. Scheduled task results are delivered to the channel the task was created from; if no context is available, the Discord bot owner is DM'd.

**Bot commands:** `/help` — list all commands; `/model [name]` — get or set the model; `/status` — show uptime and current conversation; `/stop` — stop the running turn; `/restart` — restart the bot to load new code (waits for running turns to finish); `/whoami` — show your ID on this channel; `/yolo` and `/readonly` — all tools or read-only tools (bots run tools without asking, so `/ask` is CLI-only); `/list`, `/new`, `/load <id>`, `/fork [id]`, `/rename <id> <name>`, `/export [id]`, `/delete <id>` — manage conversation history. `/list` shows only the current channel's conversations; `/load`, `/fork`, `/rename`, `/export` and `/delete` accept any conversation ID, including ones from other channels (`/delete` refuses a conversation another channel currently has open).

### Scheduled Tasks

The background agent supports scheduled prompts that run automatically and deliver results to a channel. Manage them by messaging the bot:

```
add a task to fetch HN top stories every 60 minutes starting now
run "summarize the latest news" once at 2025-06-01T09:00:00
list my scheduled tasks
remove the HN task
```

Tasks persist in `$ANOTHERBOT_HOME/app.db` (shared with message history) and survive restarts.

## MCP Servers

External [Model Context Protocol (MCP)](https://modelcontextprotocol.io) servers extend the agent with additional tools. Configured servers are initialized at startup; their tools appear alongside the built-in ones in the agent's tool list.

### Setup

Create `$ANOTHERBOT_HOME/mcp_servers.json` (default `~/.anotherbot/mcp_servers.json`). The format matches Claude Desktop's `mcpServers` config, so existing Claude Desktop configs can be copied directly:

```json
{
  "mcpServers": {
    "memory": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-memory"]
    },
    "time": {
      "command": "uvx",
      "args": ["mcp-server-time"]
    },
    "weather": {
      "url": "https://weather-mcp.example.com/sse"
    },
    "custom": {
      "command": "python",
      "args": ["./my_server.py"],
      "env": {"MY_API_KEY": "secret"}
    }
  }
}
```

Each server entry supports one of two transport types:

| Field | Required | Description |
|---|---|---|
| `command` | one of | Executable to spawn (stdio transport) |
| `args` | no | Argument list for the command |
| `env` | no | Extra environment variables for the subprocess |
| `url` | one of | SSE/HTTP endpoint URL (remote transport) |
| `disabled` | no | Set to `true` to skip this server at startup |
| `optional` | no | Set to `true` to connect the server but leave its tools out of the default tool list; turn them on with `/toolset all mcp:<name>` or a toolset that names `mcp:<name>` |

To enable only a subset of servers, add `"disabled": true` to those you want to skip:

```json
{
  "mcpServers": {
    "memory": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"] },
    "time":   { "command": "uvx", "args": ["mcp-server-time"], "disabled": true }
  }
}
```

Disabled servers appear in `/mcp` output with status `disabled` so you can see what is configured without connecting it.

### Tool namespacing

MCP tool names are prefixed with their server name using `__` as a separator: `servername__toolname`. This prevents collisions between built-in tools and between different servers.

> **Note:** Server names must not contain `__` — it is reserved as the tool namespace separator.

### Startup behaviour

- All servers connect concurrently at startup.
- Failed connections are logged and skipped — the agent starts normally with whichever servers connected successfully.
- All connections are gracefully shut down when the process exits.

### Docker

The image does not include Node.js, so `npx`-based servers need it installed first (`uvx`-based servers work out of the box):

```bash
docker compose exec anotherbot sh -c "apt-get update && apt-get install -y nodejs npm"
```

This lasts until the container is recreated.

Mount `mcp_servers.json` into the container's data directory:

```bash
docker run ... \
  -v /path/to/mcp_servers.json:/data/mcp_servers.json \
  -v anotherbot-data:/data \
  anotherbot
```

## Docker

### Docker Compose (easiest)

```bash
cp app/.env.example .env      # set LLM_API_KEY and any channel tokens
docker compose up -d --build
docker compose logs -f        # follow output
```

Then open `http://localhost:8765/` and log in with your `WEB_PASSWORD`. If `.env` doesn't set one, compose uses the default `botpassword` — change it before exposing the port beyond your machine. `compose.yaml` passes your `.env` into the container and keeps data in the `anotherbot-data` volume. `WEBSOCKET_HOST` and `ANOTHERBOT_HOME` are always forced to `0.0.0.0` and `/data`, so local-dev values in `.env` don't break the container. Setting `WEBSOCKET_PORT` in `.env` changes both the port the app listens on and the published port.

To add MCP servers, copy the file into the volume: `docker compose cp mcp_servers.json anotherbot:/data/`, then run `docker compose restart`.

### Build

```bash
docker build -t anotherbot .
```

### Run — Web UI

**All flags inline:**
```bash
docker run -d \
  -e LLM_API_KEY=sk-... \
  -e WEB_PASSWORD=pick-a-long-password \
  -e WEBSOCKET_HOST=0.0.0.0 \
  -e WEBSOCKET_PORT=8765 \
  -p 8765:8765 \
  -v anotherbot-data:/data \
  anotherbot
```

**Using `export` first (keeps the run command clean):**
```bash
export LLM_API_KEY=sk-...
export WEB_PASSWORD=pick-a-long-password
export WEBSOCKET_HOST=0.0.0.0
export WEBSOCKET_PORT=8765

docker run -d \
  -e LLM_API_KEY \
  -e WEB_PASSWORD \
  -e WEBSOCKET_HOST \
  -e WEBSOCKET_PORT \
  -p 8765:8765 \
  -v anotherbot-data:/data \
  anotherbot
```

Then open `http://localhost:8765/` in a browser. `WEBSOCKET_HOST=0.0.0.0` is required — the default `127.0.0.1` is the container's own loopback and is not reachable via Docker port mapping.

### Run — Telegram

```bash
docker run -d \
  -e LLM_API_KEY=sk-... \
  -e TELEGRAM_BOT_TOKEN=123:abc... \
  -e TELEGRAM_ALLOW_FROM=123456789 \
  -v anotherbot-data:/data \
  anotherbot
```

### Run — Discord

```bash
docker run -d \
  -e LLM_API_KEY=sk-... \
  -e DISCORD_BOT_TOKEN=your-discord-token \
  -e DISCORD_ALLOW_FROM=123456789 \
  -v anotherbot-data:/data \
  anotherbot
```

### Run — Slack

```bash
docker run -d \
  -e LLM_API_KEY=sk-... \
  -e SLACK_BOT_TOKEN=xoxb-... \
  -e SLACK_APP_TOKEN=xapp-... \
  -e SLACK_ALLOW_FROM=U123ABC \
  -v anotherbot-data:/data \
  anotherbot
```

### Run — all channels at once

```bash
export LLM_API_KEY=sk-...
export TELEGRAM_BOT_TOKEN=123:abc...
export TELEGRAM_ALLOW_FROM=123456789
export DISCORD_BOT_TOKEN=your-discord-token
export WEB_PASSWORD=pick-a-long-password
export WEBSOCKET_HOST=0.0.0.0
export WEBSOCKET_PORT=8765

docker run -d \
  -e LLM_API_KEY \
  -e TELEGRAM_BOT_TOKEN \
  -e TELEGRAM_ALLOW_FROM \
  -e DISCORD_BOT_TOKEN \
  -e WEB_PASSWORD \
  -e WEBSOCKET_HOST \
  -e WEBSOCKET_PORT \
  -p 8765:8765 \
  -v anotherbot-data:/data \
  anotherbot
```

### Environment variables

| Env var | Required | Description |
|---|---|---|
| `LLM_API_KEY` | **yes** | OpenRouter / OpenAI-compatible API key |
| `WEBSOCKET_HOST` | — | Bind host for web UI (use `0.0.0.0` in Docker; default: `127.0.0.1`) |
| `WEBSOCKET_PORT` | — | Port for web UI and WebSocket (default: `8765`) |
| `WEB_PASSWORD` | for web UI | Web UI login password. The image binds to `0.0.0.0`, so without it the web channel is disabled |
| `TELEGRAM_BOT_TOKEN` | — | Telegram bot token from @BotFather |
| `TELEGRAM_ALLOW_FROM` | — | Comma-separated Telegram user IDs (empty = allow all) |
| `DISCORD_BOT_TOKEN` | — | Discord bot token from developer portal |
| `DISCORD_ALLOW_FROM` | — | Comma-separated Discord user IDs (empty = allow all) |
| `SLACK_BOT_TOKEN` | — | Slack bot token (`xoxb-...`) |
| `SLACK_APP_TOKEN` | — | Slack app-level token (`xapp-...`) with `connections:write`, for Socket Mode |
| `SLACK_ALLOW_FROM` | — | Comma-separated Slack user IDs (empty = deny all) |
| `LLM_BASE_URL` | no | API base URL (default: `https://openrouter.ai/api/v1`) |
| `LLM_MODEL` | no | Model string (default: `deepseek/deepseek-v4.1-flash`) |
| `MAX_ITERATIONS` | no | Max agentic loop iterations (default: `250`) |
| `ANOTHERBOT_HOME` | no | Data directory for DB and workspace (default: `/data` in container) |

At least one channel must be usable or the server will exit: the web UI (`WEBSOCKET_HOST` plus `WEB_PASSWORD` in Docker), `TELEGRAM_BOT_TOKEN`, `DISCORD_BOT_TOKEN`, or `SLACK_BOT_TOKEN` plus `SLACK_APP_TOKEN`. The image always sets `WEBSOCKET_HOST=0.0.0.0`; a bot-only container without `WEB_PASSWORD` just logs that the web channel is disabled.

The `/data` volume persists the SQLite database, logs and workspace across restarts. Instead of `-e` flags you can put a `.env` file in the volume (`/data/.env`) or use `docker run --env-file .env`; variables passed with `-e` take precedence. `.env` files are excluded from the image by `.dockerignore`.

## Skills

A skill is a folder with a `SKILL.md`: a short frontmatter block, then instructions the agent follows, plus optional scripts or reference files next to it.

```markdown
---
name: release-notes
description: Write release notes from the git log since the last tag, in our house style.
---
# Release notes
1. Find the last tag with git_log …
```

- Built-in skills live in `app/skills/`: `browser` (headless Chromium via Playwright; `scripts/snapshot.py` for quick page text/screenshots/PDFs), `code-review`, `planning` and `long-tasks`.
- Add your own under `$ANOTHERBOT_HOME/skills/<name>/SKILL.md` (default `~/.anotherbot/skills/`). A user skill with the same name replaces the built-in one. No restart needed.
- `name` is lowercase letters, digits and `-`; `description` is one line (max 300 characters) saying what the skill does and when to use it — it is all the model sees until it loads the skill.
- Only names and descriptions go into the system prompt; the agent calls `use_skill(name)` to load the full text when a request matches.
- `/skills` lists them; `/<name> [request]` runs one directly on any channel (registered commands such as `/new` take precedence over a skill with the same name).

## Roadmap

- **Email Support**: IMAP/SMTP integration for reading and sending emails, attachment handling, and mailbox management
- **Slack Integration**: Slack app with interactive messages, modals, and workspace management
- **WhatsApp Support**: WhatsApp Business API integration via providers like Twilio or MessageBird
- **Anthropic OAuth**: Direct integration with Claude API using OAuth 2.0
- **Codex OAuth**: OpenAI Codex API authentication
- **GitHub OAuth**: Access to repositories, issues, and GitHub Actions
- **Gemini OAuth**: Google Gemini API authentication with Google Cloud credentials
- **More Skills**: Email (IMAP/SMTP), benchmarking, data analysis (Pandas, NumPy), document processing (PDF, DOCX), and media manipulation
- **Web Dashboard**: Admin interface for monitoring agents, configuring channels, and viewing analytics

## Testing

```bash
# All tests
uv run pytest

# Single file
uv run pytest tests/test_agent.py

# Integration tests
uv run pytest tests/integration/

# With coverage
uv run pytest --cov=app --cov-report=term-missing
```

Unit tests mock `app.cli_agent.Client` and `app.cli_agent.load_system_context` (see `tests/test_startup.py`). Integration tests mock only the OpenAI HTTP client and run the full pipeline including `main()` and argparse.

## Adding New Tools

Tools use a class-based system with the `Tool` abstract base class (`app/tools/tool.py`).

1. Create `app/tools/my_tool.py` subclassing `Tool`
2. Register in `app/tool_calls.py` `tool_registry`

```python
from .tool import Tool

class MyTool(Tool):
    @staticmethod
    def spec() -> dict:
        return {
            "type": "function",
            "function": {
                "name": "my_tool",
                "description": "...",
                "parameters": {
                    "type": "object",
                    "properties": {"param": {"type": "string", "description": "..."}},
                    "required": ["param"]
                }
            }
        }

    @staticmethod
    def call(param: str) -> str:
        return "result"
```

## Author

Rikul Patel <rikulpatel@gmail.com>
