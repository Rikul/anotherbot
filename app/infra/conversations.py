"""Named conversations: create, list, load, rename, fork and export chat histories."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from ..config import APP_DB, PROJECT_HOME, get_db_connection
from .app_logging import log

# Columns returned by get()/get_last()/get_last_for_cwd(), in order.
_CONV_COLS = (
    "id",
    "name",
    "channel",
    "parent_id",
    "created_at",
    "updated_at",
    "cwd",
    "last_channel",
)
_SELECT_CONV = f"SELECT {', '.join(_CONV_COLS)} FROM conversations"


def _conv_row(row) -> dict | None:
    return None if row is None else dict(zip(_CONV_COLS, row))


def current_dir() -> str | None:
    """The process's working directory, recorded as a conversation's ``cwd``;
    ``None`` if it can't be read (e.g. it was deleted)."""
    try:
        return os.getcwd()
    except OSError:
        return None


def _add_text_column(conn, table: str, column: str) -> None:
    """``ALTER TABLE … ADD COLUMN`` that tolerates the column already existing:
    another process starting on the same older database may have added it
    between our ``PRAGMA table_info`` and this call."""
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise


# "<base> (fork)" or "<base> (fork N)"; group 1 is the base, group 2 is N.
_FORK_SUFFIX = re.compile(r"^(.*) \(fork(?: (\d+))?\)$")


@contextlib.contextmanager
def _fk_conn(db_path: Path):
    """sqlite3 connection with FK constraints enforced."""
    conn = get_db_connection(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        with conn:
            yield conn
    finally:
        conn.close()


class ConversationStore:
    """SQLite store for conversations and the messages that belong to them.

    Uses the ``conversations`` table plus a ``conversation_id`` column on the
    ``messages`` table written by ``MessageHistory``. Methods that take a
    conversation ID work across channels (the web UI is an admin view).
    """

    def __init__(self, db_path: Path = APP_DB):
        self.db_path = db_path
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        now = datetime.now().isoformat()
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

            # Phase 1: DDL — idempotent CREATE TABLE/INDEX and optional ALTER TABLE
            with _fk_conn(self.db_path) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS conversations (
                        id         INTEGER PRIMARY KEY AUTOINCREMENT,
                        name       TEXT    NOT NULL DEFAULT 'New Conversation',
                        channel    TEXT    NOT NULL,
                        parent_id  INTEGER REFERENCES conversations(id),
                        created_at TEXT    NOT NULL,
                        updated_at TEXT    NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_conversations_channel
                    ON conversations(channel)
                """)
                # Where and through which channel the conversation was last
                # used (set by create() and touch()); NULL for older rows.
                conv_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(conversations)")
                }
                for col in ("cwd", "last_channel"):
                    if col not in conv_cols:
                        _add_text_column(conn, "conversations", col)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_conversations_cwd
                    ON conversations(cwd)
                """)
                # Ensure messages table exists (MessageHistory may not have run yet)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS messages (
                        id              INTEGER PRIMARY KEY AUTOINCREMENT,
                        channel         TEXT    NOT NULL,
                        role            TEXT    NOT NULL,
                        content         TEXT    NOT NULL,
                        timestamp       TEXT    NOT NULL,
                        est_tokens      INTEGER,
                        conversation_id INTEGER REFERENCES conversations(id)
                    )
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_messages_channel
                    ON messages(channel)
                """)
                # Guard: ALTER TABLE is not idempotent in SQLite; add index after column exists
                cols = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
                if "conversation_id" not in cols:
                    conn.execute(
                        "ALTER TABLE messages ADD COLUMN "
                        "conversation_id INTEGER REFERENCES conversations(id)"
                    )
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_messages_conversation_id
                    ON messages(conversation_id)
                """)
                # One row per agent turn, keyed by the turn's final assistant
                # message: the full message chain (tool calls, tool results,
                # reasoning) plus per-call model/usage/latency, as JSON.
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS trajectories (
                        message_id      INTEGER PRIMARY KEY REFERENCES messages(id),
                        conversation_id INTEGER REFERENCES conversations(id),
                        data            TEXT    NOT NULL,
                        created_at      TEXT    NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS idx_trajectories_conversation_id
                    ON trajectories(conversation_id)
                """)

            # Phase 2: Migration — BEGIN IMMEDIATE for concurrency safety.
            # The WHERE conversation_id IS NULL guard makes this re-entrant.
            mconn = get_db_connection(self.db_path, isolation_level=None)
            try:
                mconn.execute("PRAGMA foreign_keys = ON")
                mconn.execute("BEGIN IMMEDIATE")
                rows = mconn.execute(
                    "SELECT DISTINCT channel FROM messages WHERE conversation_id IS NULL"
                ).fetchall()
                for (channel,) in rows:
                    oldest = (
                        mconn.execute(
                            "SELECT MIN(timestamp) FROM messages "
                            "WHERE channel=? AND conversation_id IS NULL",
                            (channel,),
                        ).fetchone()[0]
                        or now
                    )
                    cid = mconn.execute(
                        "INSERT INTO conversations (name, channel, created_at, updated_at) "
                        "VALUES (?,?,?,?)",
                        ("History", channel, oldest, oldest),
                    ).lastrowid
                    mconn.execute(
                        "UPDATE messages SET conversation_id=? "
                        "WHERE channel=? AND conversation_id IS NULL",
                        (cid, channel),
                    )
                mconn.execute("COMMIT")
            except Exception:
                try:
                    mconn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass  # no transaction to roll back; re-raise the original error
                raise
            finally:
                mconn.close()

        except sqlite3.Error as e:
            log.error("ConversationStore schema error: %s", e)
            raise

    def create(
        self,
        channel: str,
        name: str = "New Conversation",
        parent_id: int = None,
        cwd: str | None = None,
    ) -> int:
        """Create a conversation for ``channel`` and return its ID (name trimmed to 80 chars).

        ``cwd`` is recorded as its working directory, and ``channel`` as the
        channel that last used it.
        """
        clean = name.strip()[:80] or "New Conversation"
        now = datetime.now().isoformat()
        with _fk_conn(self.db_path) as conn:
            cid = conn.execute(
                "INSERT INTO conversations (name, channel, parent_id, created_at, "
                "updated_at, cwd, last_channel) VALUES (?,?,?,?,?,?,?)",
                (clean, channel, parent_id, now, now, cwd, channel),
            ).lastrowid
        return cid

    def get(self, conversation_id: int) -> dict | None:
        """Return the conversation with this ID as a dict, or ``None`` if it doesn't exist."""
        with _fk_conn(self.db_path) as conn:
            row = conn.execute(
                f"{_SELECT_CONV} WHERE id=?", (conversation_id,)
            ).fetchone()
        return _conv_row(row)

    def get_last(self, channel: str) -> dict | None:
        """Return ``channel``'s most recently updated conversation, or ``None`` if it has none."""
        with _fk_conn(self.db_path) as conn:
            row = conn.execute(
                f"{_SELECT_CONV} WHERE channel=? ORDER BY updated_at DESC, id DESC LIMIT 1",
                (channel,),
            ).fetchone()
        return _conv_row(row)

    def get_last_for_cwd(self, cwd: str, channel: str) -> dict | None:
        """Return the most recently updated conversation last used in ``cwd``
        through ``channel``, or ``None`` if there is none.

        Matching ``last_channel`` (not the creating channel) keeps a
        conversation another channel is using now out, while one created
        elsewhere and then continued here still counts.
        """
        with _fk_conn(self.db_path) as conn:
            row = conn.execute(
                f"{_SELECT_CONV} WHERE cwd=? AND last_channel=? "
                "ORDER BY updated_at DESC, id DESC LIMIT 1",
                (cwd, channel),
            ).fetchone()
        return _conv_row(row)

    def list(self, channel: str | None = None) -> list[dict]:
        """List conversations, most recently updated first, with their message counts.

        Args:
            channel: only list this channel's conversations; ``None`` lists every channel's.
        """
        with _fk_conn(self.db_path) as conn:
            where, params = ("WHERE c.channel=?", (channel,)) if channel else ("", ())
            q = f"""SELECT c.id, c.name, c.parent_id, c.created_at, c.updated_at,
                COUNT(m.id) AS message_count, c.channel, c.cwd, c.last_channel
                FROM conversations c
                LEFT JOIN messages m ON m.conversation_id = c.id
                {where}
                GROUP BY c.id
                ORDER BY c.updated_at DESC, c.id DESC"""
            rows = conn.execute(q, params).fetchall()
        return [
            {
                "id": r[0],
                "name": r[1],
                "parent_id": r[2],
                "created_at": r[3],
                "updated_at": r[4],
                "message_count": r[5],
                "channel": r[6],
                "cwd": r[7],
                "last_channel": r[8],
            }
            for r in rows
        ]

    def rename(self, conversation_id: int, name: str, channel: str) -> None:
        """Rename a conversation (trimmed to 80 chars) and bump its ``updated_at``.

        ``channel`` is accepted for API compatibility but no longer checked.

        Raises:
            ValueError: if the conversation doesn't exist.
        """
        conv = self.get(conversation_id)
        if conv is None:
            raise ValueError(f"Conversation {conversation_id} not found")

        clean = name.strip()[:80] or "New Conversation"
        now = datetime.now().isoformat()
        with _fk_conn(self.db_path) as conn:
            conn.execute(
                "UPDATE conversations SET name=?, updated_at=? WHERE id=?",
                (clean, now, conversation_id),
            )

    def touch(
        self,
        conversation_id: int,
        *,
        cwd: str | None = None,
        channel: str | None = None,
    ) -> None:
        """Set the conversation's ``updated_at`` to now (moves it to the top of lists).

        A given ``cwd`` or ``channel`` is recorded as the working directory or
        the channel that last used it; ``None`` keeps the stored value.
        """
        now = datetime.now().isoformat()
        with _fk_conn(self.db_path) as conn:
            conn.execute(
                "UPDATE conversations SET updated_at=?, cwd=COALESCE(?, cwd), "
                "last_channel=COALESCE(?, last_channel) WHERE id=?",
                (now, cwd, channel, conversation_id),
            )

    @staticmethod
    def _fork_name(conn, name: str) -> str:
        """Name for a fork of ``name``: ``"<name> (fork)"``, then ``(fork 2)``, …

        Forking a fork numbers it rather than stacking suffixes, using the
        highest number already taken for that base name. The default name is
        kept as is, so an unnamed fork can still be auto-named later.
        """
        if name == "New Conversation":
            return name
        m = _FORK_SUFFIX.match(name)
        base = m.group(1) if m else name
        taken = 0
        for (existing,) in conn.execute("SELECT name FROM conversations"):
            em = _FORK_SUFFIX.match(existing)
            if em and em.group(1) == base:
                taken = max(taken, int(em.group(2) or 1))
        suffix = " (fork)" if taken == 0 else f" (fork {taken + 1})"
        return base[: 80 - len(suffix)].rstrip() + suffix

    def fork(self, conversation_id: int, channel: str) -> int:
        """Copy a conversation, its messages and their trajectories into a new
        conversation for ``channel``.

        The copy is named ``"<name> (fork)"`` (see ``_fork_name``).

        Returns:
            The new conversation's ID; its ``parent_id`` points at the original.

        Raises:
            ValueError: if the source conversation doesn't exist.
        """
        conv = self.get(conversation_id)
        if conv is None:
            raise ValueError(f"Conversation {conversation_id} not found")

        now = datetime.now().isoformat()
        with _fk_conn(self.db_path) as conn:
            new_id = conn.execute(
                "INSERT INTO conversations (name, channel, parent_id, created_at, "
                "updated_at, cwd, last_channel) VALUES (?,?,?,?,?,?,?)",
                (
                    self._fork_name(conn, conv["name"]),
                    channel,
                    conversation_id,
                    now,
                    now,
                    conv["cwd"],
                    channel,
                ),
            ).lastrowid
            rows = conn.execute(
                """SELECT m.role, m.content, m.timestamp, m.est_tokens, t.data,
                          t.created_at
                   FROM messages m LEFT JOIN trajectories t ON t.message_id = m.id
                   WHERE m.conversation_id=?
                   ORDER BY m.timestamp ASC, m.id ASC""",
                (conversation_id,),
            ).fetchall()
            for role, content, ts, est, traj, traj_at in rows:
                msg_id = conn.execute(
                    "INSERT INTO messages (channel, role, content, timestamp, "
                    "est_tokens, conversation_id) VALUES (?,?,?,?,?,?)",
                    (channel, role, content, ts, est, new_id),
                ).lastrowid
                if traj is not None:
                    conn.execute(
                        "INSERT INTO trajectories (message_id, conversation_id, data, "
                        "created_at) VALUES (?,?,?,?)",
                        (msg_id, new_id, traj, traj_at),
                    )
        return new_id

    def delete(self, conversation_id: int) -> dict:
        """Delete a conversation and its messages, in one transaction.

        Forks of it keep their own copied messages; their ``parent_id`` is
        cleared so the foreign key doesn't block the delete.

        Returns:
            The deleted conversation's row (as from ``get``).

        Raises:
            ValueError: if the conversation doesn't exist.
        """
        conv = self.get(conversation_id)
        if conv is None:
            raise ValueError(f"Conversation {conversation_id} not found")
        with _fk_conn(self.db_path) as conn:
            conn.execute(
                "UPDATE conversations SET parent_id=NULL WHERE parent_id=?",
                (conversation_id,),
            )
            conn.execute(
                "DELETE FROM trajectories WHERE conversation_id=? OR message_id IN "
                "(SELECT id FROM messages WHERE conversation_id=?)",
                (conversation_id, conversation_id),
            )
            conn.execute(
                "DELETE FROM messages WHERE conversation_id=?", (conversation_id,)
            )
            conn.execute("DELETE FROM conversations WHERE id=?", (conversation_id,))
        return conv

    def load_messages(
        self, conversation_id: int, limit: int = 1000, with_meta: bool = False
    ) -> list[dict]:
        """Return the conversation's last ``limit`` messages, oldest first.

        Each is a ``{"role": ..., "content": ...}`` dict (what the agent sends
        to the model). With ``with_meta`` (for the web UI) each also has its
        row ``id`` and ``has_trajectory``.
        """
        with _fk_conn(self.db_path) as conn:
            rows = conn.execute(
                "SELECT m.role, m.content, m.id, t.message_id IS NOT NULL "
                "FROM messages m LEFT JOIN trajectories t ON t.message_id = m.id "
                "WHERE m.conversation_id=? "
                "ORDER BY m.timestamp DESC, m.id DESC LIMIT ?",
                (conversation_id, limit),
            ).fetchall()
        if with_meta:
            return [
                {
                    "role": row[0],
                    "content": row[1],
                    "id": row[2],
                    "has_trajectory": bool(row[3]),
                }
                for row in reversed(rows)
            ]
        return [{"role": row[0], "content": row[1]} for row in reversed(rows)]

    def save_trajectory(
        self, message_id: int, conversation_id: int | None, data: dict
    ) -> None:
        """Store a turn's trajectory against its final assistant message row."""
        now = datetime.now().isoformat()
        with _fk_conn(self.db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO trajectories "
                "(message_id, conversation_id, data, created_at) VALUES (?,?,?,?)",
                (
                    message_id,
                    conversation_id,
                    json.dumps(data, ensure_ascii=False, default=str),
                    now,
                ),
            )

    def get_trajectory(self, message_id: int) -> dict | None:
        """Return the trajectory stored for this message, or ``None`` if there is none."""
        with _fk_conn(self.db_path) as conn:
            row = conn.execute(
                "SELECT data FROM trajectories WHERE message_id=?", (message_id,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def count_user_messages(self, conversation_id: int) -> int:
        """Return how many user messages the conversation has."""
        with _fk_conn(self.db_path) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id=? AND role='user'",
                (conversation_id,),
            ).fetchone()[0]

    def export_payload(self, conversation_id: int) -> tuple[str, dict]:
        """Build a conversation's JSON export without writing it anywhere.

        Returns:
            ``(filename, payload)``: the ``<id>-<slug>.json`` name (slug is
            ``[a-z0-9-]`` only) and the conversation row plus its messages.

        Raises:
            ValueError: if the conversation doesn't exist.
        """
        conv = self.get(conversation_id)
        if conv is None:
            raise ValueError(f"Conversation {conversation_id} not found")

        messages = self.load_messages(conversation_id)
        slug = (
            re.sub(r"[^a-z0-9-]", "", conv["name"].lower().replace(" ", "-"))[:40]
            or "conversation"
        )
        return f"{conversation_id}-{slug}.json", {**conv, "messages": messages}

    def export(self, conversation_id: int, channel: str) -> Path:
        """Write the conversation and its messages to ``PROJECT_HOME/conversations`` as JSON.

        ``channel`` is accepted for API compatibility but no longer checked.

        Returns:
            Path of the written ``<id>-<slug>.json`` file.

        Raises:
            ValueError: if the conversation doesn't exist.
        """
        filename, payload = self.export_payload(conversation_id)
        export_dir = PROJECT_HOME / "conversations"
        export_dir.mkdir(parents=True, exist_ok=True)
        path = export_dir / filename
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        return path
