import logging
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from app.config import Settings
from app.db import get_conn
from app.followup import next_followup_time, now_utc
from app.models import Medication, Thread, get_thread, log_message, mark_nudged
from app.sheet import SheetValidationError, load_medications
from app.sms import send_sms

logger = logging.getLogger(__name__)


def local_today(settings: Settings) -> date:
    return datetime.now(ZoneInfo(settings.timezone)).date()


def _from_earlier_cycle(settings: Settings, thread: Thread, med: Medication) -> bool:
    """Whether the open reminder predates the current refill cycle (the Sheet has moved on, or
    the last cycle was never answered), so it must not block a new one."""
    if thread.first_nudged_at is None:
        return False
    nudged_on = thread.first_nudged_at.replace(tzinfo=UTC).astimezone(ZoneInfo(settings.timezone)).date()
    return nudged_on < med.nudge_date


def run_nudge_check(settings: Settings) -> list[str]:
    """Checks every active medication against its nudge date and texts any that are due.

    Returns the list of med_keys nudged, mainly for tests/manual runs.
    """
    try:
        meds = load_medications(settings)
    except SheetValidationError as e:
        logger.error("Sheet validation failed, skipping nudge check: %s", e.row_errors)
        errors = "; ".join(e.row_errors)
        send_sms(settings, f"⚠️ Your med sheet has bad rows, fix and I'll retry tomorrow:\n{errors}")
        return []
    except Exception:
        logger.exception("Failed to load the Sheet (not a validation error) — skipping nudge check")
        send_sms(settings, "⚠️ Couldn't reach your med sheet just now — I'll retry tomorrow.")
        return []

    today = local_today(settings)
    nudged: list[str] = []

    with get_conn(str(settings.db_file)) as conn:
        for med in meds:
            thread = get_thread(conn, med.med_key)

            if thread is not None and thread.state == "SNOOZED" and thread.snooze_until:
                if today < thread.snooze_until:
                    continue
            if thread is not None and thread.state == "AWAITING_REPLY":
                if not _from_earlier_cycle(settings, thread, med):
                    continue  # already nudged, waiting on a reply
            if thread is not None and thread.state == "CALLING":
                continue
            if thread is not None and thread.state == "AWAITING_FILL_CONFIRMATION":
                # Stay quiet only while the unconfirmed fill date would still cover today.
                claimed = med.model_copy(update={"last_filled": thread.pending_fill_date})
                if not claimed.is_due(today):
                    continue

            if not med.is_due(today):
                continue

            body = (
                f"{med.med} {med.dose} runs out around {med.runs_out.isoformat()}. "
                f"Want me to call {med.prescriber} for a refill? Reply or ask a question anytime."
            )
            send_sms(settings, body)
            log_message(conn, med.med_key, "out", body)
            mark_nudged(conn, med.med_key, next_followup_time(settings, now_utc()))
            conn.commit()  # the text is out; a later failure must not undo the record of it
            nudged.append(med.med_key)

    return nudged
