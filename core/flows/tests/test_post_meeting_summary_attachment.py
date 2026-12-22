"""THE SUMMARY TRAVELS AS A FILE — every post-meeting mail that carries the report carries it again as
`summary-<title>-<id>.md`: the meeting's title, its date, everyone who spoke, and the report (which
ends in its Action items).

Five properties:

  1. THE ORGANISER GETS TWO FILES — the transcript `.txt` and the summary `.md`.
  2. WHO SPOKE IS READ FROM THE TRANSCRIPT, once each, in the order they first spoke — never from
     the report, so the list is complete whatever the report chose to mention.
  3. EVERY WORKSPACE MEMBER AND EVERY ATTENDEE GETS THE SAME SUMMARY BYTES; attendees get no
     transcript file.
  4. A TRANSCRIPT WE CANNOT READ COSTS THE SUMMARY ITS SPEAKERS LINE AND NOTHING ELSE.
  5. NO REPORT, NO SUMMARY — the no-agents mail says the meeting was recorded and attaches no
     summary of something nobody wrote.

Offline like the rest of the suite: no network, no clock, no SMTP.
"""
from __future__ import annotations

import json

import flows_defs.production as production
import flows_steps.mailtext as mailtext
import flows_steps.meeting as meeting
import flows_steps.notify as notify_mod
import pytest
from flows import Done, Reaction, Registry, StepCtx, StepError

from test_link_loop import FakeChannel, FakeScaffolds, _StubDB

WS = "team-notes"
ORGANISER, MEMBER, BEN, CARA = "anna@bank.test", "dan@bank.test", "ben@bank.test", "cara@bank.test"
# 1700003600 = 2023-11-14 23:13:20 UTC; `start` in refs + no timezone keeps the date offline.
REFS = {"uid": "7", "organizer": ORGANISER, "title": "Pilot sync", "meeting_id": 97,
        "start": 1_700_003_600.0,
        "participants": [ORGANISER, BEN, CARA, "out@other.test"]}
REPORT = ("We agreed to ship.\n\n## Decided\n- ship it\n\n---\n\n## Action items\n"
          "- [[Ben]] — write the migration doc (Friday)\n- Unassigned — book the review\n")
PRIOR = {"process_meeting": {"report": REPORT, "group": "", "room_read": []}}
SPEAKERS = ["Anna", "Ben", "Speaker 2"]
SUMMARY = "summary-pilot-sync-97.md"
TRANSCRIPT = "transcript-pilot-sync-97.txt"
ROSTER = [{"subject": "7", "role": "owner", "email": ORGANISER},
          {"subject": "8", "role": "contributor", "email": MEMBER}]


@pytest.fixture(autouse=True)
def scaffolds(monkeypatch):
    fake = FakeScaffolds()
    monkeypatch.setattr(production, "mint_scaffold", fake)
    return fake


def _ctx(refs: dict, prior: dict | None = None) -> StepCtx:
    r = Reaction("rid", "sid", "e", refs, "f", 1, "step", "running", 1, 0.0, None, None, None)
    return StepCtx(reaction=r, effect_key="rid:step", prior=prior or {},
                   clock_now=1_700_000_000.0, scratch={}, flow=None)


def _rig(monkeypatch, *, bound=None, speakers=SPEAKERS, transcript="[00:00:01] Anna: hello\n"):
    """`bound` is the meeting's `data.workspace_id`; `speakers` / `transcript` are what the
    transcript reads answer (None = unreadable)."""
    reg = Registry()
    production.build(reg, _StubDB())
    ch = FakeChannel()
    notify_mod.use(ch)

    def read(uid, path, slug=None):
        if slug == "_global":
            return "# Acme Bank\n\nthe org handbook" if path == "README.md" else None
        if path == "policy/members.json" and slug == WS:
            return json.dumps(ROSTER)
        return None

    monkeypatch.setattr(production, "ws_file", read)
    monkeypatch.setattr(mailtext, "ws_file", read)
    monkeypatch.setattr(production, "setting",
                        lambda uid, key: "" if key == "timezone" else True)
    row = {"id": 97, **({"data": {"workspace_id": bound}} if bound else {})}
    monkeypatch.setattr(production.mt, "meeting_row", lambda uid, mid, native=None: row)
    monkeypatch.setattr(production.mt, "mint_transcript_share",
                        lambda uid, m, email, expires_in_sec=30 * 86400: f"97.tok-{email}")
    monkeypatch.setattr(production.mt, "transcript_speakers", lambda uid, mid: speakers)
    monkeypatch.setattr(production.mt, "transcript_document",
                        lambda uid, mid, title="": transcript)
    return reg, ch


def teardown_function():
    notify_mod.use(None)


def _files(msg) -> dict:
    return {name: (data, mime) for name, data, mime in msg["attachments"]}


def _summary(msg) -> str:
    data, mime = _files(msg)[SUMMARY]
    assert mime == "text/markdown"
    return data.decode("utf-8")


# ── 1 · the organiser gets the transcript and the summary ────────────────────────────────────
def test_the_organisers_mail_carries_the_transcript_and_the_summary(monkeypatch):
    reg, ch = _rig(monkeypatch)
    out = reg.steps["email_minutes"](_ctx(dict(REFS), PRIOR))
    assert isinstance(out, Done)

    (msg,) = ch.sent
    assert msg["to"] == ORGANISER
    assert set(_files(msg)) == {TRANSCRIPT, SUMMARY}
    text = _summary(msg)
    assert text.startswith("# Pilot sync\n\n**Date:** 2023-11-14 23:13")
    assert "**Speakers:** Anna, Ben, Speaker 2" in text
    # the report as a person reads it — wikilinks flattened — with its Action items intact
    assert "## Action items\n- Ben — write the migration doc (Friday)" in text
    assert "[[" not in text


# ── 2 · who spoke comes from the transcript ──────────────────────────────────────────────────
def test_speakers_are_named_once_each_in_the_order_they_first_spoke(monkeypatch):
    body = {"segments": [
        {"start": 9, "speaker": "Ben", "text": "later", "completed": True},
        {"start": 1, "speaker": "Anna", "text": "first"},
        {"start": 5, "speaker": "Ben", "text": "second"},
        {"start": 6, "speaker": "Zed", "text": "a draft", "completed": False},
        {"start": 7, "speaker": "Quiet", "text": "   "},
        {"start": 8, "speaker": None, "text": "who?"},
        {"start": 10, "speaker": "Anna", "text": "again"},
    ]}
    monkeypatch.setattr(meeting, "meetings_door", lambda: "http://meetings")
    monkeypatch.setattr(meeting, "door_headers", lambda uid: {})
    monkeypatch.setattr(meeting, "http", lambda *a, **k: (200, body))
    assert meeting.transcript_speakers("7", 97) == ["Anna", "Ben", "Unknown"]


def test_an_unreadable_transcript_has_no_speakers_rather_than_an_empty_list(monkeypatch):
    def refuse(*a, **k):
        raise StepError("down", retryable=True)
    monkeypatch.setattr(meeting, "meetings_door", lambda: "http://meetings")
    monkeypatch.setattr(meeting, "door_headers", lambda uid: {})
    monkeypatch.setattr(meeting, "http", refuse)
    assert meeting.transcript_speakers("7", 97) is None


# ── 3 · the same summary reaches the group and the room ──────────────────────────────────────
def test_every_workspace_member_gets_the_same_two_files(monkeypatch):
    reg, ch = _rig(monkeypatch, bound=WS)
    reg.steps["email_minutes"](_ctx(dict(REFS), PRIOR))

    assert sorted(m["to"] for m in ch.sent) == sorted([ORGANISER, MEMBER])
    assert len({tuple(m["attachments"]) for m in ch.sent}) == 1
    assert set(_files(ch.sent[0])) == {TRANSCRIPT, SUMMARY}


def test_every_attendee_gets_the_summary_and_not_the_transcript(monkeypatch):
    reg, ch = _rig(monkeypatch)
    out = reg.steps["email_attendees"](_ctx(dict(REFS), PRIOR))
    assert out.result["sent"] == 2

    assert sorted(m["to"] for m in ch.sent) == [BEN, CARA]
    for msg in ch.sent:
        assert set(_files(msg)) == {SUMMARY}
    assert len({m["attachments"][0][1] for m in ch.sent}) == 1


def test_the_attendees_summary_is_the_organisers_summary(monkeypatch):
    reg, ch = _rig(monkeypatch)
    reg.steps["email_minutes"](_ctx(dict(REFS), PRIOR))
    reg.steps["email_attendees"](_ctx(dict(REFS), PRIOR))
    assert len({_summary(m) for m in ch.sent}) == 1


# ── 4 · an unreadable transcript costs the Speakers line only ────────────────────────────────
def test_an_unreadable_transcript_still_mails_the_summary_without_speakers(monkeypatch, caplog):
    reg, ch = _rig(monkeypatch, speakers=None, transcript=None)
    out = reg.steps["email_minutes"](_ctx(dict(REFS), PRIOR))
    assert isinstance(out, Done)

    (msg,) = ch.sent
    assert set(_files(msg)) == {SUMMARY}
    text = _summary(msg)
    assert "Speakers" not in text
    assert "## Action items" in text
    assert "speakers of meeting 97 unreadable" in caplog.text


# ── 5 · no report, no summary ────────────────────────────────────────────────────────────────
def test_with_no_report_there_is_no_summary_file(monkeypatch):
    reg, ch = _rig(monkeypatch)
    prior = {"process_meeting": {"outcome": "skipped", "skipped": "agent:not_present"}}
    reg.steps["email_minutes"](_ctx(dict(REFS), prior))

    (msg,) = ch.sent
    assert msg["subject"].startswith("Recorded:")
    assert set(_files(msg)) == {TRANSCRIPT}
