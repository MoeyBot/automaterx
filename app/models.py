import re
from datetime import date, datetime, timedelta

from pydantic import BaseModel, field_validator


def slugify(med: str, dose: str) -> str:
    raw = f"{med}_{dose}".lower()
    return re.sub(r"[^a-z0-9]+", "_", raw).strip("_")


class Medication(BaseModel):
    med: str
    dose: str
    qty: int
    days_supply: int
    last_filled: date
    prescriber: str
    prescriber_phone: str
    phone_tree_hint: str = ""
    lead_days: int = 7
    status: str = "active"
    notes: str = ""

    @field_validator("status")
    @classmethod
    def _status_ok(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in {"active", "paused"}:
            raise ValueError(f"status must be 'active' or 'paused', got {v!r}")
        return v

    @property
    def med_key(self) -> str:
        return slugify(self.med, self.dose)

    @property
    def runs_out(self) -> date:
        return self.last_filled + timedelta(days=self.days_supply)

    @property
    def nudge_date(self) -> date:
        return self.runs_out - timedelta(days=self.lead_days)

    def is_due(self, today: date) -> bool:
        return self.status == "active" and today >= self.nudge_date


class Thread(BaseModel):
    med_key: str
    state: str = "IDLE"
    snooze_until: date | None = None
    last_nudged_at: datetime | None = None
    first_nudged_at: datetime | None = None
    next_followup_at: datetime | None = None
    followup_final_sent: bool = False
    pending_fill_date: date | None = None


def _row_to_thread(row) -> Thread:
    return Thread(
        med_key=row["med_key"],
        state=row["state"],
        snooze_until=date.fromisoformat(row["snooze_until"]) if row["snooze_until"] else None,
        last_nudged_at=datetime.fromisoformat(row["last_nudged_at"]) if row["last_nudged_at"] else None,
        first_nudged_at=datetime.fromisoformat(row["first_nudged_at"]) if row["first_nudged_at"] else None,
        next_followup_at=datetime.fromisoformat(row["next_followup_at"]) if row["next_followup_at"] else None,
        followup_final_sent=bool(row["followup_final_sent"]),
        pending_fill_date=date.fromisoformat(row["pending_fill_date"]) if row["pending_fill_date"] else None,
    )


def get_thread(conn, med_key: str) -> Thread | None:
    row = conn.execute("SELECT * FROM threads WHERE med_key = ?", (med_key,)).fetchone()
    if row is None:
        return None
    return _row_to_thread(row)


def upsert_thread_state(conn, med_key: str, state: str) -> None:
    conn.execute(
        """
        INSERT INTO threads (med_key, state, updated_at) VALUES (?, ?, datetime('now'))
        ON CONFLICT(med_key) DO UPDATE SET state = excluded.state, updated_at = datetime('now')
        """,
        (med_key, state),
    )


def mark_nudged(conn, med_key: str, next_followup_at: datetime | None = None) -> None:
    next_followup_str = next_followup_at.isoformat(sep=" ") if next_followup_at else None
    conn.execute(
        """
        INSERT INTO threads
            (med_key, state, last_nudged_at, first_nudged_at,
             next_followup_at, followup_final_sent, updated_at)
        VALUES (?, 'AWAITING_REPLY', datetime('now'), datetime('now'), ?, 0, datetime('now'))
        ON CONFLICT(med_key) DO UPDATE SET
            state = 'AWAITING_REPLY',
            last_nudged_at = datetime('now'),
            first_nudged_at = datetime('now'),
            next_followup_at = excluded.next_followup_at,
            followup_final_sent = 0,
            updated_at = datetime('now')
        """,
        (med_key, next_followup_str),
    )


def get_threads_due_for_followup(conn, now: datetime) -> list[Thread]:
    """AWAITING_REPLY threads whose next follow-up time has arrived and haven't hit the cap."""
    rows = conn.execute(
        """
        SELECT * FROM threads
        WHERE state = 'AWAITING_REPLY'
          AND followup_final_sent = 0
          AND next_followup_at IS NOT NULL
          AND next_followup_at <= ?
        """,
        (now.isoformat(sep=" "),),
    ).fetchall()
    return [_row_to_thread(row) for row in rows]


def set_next_followup_at(conn, med_key: str, next_at: datetime | None) -> None:
    """Reschedules the next follow-up without sending anything — used both right after a
    follow-up goes out and when an in-between reply (question/unclear) resets the clock."""
    conn.execute(
        """
        UPDATE threads
        SET last_nudged_at = datetime('now'), next_followup_at = ?, updated_at = datetime('now')
        WHERE med_key = ?
        """,
        (next_at.isoformat(sep=" ") if next_at else None, med_key),
    )


def mark_followup_final_sent(conn, med_key: str) -> None:
    conn.execute(
        "UPDATE threads SET followup_final_sent = 1, updated_at = datetime('now') WHERE med_key = ?",
        (med_key,),
    )


def set_pending_fill(conn, med_key: str, pending_date: date) -> None:
    conn.execute(
        """
        INSERT INTO threads (med_key, state, pending_fill_date, updated_at)
        VALUES (?, 'AWAITING_FILL_CONFIRMATION', ?, datetime('now'))
        ON CONFLICT(med_key) DO UPDATE SET
            state = 'AWAITING_FILL_CONFIRMATION',
            pending_fill_date = excluded.pending_fill_date,
            updated_at = datetime('now')
        """,
        (med_key, pending_date.isoformat()),
    )


def resolve_pending_fill(conn, med_key: str, new_state: str) -> None:
    conn.execute(
        """
        UPDATE threads SET state = ?, pending_fill_date = NULL, updated_at = datetime('now')
        WHERE med_key = ?
        """,
        (new_state, med_key),
    )


def set_snooze(conn, med_key: str, until: date) -> None:
    conn.execute(
        """
        INSERT INTO threads (med_key, state, snooze_until, updated_at)
        VALUES (?, 'SNOOZED', ?, datetime('now'))
        ON CONFLICT(med_key) DO UPDATE SET
            state = 'SNOOZED',
            snooze_until = excluded.snooze_until,
            updated_at = datetime('now')
        """,
        (med_key, until.isoformat()),
    )


def log_message(conn, med_key: str | None, direction: str, body: str) -> None:
    conn.execute(
        "INSERT INTO messages (med_key, direction, body) VALUES (?, ?, ?)",
        (med_key, direction, body),
    )


def get_active_thread(conn) -> Thread | None:
    """The thread an incoming reply with no other context should be attributed to.

    Prefers an open fill-date confirmation (the most specific thing the very next reply is
    answering), then a thread that's actively awaiting a decision, then falls back to whichever
    thread was touched most recently, so a bare question ("what's the dose again?") still
    resolves to the medication you were just talking about.
    """
    row = conn.execute(
        "SELECT * FROM threads WHERE state = 'AWAITING_FILL_CONFIRMATION' ORDER BY updated_at DESC LIMIT 1"
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM threads WHERE state = 'AWAITING_REPLY' ORDER BY last_nudged_at DESC LIMIT 1"
        ).fetchone()
    if row is None:
        row = conn.execute("SELECT * FROM threads ORDER BY updated_at DESC LIMIT 1").fetchone()
    if row is None:
        return None
    return _row_to_thread(row)


def recent_messages(conn, med_key: str, limit: int = 10) -> list[dict]:
    rows = conn.execute(
        "SELECT direction, body, created_at FROM messages WHERE med_key = ? ORDER BY id DESC LIMIT ?",
        (med_key, limit),
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


def create_call(conn, med_key: str, provider_call_sid: str) -> None:
    conn.execute(
        "INSERT INTO calls (med_key, provider_call_sid) VALUES (?, ?)",
        (med_key, provider_call_sid),
    )


def count_calls_since(conn, since: datetime) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM calls WHERE started_at >= ?",
        (since.isoformat(sep=" "),),
    ).fetchone()
    return row["n"]


def get_call(conn, provider_call_sid: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM calls WHERE provider_call_sid = ? ORDER BY id DESC LIMIT 1",
        (provider_call_sid,),
    ).fetchone()
    return dict(row) if row else None


def has_call_in_progress(conn, med_key: str) -> bool:
    # The one-hour limit stops a lost hangup webhook (e.g. a restart mid-call) from blocking retries forever.
    row = conn.execute(
        "SELECT 1 FROM calls WHERE med_key = ? AND ended_at IS NULL "
        "AND started_at > datetime('now', '-1 hour')",
        (med_key,),
    ).fetchone()
    return row is not None


def set_call_outcome(conn, provider_call_sid: str, outcome: str) -> None:
    """Sets an interim outcome (e.g. 'voicemail') while the call is still in progress."""
    conn.execute(
        "UPDATE calls SET outcome = ? WHERE provider_call_sid = ?",
        (outcome, provider_call_sid),
    )


def claim_call_finalization(conn, provider_call_sid: str) -> bool:
    """Atomically claims the right to finalize a call. False means someone already did.

    Two paths can reach a finished call: /voice/relay's `finally` block, and /voice/status's
    `call.hangup` handler (which is the only one that fires when the relay never connected at
    all). Stamping `ended_at` conditionally is what stops both from running — which would text
    the owner about the same call twice.
    """
    cur = conn.execute(
        "UPDATE calls SET ended_at = datetime('now') WHERE provider_call_sid = ? AND ended_at IS NULL",
        (provider_call_sid,),
    )
    return cur.rowcount > 0


def finish_call(conn, provider_call_sid: str, outcome: str, transcript: str, summary: str) -> None:
    conn.execute(
        """
        UPDATE calls
        SET outcome = ?, transcript = ?, summary = ?, ended_at = datetime('now')
        WHERE provider_call_sid = ?
        """,
        (outcome, transcript, summary, provider_call_sid),
    )
