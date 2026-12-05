from datetime import date

import pytest

import app.nudge as nudge_mod
from app.db import get_conn
from app.models import get_thread, mark_nudged, set_pending_fill, set_snooze


def test_due_medication_gets_nudged(settings, one_med, monkeypatch):
    sent = []
    monkeypatch.setattr(nudge_mod, "load_medications", lambda s: [one_med])
    monkeypatch.setattr(nudge_mod, "send_sms", lambda s, body: sent.append(body))
    monkeypatch.setattr(nudge_mod, "local_today", lambda s: one_med.nudge_date)

    nudged = nudge_mod.run_nudge_check(settings)

    assert nudged == [one_med.med_key]
    assert len(sent) == 1
    assert one_med.med in sent[0]

    with get_conn(str(settings.db_file)) as conn:
        row = conn.execute("SELECT state FROM threads WHERE med_key = ?", (one_med.med_key,)).fetchone()
        assert row["state"] == "AWAITING_REPLY"


def test_not_yet_due_is_skipped(settings, one_med, monkeypatch):
    sent = []
    monkeypatch.setattr(nudge_mod, "load_medications", lambda s: [one_med])
    monkeypatch.setattr(nudge_mod, "send_sms", lambda s, body: sent.append(body))
    monkeypatch.setattr(nudge_mod, "local_today", lambda s: date(2026, 1, 1))

    nudged = nudge_mod.run_nudge_check(settings)
    assert nudged == []
    assert sent == []


def test_snoozed_medication_stays_quiet_until_date(settings, one_med, monkeypatch):
    with get_conn(str(settings.db_file)) as conn:
        set_snooze(conn, one_med.med_key, date(2026, 9, 1))

    sent = []
    monkeypatch.setattr(nudge_mod, "load_medications", lambda s: [one_med])
    monkeypatch.setattr(nudge_mod, "send_sms", lambda s, body: sent.append(body))
    monkeypatch.setattr(nudge_mod, "local_today", lambda s: one_med.nudge_date)

    nudged = nudge_mod.run_nudge_check(settings)
    assert nudged == []
    assert sent == []


def test_already_awaiting_reply_is_not_re_nudged(settings, one_med, monkeypatch):
    with get_conn(str(settings.db_file)) as conn:
        mark_nudged(conn, one_med.med_key)

    sent = []
    monkeypatch.setattr(nudge_mod, "load_medications", lambda s: [one_med])
    monkeypatch.setattr(nudge_mod, "send_sms", lambda s, body: sent.append(body))
    monkeypatch.setattr(nudge_mod, "local_today", lambda s: one_med.nudge_date)

    nudged = nudge_mod.run_nudge_check(settings)
    assert nudged == []
    assert sent == []


def test_sheet_validation_error_alerts_owner_instead_of_crashing(settings, monkeypatch):
    from app.sheet import SheetValidationError

    def _raise(s):
        raise SheetValidationError(["row 2: bad status"])

    sent = []
    monkeypatch.setattr(nudge_mod, "load_medications", _raise)
    monkeypatch.setattr(nudge_mod, "send_sms", lambda s, body: sent.append(body))

    nudged = nudge_mod.run_nudge_check(settings)
    assert nudged == []
    assert len(sent) == 1
    assert "bad status" in sent[0]


def test_sheet_unreachable_alerts_owner_instead_of_crashing(settings, monkeypatch):
    def _raise(s):
        raise ConnectionError("Google Sheets API is down")

    sent = []
    monkeypatch.setattr(nudge_mod, "load_medications", _raise)
    monkeypatch.setattr(nudge_mod, "send_sms", lambda s, body: sent.append(body))

    nudged = nudge_mod.run_nudge_check(settings)
    assert nudged == []
    assert len(sent) == 1
    assert "couldn't reach" in sent[0].lower()


def _run_on(settings, monkeypatch, med, today):
    monkeypatch.setattr(nudge_mod, "load_medications", lambda s: [med])
    monkeypatch.setattr(nudge_mod, "send_sms", lambda s, body: None)
    monkeypatch.setattr(nudge_mod, "local_today", lambda s: today)
    return nudge_mod.run_nudge_check(settings)


def test_pending_fill_confirmation_is_not_overwritten(settings, one_med, monkeypatch):
    with get_conn(str(settings.db_file)) as conn:
        set_pending_fill(conn, one_med.med_key, one_med.nudge_date)

    assert _run_on(settings, monkeypatch, one_med, one_med.nudge_date) == []


def test_unanswered_reminder_from_an_earlier_cycle_does_not_block(settings, one_med, monkeypatch):
    with get_conn(str(settings.db_file)) as conn:
        mark_nudged(conn, one_med.med_key)
        conn.execute("UPDATE threads SET first_nudged_at = '2026-01-01 15:00:00'")

    assert _run_on(settings, monkeypatch, one_med, one_med.nudge_date) == [one_med.med_key]


def test_failed_send_keeps_earlier_nudges(settings, one_med, monkeypatch):
    second = one_med.model_copy(update={"med": "Metformin"})
    sent = []

    def send(s, body):
        if sent:
            raise ConnectionError("Telnyx down")
        sent.append(body)

    monkeypatch.setattr(nudge_mod, "load_medications", lambda s: [one_med, second])
    monkeypatch.setattr(nudge_mod, "send_sms", send)
    monkeypatch.setattr(nudge_mod, "local_today", lambda s: one_med.nudge_date)

    with pytest.raises(ConnectionError):
        nudge_mod.run_nudge_check(settings)
    with get_conn(str(settings.db_file)) as conn:
        assert get_thread(conn, one_med.med_key).state == "AWAITING_REPLY"


def test_abandoned_fill_confirmation_does_not_block_the_next_cycle(settings, one_med, monkeypatch):
    with get_conn(str(settings.db_file)) as conn:
        set_pending_fill(conn, one_med.med_key, one_med.last_filled)

    assert _run_on(settings, monkeypatch, one_med, one_med.nudge_date) == [one_med.med_key]
