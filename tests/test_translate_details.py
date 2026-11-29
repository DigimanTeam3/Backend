"""D14: Japanese text for the event detail fields (`pipelines.translate_details`).

The model and the database are faked: nothing here reaches OpenAI or Supabase.
"""

import json
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.config import get_settings
from app.core.time import KST
from pipelines import run_seed, seoul_ingest, translate_details
from pipelines.translate_details import Unit, batches, parse_answer
from tests.test_rpc_idempotency import _FakeSupabase

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=KST)
SOURCES = run_seed.TRANSLATE_SOURCES
JA_COLUMNS = ("address_ja", "hours_ja", "fee_ja", "how_to_join_ja", "description_ja")

Responder = Callable[[list[dict[str, Any]]], Any]


def _ja(item: dict[str, Any]) -> str:
    return f"訳{item['id']}"


class FakeModel:
    """`openai_client.chat.completions.create`: records the items, answers with `respond`."""

    def __init__(self, respond: Responder | None = None) -> None:
        self.calls: list[list[dict[str, Any]]] = []
        self.respond = respond or (
            lambda items: {"items": [{"id": i["id"], "ja": _ja(i)} for i in items]}
        )
        self.chat = type("Chat", (), {"completions": self})()

    def create(self, **kwargs: Any) -> Any:
        items = json.loads(kwargs["messages"][1]["content"])["items"]
        self.calls.append(items)
        answer = self.respond(items)
        if isinstance(answer, Exception):
            raise answer
        content = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        message = type("M", (), {"content": content})
        return type("R", (), {"choices": [type("C", (), {"message": message})]})

    @property
    def sent_texts(self) -> list[tuple[str, str]]:
        return [(item["field"], item["text"]) for call in self.calls for item in call]


_counter = 0


def _event(db: _FakeSupabase, **values: Any) -> dict[str, Any]:
    global _counter
    _counter += 1
    row: dict[str, Any] = {
        "source": "seoul_culture",
        "external_id": f"d14-{_counter}",
        "title": f"행사 {_counter}",
        "title_ja": f"イベント {_counter}",
        "venue_name": "장소",
        "start_date": "2026-11-20T00:00:00+09:00",
        "end_date": "2026-12-31T23:59:59+09:00",
        "address": "",
        "description": "",
    }
    row.update(values)
    return db.seed("events", **row)


def _row(db: _FakeSupabase, event_id: Any) -> dict[str, Any]:
    (row,) = db.rows("events", id=event_id)
    return row


def _run(db: _FakeSupabase, model: FakeModel, **kwargs: Any) -> translate_details.DetailRun:
    kwargs.setdefault("sources", SOURCES)
    kwargs.setdefault("now", NOW)
    return translate_details.translate_details(db, model, model="test-model", **kwargs)


# ---- what is sent -------------------------------------------------------------------
def test_only_missing_fields_are_sent_and_existing_japanese_is_kept() -> None:
    db = _FakeSupabase()
    event = _event(
        db,
        address="서울 종로구 세종대로 175",
        address_ja="ソウル特別市 鍾路区 世宗大路175",
        hours="10:00~18:00 (월요일 휴관)",
        hours_ja="  ",  # blank counts as missing
        fee="무료",
        how_to_join="",  # blank source: not sent
        description="   ",
    )
    model = FakeModel()
    run = _run(db, model)

    assert sorted(model.sent_texts) == [("fee", "무료"), ("hours", "10:00~18:00 (월요일 휴관)")]
    row = _row(db, event["id"])
    assert row["address_ja"] == "ソウル特別市 鍾路区 世宗大路175"
    assert row["hours_ja"].startswith("訳") and row["fee_ja"].startswith("訳")
    assert row["how_to_join_ja"] is None and row["description_ja"] is None
    assert run.total("translated") == 2 and run.total("rows_written") == 2


def test_writes_touch_only_the_ja_columns() -> None:
    db = _FakeSupabase()
    event = _event(db, fee="성인 5,000원")
    before = _row(db, event["id"])
    _run(db, FakeModel())
    after = _row(db, event["id"])
    changed = {key for key in after if after[key] != before[key]}
    assert changed == {"fee_ja"}
    updates = [w for w in db.writes if w["op"] == "update"]
    assert updates and all(set(w["payload"]) <= set(JA_COLUMNS) for w in updates)


def test_events_outside_the_sources_are_not_read() -> None:
    db = _FakeSupabase()
    outside = _event(db, source="seed", fee="무료")
    model = FakeModel()
    _run(db, model)
    assert model.calls == [] and _row(db, outside["id"])["fee_ja"] is None


def test_equal_texts_are_sent_once_and_written_to_every_event() -> None:
    db = _FakeSupabase()
    events = [_event(db, address="서울 마포구 와우산로 94", fee="무료") for _ in range(3)]
    _event(db, address="서울 마포구 와우산로 94 ", fee="유료")  # same address once stripped
    model = FakeModel()
    run = _run(db, model)

    assert sorted(model.sent_texts) == [
        ("address", "서울 마포구 와우산로 94"),
        ("fee", "무료"),
        ("fee", "유료"),
    ]
    addresses = {_row(db, e["id"])["address_ja"] for e in events}
    fees = {_row(db, e["id"])["fee_ja"] for e in events}
    assert len(addresses) == 1 and len(fees) == 1 and None not in addresses | fees
    assert run.per_field["address"].rows_written == 4
    assert run.per_field["fee"].rows_written == 4
    assert run.per_field["address"].sent == 1


def test_a_text_without_hangul_is_copied_without_a_call() -> None:
    db = _FakeSupabase()
    event = _event(db, hours="10:00~18:00", address="Seoul Olympic Park")
    model = FakeModel()
    run = _run(db, model)
    assert model.calls == []
    row = _row(db, event["id"])
    assert row["hours_ja"] == "10:00~18:00" and row["address_ja"] == "Seoul Olympic Park"
    assert run.total("copied") == 2 and run.total("sent") == 0


def test_events_that_have_not_ended_go_first() -> None:
    db = _FakeSupabase()
    _event(db, fee="지난 행사 요금", end_date="2026-11-01T23:59:59+09:00")
    _event(db, fee="진행 중 요금")
    model = FakeModel()
    _run(db, model, limit=1)
    assert model.sent_texts == [("fee", "진행 중 요금")]


# ---- the batch budget ---------------------------------------------------------------
def _units(*lengths: int) -> list[Unit]:
    return [Unit(i, "description", "가" * n, [i], (0, "")) for i, n in enumerate(lengths, 1)]


def test_a_long_text_goes_alone() -> None:
    groups = list(batches(_units(100, 2000, 100, 100), char_budget=2000, max_items=20))
    assert [[u.id for u in g] for g in groups] == [[1], [2], [3, 4]]


def test_batches_respect_the_budget_and_the_item_count() -> None:
    groups = list(batches(_units(*[300] * 10), char_budget=1000, max_items=20))
    assert [len(g) for g in groups] == [3, 3, 3, 1]
    groups = list(batches(_units(*[1] * 7), char_budget=1000, max_items=3))
    assert [len(g) for g in groups] == [3, 3, 1]


def test_a_2000_character_description_has_a_call_of_its_own() -> None:
    db = _FakeSupabase()
    _event(db, description="가" * 2000)
    for n in range(9):
        _event(db, description=f"짧은 설명 {n}")
    model = FakeModel()
    _run(db, model)
    long_calls = [c for c in model.calls if any(len(i["text"]) == 2000 for i in c)]
    assert len(long_calls) == 1 and len(long_calls[0]) == 1
    assert len(model.calls) == 2


# ---- what is accepted ---------------------------------------------------------------
def test_answers_with_hangul_blank_unknown_id_or_over_length() -> None:
    batch = [
        Unit(1, "fee", "무료", [1], (0, "")),
        Unit(2, "fee", "유료", [2], (0, "")),
        Unit(3, "address", "주소", [3], (0, "")),
        Unit(4, "description", "설명", [4], (0, "")),
    ]
    answer = {
        "items": [
            {"id": 1, "ja": "無料（현장 결제）"},  # still Hangul: refused
            {"id": 2, "ja": "   "},  # blank: refused
            {"id": 3, "ja": "ア" * 600},  # cut to VARCHAR(500)
            {"id": 4, "ja": "イ" * 6000},  # TEXT: kept whole
            {"id": 99, "ja": "知らない"},  # not sent: ignored
            {"id": True, "ja": "真"},
        ]
    }
    accepted = parse_answer(json.dumps(answer, ensure_ascii=False), batch)
    assert accepted == {3: "ア" * 500, 4: "イ" * 6000}
    assert parse_answer("not json", batch) is None
    assert parse_answer(json.dumps({"rows": []}), batch) is None


def test_a_refused_translation_leaves_the_field_null() -> None:
    db = _FakeSupabase()
    hangul = _event(db, fee="무료")
    blank = _event(db, fee="유료")
    unknown = _event(db, fee="성인 3,000원")

    def respond(items: list[dict[str, Any]]) -> Any:
        by_text = {i["text"]: i["id"] for i in items}
        return {
            "items": [
                {"id": by_text["무료"], "ja": "무료"},
                {"id": by_text["유료"], "ja": ""},
                {"id": 1000, "ja": "大人3,000ウォン"},
            ]
        }

    run = _run(db, FakeModel(respond))
    for event in (hangul, blank, unknown):
        assert _row(db, event["id"])["fee_ja"] is None
    assert run.per_field["fee"].refused == 3 and run.per_field["fee"].rows_written == 0
    assert run.failed_calls == 0


# ---- failures -----------------------------------------------------------------------
def test_a_failed_call_leaves_its_rows_untouched_and_the_run_goes_on() -> None:
    db = _FakeSupabase()
    first = _event(db, description="가" * 2000)
    second = _event(db, description="나" * 2000)
    answers: list[Any] = [TimeoutError("slow"), None]

    def respond(items: list[dict[str, Any]]) -> Any:
        answer = answers.pop(0)
        return answer or {"items": [{"id": i["id"], "ja": _ja(i)} for i in items]}

    run = _run(db, FakeModel(respond))
    assert _row(db, first["id"])["description_ja"] is None
    assert _row(db, second["id"])["description_ja"].startswith("訳")
    assert (run.calls, run.failed_calls, run.model_stopped) == (2, 1, False)
    assert run.per_field["description"].failed == 1


def test_three_failed_calls_in_a_row_stop_the_model() -> None:
    db = _FakeSupabase()
    for n in range(5):
        _event(db, description=f"{n}" + "가" * 2000)
    model = FakeModel(lambda _items: RuntimeError("down"))
    run = _run(db, model)
    assert len(model.calls) == 3
    assert run.model_stopped and run.failed_calls == 3 and run.pending == 2
    assert all(row["description_ja"] is None for row in db.rows("events"))


def test_an_invalid_answer_counts_as_a_failed_call() -> None:
    db = _FakeSupabase()
    for n in range(4):
        _event(db, description=f"{n}" + "가" * 2000)
    model = FakeModel(lambda _items: "{broken")
    run = _run(db, model)
    assert len(model.calls) == 3 and run.model_stopped


def test_a_good_call_resets_the_failure_count() -> None:
    db = _FakeSupabase()
    for n in range(6):
        _event(db, description=f"{n}" + "가" * 2000)
    script: list[bool] = [False, False, True, False, False, True]

    def respond(items: list[dict[str, Any]]) -> Any:
        if not script.pop(0):
            return RuntimeError("flaky")
        return {"items": [{"id": i["id"], "ja": _ja(i)} for i in items]}

    run = _run(db, FakeModel(respond))
    assert run.calls == 6 and not run.model_stopped and run.total("translated") == 2


def test_a_second_run_fills_what_the_first_left() -> None:
    db = _FakeSupabase()
    for n in range(3):
        _event(db, fee=f"요금 {n}")
    first = _run(db, FakeModel(), limit=2)
    assert first.pending == 1 and first.total("translated") == 2
    model = FakeModel()
    second = _run(db, model)
    assert len(model.sent_texts) == 1 and second.total("translated") == 1
    assert all(row["fee_ja"] for row in db.rows("events"))


# ---- the command --------------------------------------------------------------------
@pytest.fixture
def command(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeSupabase, FakeModel]:
    db = _FakeSupabase()
    model = FakeModel()
    monkeypatch.setattr(translate_details, "get_supabase", lambda: db)
    monkeypatch.setattr(translate_details, "make_openai_client", lambda _settings: model)
    return db, model


def test_dry_run_calls_the_model_writes_nothing_and_reports(
    command: tuple[_FakeSupabase, FakeModel],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db, model = command
    _event(db, address="서울 중구 을지로 281", fee="무료", hours="09:00~18:00")
    _event(db, address="서울 중구 을지로 281", fee="무료")
    report = tmp_path / "report.json"

    code = translate_details.main(["--dry-run", "--report", str(report)])

    assert code == translate_details.EXIT_OK
    assert len(model.calls) == 1
    assert [w for w in db.writes if w["op"] != "select"] == []
    assert all(row[c] is None for row in db.rows("events") for c in JA_COLUMNS)
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["dry_run"] is True and data["sources"] == list(SOURCES)
    assert data["per_field"]["address"] == {
        "texts": 1, "copied": 0, "sent": 1, "translated": 1, "refused": 0,
        "failed": 0, "rows": 2, "rows_written": 0,
    }  # fmt: skip
    assert data["per_field"]["hours"]["copied"] == 1
    out = capsys.readouterr().out.strip().splitlines()
    assert out[-1] == (
        "detail translation (dry run): texts=3 copied=1 sent=2 translated=2 refused=0 "
        "failed=0 pending=0 rows_written=0 calls=1 failed_calls=0 dry_run=true"
    )


def test_the_real_run_writes_and_reports_rows_written(
    command: tuple[_FakeSupabase, FakeModel],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db, _model = command
    for _ in range(2):
        _event(db, how_to_join="현장 접수")
    report = tmp_path / "r.json"
    assert translate_details.main(["--limit", "5", "--report", str(report)]) == 0
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["per_field"]["how_to_join"]["rows_written"] == 2 and data["limit"] == 5
    assert "rows_written=2" in capsys.readouterr().out


def test_without_an_openai_key_the_command_is_not_configured(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        translate_details, "get_supabase", lambda: pytest.fail("the database was opened")
    )
    assert translate_details.main([]) == translate_details.EXIT_NOT_CONFIGURED
    assert "OPENAI_API_KEY is not set" in capsys.readouterr().err


def test_no_event_text_reaches_the_logs_or_the_output(
    command: tuple[_FakeSupabase, FakeModel],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    db, model = command
    secret_texts = ["비밀 주소 123", "비밀 설명 문장"]
    _event(db, address=secret_texts[0], description=secret_texts[1])
    model.respond = lambda items: RuntimeError(f"echo {items}")
    report = tmp_path / "r.json"
    with caplog.at_level(logging.DEBUG):
        assert translate_details.main(["--report", str(report)]) == 0
    seen = caplog.text + capsys.readouterr().out + report.read_text(encoding="utf-8")
    assert "RuntimeError" in caplog.text
    for text in secret_texts:
        assert text not in seen


# ---- run_seed -----------------------------------------------------------------------
OFFLINE = ["--skip-seoul", "--skip-reservation", "--skip-popup", "--skip-tour", "--skip-curated"]


@pytest.fixture
def seeded(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeSupabase, FakeModel, list[str]]:
    db = _FakeSupabase()
    model = FakeModel()
    order: list[str] = []
    monkeypatch.setenv("OPENAI_API_KEY", "sk-d14-fake")
    get_settings.cache_clear()
    monkeypatch.setattr(run_seed, "get_supabase", lambda: db)

    def titles(*_args: Any, **_kwargs: Any) -> dict[str, int]:
        order.append("titles")
        return {"selected": 0, "translated": 0, "failed": 0}

    def make_client(_settings: Any) -> FakeModel:
        order.append("details")
        return model

    monkeypatch.setattr(seoul_ingest, "translate_missing_ja", titles)
    monkeypatch.setattr(translate_details, "make_openai_client", make_client)
    return db, model, order


def test_run_seed_translates_details_after_the_titles(
    seeded: tuple[_FakeSupabase, FakeModel, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    db, model, order = seeded
    event = _event(db, fee="무료")
    assert run_seed.main([*OFFLINE, "--skip-notify"]) == run_seed.EXIT_OK
    assert order == ["titles", "details"]
    assert _row(db, event["id"])["fee_ja"].startswith("訳")
    (demo,) = db.rows("events", source="seed")  # outside TRANSLATE_SOURCES
    assert model.sent_texts == [("fee", "무료")] and demo["id"] != event["id"]
    assert "ja details: texts=1 copied=0 sent=1 translated=1" in capsys.readouterr().out


def test_run_seed_honours_the_details_limit(
    seeded: tuple[_FakeSupabase, FakeModel, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    db, model, _order = seeded
    for n in range(3):
        _event(db, fee=f"요금 {n}")
    assert run_seed.main([*OFFLINE, "--skip-notify", "--translate-details-limit", "2"]) == 0
    assert len(model.sent_texts) == 2
    assert "pending=1" in capsys.readouterr().out
    assert run_seed._build_parser().parse_args([]).translate_details_limit == (
        seoul_ingest.TRANSLATE_DEFAULT_LIMIT
    )


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (["--skip-translate"], "ja details: skipped"),
        (["--translate-details-limit", "0"], "ja details: skipped"),
        (["--dry-run"], "ja details (dry run): would translate up to 20 texts"),
    ],
)
def test_run_seed_skip_and_dry_run(
    seeded: tuple[_FakeSupabase, FakeModel, list[str]],
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    expected: str,
) -> None:
    db, model, order = seeded
    _event(db, fee="무료")
    run_seed.main([*OFFLINE, "--skip-notify", *flags])
    assert expected in capsys.readouterr().out.splitlines()
    assert model.calls == [] and "details" not in order
    assert all(row["fee_ja"] is None for row in db.rows("events", source="seoul_culture"))


def test_run_seed_survives_a_database_error_in_the_details_step(
    seeded: tuple[_FakeSupabase, FakeModel, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise ConnectionError("db down")

    monkeypatch.setattr(translate_details, "_read_events", broken)
    assert run_seed.main([*OFFLINE, "--skip-notify"]) == run_seed.EXIT_OK
    assert "error: ja details failed: ConnectionError" in capsys.readouterr().err
