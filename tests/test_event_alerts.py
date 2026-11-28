"""D9 new-event alerts: matching, notification rows, LINE push limits and failures.

No network and no database: rows go to the schema-checking in-memory Supabase of
`test_rpc_idempotency`, and the push is a recording fake or an `httpx.MockTransport`.
"""

import logging
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import httpx
import pytest

from app.core.config import get_settings
from app.core.time import KST
from app.services import event_alerts
from app.services.event_alerts import build_message, condition_matches, notify_events
from app.services.line_messaging import LinePushError, make_pusher
from pipelines import notify_new_events, run_seed
from tests.test_rpc_idempotency import _FakeSupabase

FAKE_TOKEN = "d9-fake-line-token-0123456789abcdef"
BASE = "https://front.example"

EVENT: dict[str, Any] = {
    "id": 1,
    "title": "신촌 겨울 축제",
    "title_ja": "新村ウィンターフェス",
    "category": "festival",
    "area": "mapo-seodaemun",
    "start_date": "2026-12-01T00:00:00+09:00",
    "end_date": "2026-12-03T23:59:00+09:00",
    "venue_name": "연세로",
    "venue_name_ja": "延世路",
}


def _cond(**fields: Any) -> dict[str, Any]:
    base = {"id": 1, "user_id": 1, "label_ja": "冬", "keywords": [], "notify_line": True}
    return {**base, **fields}


# ---- matching ------------------------------------------------------------------
def test_unset_fields_match_everything() -> None:
    assert condition_matches(_cond(), EVENT)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"category": "festival"}, True),
        ({"category": "exhibition"}, False),
        ({"area": "mapo-seodaemun"}, True),
        ({"area": "gangnam-songpa"}, False),
        ({"date_from": "2026-12-03"}, True),  # overlaps the last day
        ({"date_from": "2026-12-04"}, False),
        ({"date_to": "2026-12-01"}, True),  # overlaps the first day
        ({"date_to": "2026-11-30"}, False),
        ({"date_from": "2026-11-20", "date_to": "2026-12-10"}, True),
        ({"keywords": ["축제"]}, True),  # Korean title
        ({"keywords": ["ウィンター"]}, True),  # Japanese title
        ({"keywords": ["延世"]}, True),  # Japanese venue
        ({"keywords": ["WINTERFEST", "ウィンター"]}, True),  # any keyword
        ({"keywords": ["콘서트"]}, False),
        ({"companion": "together"}, True),  # not an event property: ignored
    ],
)
def test_each_field_alone(fields: dict[str, Any], expected: bool) -> None:
    assert condition_matches(_cond(**fields), EVENT) is expected


def test_keywords_ignore_case() -> None:
    event = {**EVENT, "title_ja": "Seoul Jazz Night"}
    assert condition_matches(_cond(keywords=["jazz"]), event)


def test_fields_combined_must_all_agree() -> None:
    good = {"category": "festival", "area": "mapo-seodaemun", "keywords": ["新村"]}
    assert condition_matches(_cond(**good, date_from="2026-12-02"), EVENT)
    assert not condition_matches(_cond(**good, date_from="2026-12-05"), EVENT)
    assert not condition_matches(_cond(**{**good, "area": "yongsan-yeouido"}), EVENT)


def test_message_names_label_japanese_title_and_dates() -> None:
    message = build_message(_cond(label_ja="週末フェス"), EVENT)
    assert message == (
        "保存した条件「週末フェス」に合う新しいイベント「新村ウィンターフェス」（12/1〜12/3）"
        "が追加されました。"
    )
    no_ja = build_message(_cond(), {**EVENT, "title_ja": None})
    assert "「신촌 겨울 축제」" in no_ja


# ---- rows and pushes -------------------------------------------------------------
class Recorder:
    def __init__(self, fail_for: set[str] | None = None) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail_for = fail_for or set()

    def __call__(self, to: str, text: str) -> None:
        if to in self.fail_for:
            raise LinePushError("LINE push failed: HTTP 500")
        self.sent.append((to, text))


@pytest.fixture
def db() -> _FakeSupabase:
    return _FakeSupabase()


def _user(db: _FakeSupabase, line_id: str | None) -> int:
    provider = "line" if line_id else "demo"
    row = db.seed("users", display_name="u", provider=provider, line_user_id=line_id)
    return row["id"]


def _event(db: _FakeSupabase, n: int, **fields: Any) -> dict[str, Any]:
    values = {
        "source": "curated",
        "external_id": f"d9-{n}",
        "title": f"행사 {n}",
        "title_ja": f"イベント{n}",
        "category": "festival",
        "area": "mapo-seodaemun",
        "start_date": "2026-12-01T00:00:00+09:00",
        "end_date": "2026-12-03T23:59:00+09:00",
        "venue_name": "연세로",
        **fields,
    }
    return db.seed("events", **values)


def _condition(db: _FakeSupabase, user_id: int, **fields: Any) -> dict[str, Any]:
    return db.seed("saved_conditions", user_id=user_id, label_ja="冬", **fields)


def _run(db: _FakeSupabase, events: list[dict[str, Any]], push: Any, **limits: int) -> Any:
    return notify_events(
        db,
        events,
        push=push,
        frontend_base_url=BASE,
        max_per_user=limits.get("per_user", 3),
        max_per_run=limits.get("per_run", 50),
    )


def test_rows_written_once_and_pushed_with_link(db: _FakeSupabase) -> None:
    user = _user(db, "Uline1")
    cond = _condition(db, user, category="festival")
    _condition(db, user, area="mapo-seodaemun")  # second match: still one row
    event = _event(db, 1)
    push = Recorder()

    counts = _run(db, [event], push)

    rows = db.rows("notifications")
    assert len(rows) == 1
    row = rows[0]
    assert (row["user_id"], row["event_id"], row["condition_id"]) == (user, event["id"], cond["id"])
    assert row["channel"] == "line"
    assert row["message_ja"] == build_message(cond, event)
    assert push.sent == [("Uline1", f"{row['message_ja']}\n{BASE}/notifications/{row['id']}")]
    assert counts.as_dict() == {"matched": 1, "written": 1, "pushed": 1, "skipped": 0, "failed": 0}

    again = _run(db, [event], push)
    assert len(db.rows("notifications")) == 1
    assert len(push.sent) == 1
    assert again.as_dict() == {"matched": 1, "written": 0, "pushed": 0, "skipped": 0, "failed": 0}


def test_notify_line_false_and_non_matching_conditions_write_nothing(db: _FakeSupabase) -> None:
    user = _user(db, "U1")
    _condition(db, user, notify_line=False)
    _condition(db, user, category="exhibition")
    counts = _run(db, [_event(db, 1)], Recorder())
    assert db.rows("notifications") == []
    assert counts.matched == 0


def test_guest_gets_a_row_but_no_push(db: _FakeSupabase) -> None:
    guest = _user(db, None)
    _condition(db, guest)
    push = Recorder()
    counts = _run(db, [_event(db, 1)], push)
    assert len(db.rows("notifications", user_id=guest)) == 1
    assert push.sent == []
    assert (counts.written, counts.pushed, counts.skipped) == (1, 0, 1)


def test_per_user_limit(db: _FakeSupabase) -> None:
    user = _user(db, "U1")
    _condition(db, user)
    events = [_event(db, n) for n in range(5)]
    push = Recorder()
    counts = _run(db, events, push, per_user=3)
    assert len(db.rows("notifications")) == 5
    assert len(push.sent) == 3
    assert (counts.pushed, counts.skipped) == (3, 2)


def test_per_run_limit(db: _FakeSupabase) -> None:
    for n in range(4):
        _condition(db, _user(db, f"U{n}"))
    events = [_event(db, n) for n in range(2)]
    push = Recorder()
    counts = _run(db, events, push, per_user=3, per_run=5)
    assert len(db.rows("notifications")) == 8
    assert len(push.sent) == 5
    assert (counts.pushed, counts.skipped) == (5, 3)


def test_push_failure_is_counted_and_the_run_goes_on(
    db: _FakeSupabase, caplog: pytest.LogCaptureFixture
) -> None:
    _condition(db, _user(db, "Ufail"))
    _condition(db, _user(db, "Uok"))
    push = Recorder(fail_for={"Ufail"})
    counts = _run(db, [_event(db, 1)], push)
    assert len(db.rows("notifications")) == 2
    assert [to for to, _ in push.sent] == ["Uok"]
    assert (counts.pushed, counts.failed) == (1, 1)
    assert "line push failed for notification" in caplog.text


def test_no_token_writes_rows_and_skips_the_push(db: _FakeSupabase) -> None:
    _condition(db, _user(db, "U1"))
    counts = _run(db, [_event(db, 1)], make_pusher(""))
    assert len(db.rows("notifications")) == 1
    assert (counts.written, counts.pushed, counts.skipped) == (1, 0, 1)


def test_dry_run_writes_and_sends_nothing(db: _FakeSupabase) -> None:
    _condition(db, _user(db, "U1"))
    event = _event(db, 1)
    push = Recorder()
    counts = notify_events(
        db,
        [event],
        push=push,
        frontend_base_url=BASE,
        max_per_user=3,
        max_per_run=50,
        dry_run=True,
    )
    assert db.rows("notifications") == []
    assert push.sent == []
    assert (counts.matched, counts.written, counts.pushed) == (1, 1, 0)


def test_token_never_appears_in_a_log_line(
    db: _FakeSupabase, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _condition(db, _user(db, "U1"))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": FAKE_TOKEN})

    push = make_pusher(FAKE_TOKEN, client=httpx.Client(transport=httpx.MockTransport(handler)))
    counts = _run(db, [_event(db, 1)], push)
    assert counts.failed == 1
    assert "HTTP 401" in caplog.text
    assert FAKE_TOKEN not in caplog.text


def test_new_events_since_uses_created_at(db: _FakeSupabase) -> None:
    old = _event(db, 1)
    db.tables["events"][0]["created_at"] = "2026-11-01T00:00:00+00:00"
    new = _event(db, 2)
    found = event_alerts.new_events_since(db, datetime(2026, 11, 28, 0, 0, tzinfo=KST))
    assert [e["id"] for e in found] == [new["id"]]
    assert old["id"] != new["id"]


def test_test_user_writes_one_row_and_pushes(db: _FakeSupabase) -> None:
    user = _user(db, "Uowner")
    event = _event(db, 1)
    push = Recorder()
    first = event_alerts.notify_test_user(db, user, event["id"], push=push, frontend_base_url=BASE)
    second = event_alerts.notify_test_user(db, user, event["id"], push=push, frontend_base_url=BASE)
    assert len(db.rows("notifications")) == 1
    assert first["created"] and not second["created"]
    assert first["pushed"] and second["pushed"]
    assert push.sent[0][1].endswith(f"/notifications/{first['notificationId']}")


# ---- entry points ----------------------------------------------------------------
@pytest.fixture
def hermetic(monkeypatch: pytest.MonkeyPatch, db: _FakeSupabase) -> Iterator[_FakeSupabase]:
    for name in ("SUPABASE_URL", "SEOUL_OPEN_API_KEY", "TOUR_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("LINE_MESSAGING_CHANNEL_ACCESS_TOKEN", "")
    get_settings.cache_clear()
    monkeypatch.setattr(run_seed, "get_supabase", lambda: db)
    monkeypatch.setattr(notify_new_events, "get_supabase", lambda: db)
    yield db
    get_settings.cache_clear()


def test_run_seed_notifies_for_events_it_created(
    hermetic: _FakeSupabase, capsys: pytest.CaptureFixture[str]
) -> None:
    db = hermetic
    _condition(db, _user(db, "U1"), keywords=["新村"])
    code = run_seed.main(
        ["--skip-popup", "--skip-curated", "--skip-translate", "--skip-seoul", "--skip-tour"]
    )
    out = capsys.readouterr().out
    assert code == run_seed.EXIT_OK
    # The demo event (新村) was created by this run, so it is new and matches.
    assert "line alerts: matched=1 written=1 pushed=0 skipped=1 failed=0" in out
    assert len(db.rows("notifications")) == 1


def test_run_seed_skip_notify_and_dry_run(
    hermetic: _FakeSupabase, capsys: pytest.CaptureFixture[str]
) -> None:
    flags = ["--skip-popup", "--skip-curated", "--skip-translate"]
    run_seed.main([*flags, "--skip-notify"])
    assert "line alerts: skipped (--skip-notify)" in capsys.readouterr().out
    run_seed.main([*flags, "--dry-run"])
    assert "line alerts (dry run)" in capsys.readouterr().out


def test_cli_since_dry_run_prints_counts(
    hermetic: _FakeSupabase, capsys: pytest.CaptureFixture[str]
) -> None:
    db = hermetic
    _condition(db, _user(db, "U1"))
    _event(db, 1)
    code = notify_new_events.main(["--since", "2026-01-01T00:00:00", "--dry-run"])
    assert code == notify_new_events.EXIT_OK
    assert "line alerts (dry run): matched=1 written=1" in capsys.readouterr().out
    assert db.rows("notifications") == []


def test_cli_test_user_without_token_writes_the_row(
    hermetic: _FakeSupabase, capsys: pytest.CaptureFixture[str]
) -> None:
    db = hermetic
    user = _user(db, "U1")
    event = _event(db, 1)
    code = notify_new_events.main(["--test-user", str(user), "--event", str(event["id"])])
    assert code == notify_new_events.EXIT_FAILED
    assert "pushed=False reason=no_token" in capsys.readouterr().out
    assert len(db.rows("notifications")) == 1


def test_env_example_lists_every_setting() -> None:
    """Every name the settings class reads appears in `.env.example`."""
    from pathlib import Path

    from app.core.config import PROJECT_ROOT, Settings

    text = Path(PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    names = {
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    missing = sorted(n.upper() for n in Settings.model_fields if n.upper() not in names)
    assert missing == []


def test_new_events_since_reads_every_page(
    db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(event_alerts, "PAGE_SIZE", 2)
    created = [_event(db, n)["id"] for n in range(5)]
    found = event_alerts.new_events_since(db, datetime(2026, 1, 1, tzinfo=KST))
    assert [e["id"] for e in found] == created


def test_existing_rows_are_found_across_id_chunks(
    db: _FakeSupabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(event_alerts, "ID_CHUNK", 2)
    _condition(db, _user(db, "U1"))
    events = [_event(db, n) for n in range(5)]
    assert _run(db, events, Recorder(), per_user=10).written == 5
    assert _run(db, events, Recorder(), per_user=10).written == 0


# ---- row cap per user ------------------------------------------------------------
def _thirty_events(db: _FakeSupabase) -> list[dict[str, Any]]:
    # Start dates 12/01 .. 12/30, created in shuffled order so ids do not follow dates.
    days = [(n * 7) % 30 + 1 for n in range(30)]
    return [
        _event(db, n, start_date=f"2026-12-{day:02d}T10:00:00+09:00",
               end_date=f"2026-12-{day:02d}T20:00:00+09:00")
        for n, day in enumerate(days)
    ]  # fmt: skip


def _capped(db: _FakeSupabase, events: list[dict[str, Any]], push: Any, *, dry_run: bool) -> Any:
    return notify_events(
        db,
        events,
        push=push,
        frontend_base_url=BASE,
        max_per_user=50,
        max_per_run=50,
        max_rows_per_user=20,
        dry_run=dry_run,
    )


def test_row_cap_writes_the_soonest_events_and_skips_the_rest(db: _FakeSupabase) -> None:
    user = _user(db, "U1")
    _condition(db, user)
    events = _thirty_events(db)
    push = Recorder()

    counts = _capped(db, events, push, dry_run=False)

    assert counts.as_dict() == {
        "matched": 30, "written": 20, "pushed": 20, "skipped": 10, "failed": 0,
    }  # fmt: skip
    soonest = sorted(events, key=lambda e: (e["start_date"], e["id"]))[:20]
    assert {row["event_id"] for row in db.rows("notifications")} == {e["id"] for e in soonest}


def test_row_cap_breaks_a_start_date_tie_by_the_lower_id(db: _FakeSupabase) -> None:
    _condition(db, _user(db, "U1"))
    same = {"start_date": "2026-12-01T10:00:00+09:00", "end_date": "2026-12-01T20:00:00+09:00"}
    events = [_event(db, n, **same) for n in range(3)]
    counts = notify_events(
        db, events, push=None, frontend_base_url=BASE, max_per_user=3, max_per_run=50,
        max_rows_per_user=2,
    )  # fmt: skip
    assert counts.written == 2
    assert sorted(r["event_id"] for r in db.rows("notifications")) == [
        events[0]["id"],
        events[1]["id"],
    ]


def test_row_cap_dry_run_reports_the_same_numbers(db: _FakeSupabase) -> None:
    _condition(db, _user(db, "U1"))
    counts = _capped(db, _thirty_events(db), Recorder(), dry_run=True)
    assert (counts.matched, counts.written, counts.skipped) == (30, 20, 10)
    assert db.rows("notifications") == []


def test_row_cap_is_per_user_not_per_condition(db: _FakeSupabase) -> None:
    one = _user(db, "U1")
    _condition(db, one, category="festival")  # two conditions of one user: one cap
    _condition(db, one, area="mapo-seodaemun")
    two = _user(db, "U2")
    _condition(db, two)
    events = _thirty_events(db)

    counts = _capped(db, events, Recorder(), dry_run=False)

    assert len(db.rows("notifications", user_id=one)) == 20
    assert len(db.rows("notifications", user_id=two)) == 20
    assert (counts.matched, counts.written, counts.skipped) == (60, 40, 20)


def test_row_cap_setting_defaults_to_20() -> None:
    assert get_settings().alert_max_rows_per_user == 20



def test_alert_reads_across_a_server_response_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_rpc_idempotency import _Response

    class CappedSupabase(_FakeSupabase):
        def _execute(self, query):
            response = super()._execute(query)
            if query._verb == "select" and isinstance(response.data, list):
                return _Response(response.data[:2], response.count)
            return response

    db = CappedSupabase()
    monkeypatch.setattr(event_alerts, "ID_CHUNK", 3)
    users = [_user(db, f"U{i}") for i in range(5)]
    for user_id in users:
        _condition(db, user_id)
    events = [_event(db, 1)]
    push = Recorder()

    assert _run(db, events, push).written == 5
    assert {recipient for recipient, _ in push.sent} == {f"U{i}" for i in range(5)}
    assert _run(db, events, push).written == 0
    assert len(db.rows("notifications")) == 5
