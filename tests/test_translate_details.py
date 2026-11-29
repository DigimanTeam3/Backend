"""D14: Japanese text for the event detail fields (`pipelines.translate_details`).

The model and the database are faked: nothing here reaches OpenAI or Supabase.
"""

import json
import logging
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from app.core.config import get_settings
from app.core.mapping import SEOUL_GU_TO_AREA
from app.core.time import KST
from pipelines import run_seed, seoul_ingest, translate_details
from pipelines.translate_details import Unit, batches, check_answer, parse_answer
from tests.test_rpc_idempotency import _FakeSupabase

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=KST)
SOURCES = run_seed.TRANSLATE_SOURCES
JA_COLUMNS = ("address_ja", "hours_ja", "fee_ja", "how_to_join_ja", "description_ja")

Responder = Callable[[list[dict[str, Any]]], Any]


def _ja(item: dict[str, Any]) -> str:
    """A stand-in translation: Hangul becomes katakana; digits, URLs and length are kept."""
    text = item["text"]
    for gu, ja in translate_details.SEOUL_DISTRICTS_JA.items():
        text = text.replace(gu, ja)
    return "訳" + re.sub("[\uac00-\ud7a3]", "ア", text)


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
        Unit(3, "address", "주" * 300, [3], (0, "")),
        Unit(4, "description", "설" * 2500, [4], (0, "")),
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
    parsed = parse_answer(json.dumps(answer, ensure_ascii=False), batch)
    assert parsed is not None
    assert parsed.accepted == {3: "ア" * 500, 4: "イ" * 6000}
    assert parsed.refused == {1: "hangul", 2: "missing"}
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
    assert run.per_field["fee"].reasons == {
        "hangul": 1, "digits": 0, "url": 0, "district": 0, "length": 0, "missing": 2,
    }  # fmt: skip
    assert run.failed_calls == 0


# ---- an answer must belong to its text ---------------------------------------------
@pytest.mark.parametrize(
    ("source", "answer", "reason"),
    [
        ("성인 5,000원", "大人5,000ウォン", None),
        ("성인 5,000원", "大人5000ウォン", None),  # thousands separators ignored
        ("성인 5000원", "大人５，０００ウォン", None),  # full-width digits and comma
        ("09:00~18:00 (월 휴관)", "9:00〜18:00（月曜休館）", None),  # leading zero
        ("2026.11.29 ~ 12.05", "2026年11月29日〜12月5日", None),
        ("문의 02-120", "お問い合わせ 02-120", None),
        ("성인 5,000원", "大人5,000ウォン 予約 02-1234-5678", "digits"),  # added phone
        ("서울 중구 을지로 281", "大人5,000ウォン", "digits"),  # a fee under an address id
        ("상세: https://yeyak.seoul.go.kr/a?b=1", "詳細: https://yeyak.seoul.go.kr/a?b=1", None),
        ("상세 안내 참조", "詳細は https://evil.example/ を参照", "url"),
        ("홈페이지 www.example.com 참조", "サイト www.example.org 参照", "url"),
        ("예약은 https://a.kr/x 에서", "予約はhttps://a.kr/xで", None),  # Japanese right after
        ("예약: https://a.kr/x?y=1", "予約：https://a.kr/x?y=1でお願いします", None),
        ("홈페이지 www.a.kr 참조", "ホームページ https://www.a.kr 参照", None),  # scheme added
        ("홈페이지 www.a.kr 참조", "ホームページ https://www.b.kr 参照", "url"),
        ("예약은 https://a.kr/x 에서", "予約はhttps://a.kr/xyzで", "url"),
        ("문의 (https://a.kr/x)", "お問い合わせ（https://a.kr/x）", None),
        ("무료", "無料", None),  # very short source
        ("월", "月曜日", None),
        ("현장에서 선착순으로 접수합니다. " * 10, "受付", "length"),  # too short
        ("무료", "無料" + "。" * 40, "length"),  # too long
        ("무료", "無料（현장）", "hangul"),
    ],
)
def test_check_answer(source: str, answer: str, reason: str | None) -> None:
    assert check_answer(source, answer) == reason


@pytest.mark.parametrize(
    ("source", "answer", "reason"),
    [
        ("서울 광진구 능동로 216", "ソウル特別市広津区陵洞路216", None),
        ("서울 광진구 능동로 216", "ソウル特別市光進区陵洞路216", "district"),  # seen live
        ("서울특별시 종로구 세종대로 175", "ソウル特別市鍾路区世宗大路175", None),
        ("서울특별시 종로구 세종대로 175", "ソウル特別市鐘路区世宗大路175", None),
        ("서울 중구 을지로 281", "ソウル特別市中区乙支路281", None),
        ("서울 동대문구 을지로 281", "ソウル特別市中区乙支路281", "district"),
        ("서울 마포구 와우산로 94 (서대문구 경계)", "ソウル麻浦区臥牛山路94（西大門区境界）", None),
        ("서울 마포구 와우산로 94 (서대문구 경계)", "ソウル麻浦区臥牛山路94（境界）", "district"),
        ("경기 과천시 광명로 313", "京畿道果川市光明路313", None),  # no Seoul district
        ("서울 성동구 성수이로 74", "ソウル特別市城東区聖水二路74", None),
        (
            "서울 성동구 성수이로 74",
            "ソウル特別市城東区聖水二路74（広津区寄り）",
            "district",
        ),  # added
        ("서울 중구 을지로 281", "ソウル特別市中区乙支路281 中浪区", "district"),
        ("서울 종로구 세종대로 175", "ソウル特別市鐘路区世宗大路175", None),
        ("서울 성수동 1가", "ソウル城東区聖水洞1街", None),  # the source names none: not applied
    ],
)
def test_check_answer_district_for_addresses(source: str, answer: str, reason: str | None) -> None:
    assert check_answer(source, answer, field_name="address") == reason


def test_the_district_rule_is_only_for_addresses_and_the_table_is_complete() -> None:
    assert check_answer("광진구 주민 무료", "住民無料", field_name="fee") is None
    table = translate_details.SEOUL_DISTRICTS_JA
    assert len(table) == 25 and table["광진구"] == "広津区"
    assert set(table) == set(SEOUL_GU_TO_AREA)
    for gu, ja in table.items():
        assert f"{gu}={ja}" in translate_details._INSTRUCTIONS


def test_a_wrong_district_leaves_the_address_empty() -> None:
    db = _FakeSupabase()
    event = _event(db, address="서울 광진구 능동로 216")
    run = _run(
        db,
        FakeModel(lambda items: {"items": [{"id": items[0]["id"], "ja": "ソウル光進区陵洞路216"}]}),
    )
    assert _row(db, event["id"])["address_ja"] is None
    assert run.per_field["address"].reasons["district"] == 1


def test_a_swapped_answer_in_a_mixed_call_is_refused() -> None:
    db = _FakeSupabase()
    event = _event(db, address="서울 중구 을지로 281", fee="성인 5,000원")

    def respond(items: list[dict[str, Any]]) -> Any:
        by_field = {i["field"]: i["id"] for i in items}
        return {
            "items": [
                {"id": by_field["address"], "ja": "大人5,000ウォン"},
                {"id": by_field["fee"], "ja": "ソウル特別市中区乙支路281"},
            ]
        }

    run = _run(db, FakeModel(respond))
    row = _row(db, event["id"])
    assert row["address_ja"] is None and row["fee_ja"] is None
    assert run.total("refused") == 2
    assert run.per_field["address"].reasons["digits"] == 1
    assert run.per_field["fee"].reasons["digits"] == 1


# ---- writes only where still empty --------------------------------------------------
def test_a_ja_filled_between_read_and_write_is_not_overwritten() -> None:
    db = _FakeSupabase()
    kept = _event(db, fee="무료")
    filled = _event(db, fee="무료")
    model = FakeModel()
    plain = model.respond

    def respond(items: list[dict[str, Any]]) -> Any:
        (row,) = [r for r in db.tables["events"] if r["id"] == filled["id"]]
        row["fee_ja"] = "手入力の料金"  # someone fills it while the model answers
        return plain(items)

    model.respond = respond
    run = _run(db, model)
    assert _row(db, filled["id"])["fee_ja"] == "手入力の料金"
    assert _row(db, kept["id"])["fee_ja"] == "訳アア"
    assert run.per_field["fee"].rows_written == 1 and run.per_field["fee"].rows_skipped == 1


def test_a_row_whose_source_changed_is_left_out() -> None:
    db = _FakeSupabase()
    same = _event(db, hours="오전 10시~오후 6시")
    changed = _event(db, hours="오전 10시~오후 6시")
    model = FakeModel()
    plain = model.respond

    def respond(items: list[dict[str, Any]]) -> Any:
        (row,) = [r for r in db.tables["events"] if r["id"] == changed["id"]]
        row["hours"] = "오전 11시~오후 5시"
        return plain(items)

    model.respond = respond
    run = _run(db, model)
    assert _row(db, changed["id"])["hours_ja"] is None
    assert _row(db, same["id"])["hours_ja"]
    assert run.per_field["hours"].rows_written == 1 and run.per_field["hours"].rows_skipped == 1


def test_a_whitespace_only_ja_is_still_filled_and_the_update_is_guarded() -> None:
    db = _FakeSupabase()
    event = _event(db, fee="무료", fee_ja="  ")
    _run(db, FakeModel())
    assert _row(db, event["id"])["fee_ja"] == "訳アア"
    (update,) = [w for w in db.writes if w["op"] == "update"]
    assert {"op": "eq", "negated": False, "on": {"fee_ja": "  "}} in update["filters"]


def test_the_update_requires_a_null_ja() -> None:
    db = _FakeSupabase()
    _event(db, fee="무료")
    _run(db, FakeModel())
    (update,) = [w for w in db.writes if w["op"] == "update"]
    assert {"op": "is", "negated": False, "on": {"fee_ja": "null"}} in update["filters"]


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
        "failed": 0, "rows": 2, "rows_written": 0, "rows_skipped": 0,
        "reasons": {
            "hangul": 0, "digits": 0, "url": 0, "district": 0, "length": 0, "missing": 0,
        },
    }  # fmt: skip
    assert data["per_field"]["hours"]["copied"] == 1
    out = capsys.readouterr().out.strip().splitlines()
    assert out[-1] == (
        "detail translation (dry run): texts=3 copied=1 sent=2 translated=2 refused=0 "
        "failed=0 pending=0 rows_written=0 calls=1 failed_calls=0 "
        "hangul=0 digits=0 url=0 district=0 length=0 missing=0 dry_run=true"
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


# ---- the organizer (D16) ------------------------------------------------------------
def test_the_organizer_is_a_detail_field_read_sent_and_written() -> None:
    assert list(translate_details.DETAIL_FIELDS)[-1] == "organizer"
    assert translate_details.DETAIL_FIELDS["organizer"] == ("organizer_ja", 255)
    columns = translate_details.EVENT_COLUMNS.split(",")
    assert "organizer" in columns and "organizer_ja" in columns

    db = _FakeSupabase()
    events = [_event(db, organizer="서울문화재단") for _ in range(2)]
    kept = _event(db, organizer="서울문화재단", organizer_ja="ソウル文化財団")
    model = FakeModel()
    run = _run(db, model)

    assert model.sent_texts == [("organizer", "서울문화재단")]
    for event in events:
        assert _row(db, event["id"])["organizer_ja"] == "訳アアアアアア"
    assert _row(db, kept["id"])["organizer_ja"] == "ソウル文化財団"
    counts = run.per_field["organizer"]
    assert (counts.texts, counts.sent, counts.translated, counts.rows_written) == (1, 1, 1, 2)
    updates = [w for w in db.writes if w["op"] == "update"]
    assert updates and all(set(w["payload"]) == {"organizer_ja"} for w in updates)


def test_the_organizer_placeholder_and_a_blank_are_not_units() -> None:
    events = [
        {"id": 1, "organizer": "기타"},
        {"id": 2, "organizer": "  기타 "},  # the placeholder once trimmed
        {"id": 3, "organizer": ""},
        {"id": 4, "organizer": "   "},
        {"id": 5, "organizer": None},
        {"id": 6, "organizer": "기타 문화단체"},  # a name that only starts with it
    ]
    units = translate_details.collect_units(events, now=NOW)
    assert [(u.field, u.text, u.event_ids) for u in units] == [("organizer", "기타 문화단체", [6])]


def test_the_placeholder_rule_is_only_for_the_organizer() -> None:
    units = translate_details.collect_units([{"id": 1, "fee": "기타", "hours": "기타"}], now=NOW)
    assert sorted((u.field, u.text) for u in units) == [("fee", "기타"), ("hours", "기타")]


def test_a_placeholder_or_blank_organizer_is_not_sent_and_nothing_is_written() -> None:
    db = _FakeSupabase()
    events = [_event(db, organizer=value) for value in ("기타", " 기타 ", "", "   ")]
    model = FakeModel()
    run = _run(db, model)

    assert model.calls == []
    assert [w for w in db.writes if w["op"] == "update"] == []
    assert all(_row(db, e["id"])["organizer_ja"] is None for e in events)
    counts = run.per_field["organizer"]
    assert (counts.texts, counts.copied, counts.sent, counts.rows) == (0, 0, 0, 0)


def test_an_organizer_without_hangul_is_copied_without_a_call() -> None:
    db = _FakeSupabase()
    event = _event(db, organizer="KOREC / DigiMan Team 3")
    model = FakeModel()
    run = _run(db, model)
    assert model.calls == []
    assert _row(db, event["id"])["organizer_ja"] == "KOREC / DigiMan Team 3"
    counts = run.per_field["organizer"]
    assert (counts.copied, counts.sent, counts.rows_written) == (1, 0, 1)


@pytest.mark.parametrize(
    ("source", "answer", "reason"),
    [
        ("마포구청", "麻浦区庁", None),
        ("마포구청", "西大門区庁", "district"),  # another district
        ("마포구청", "麻浦区庁（西大門区）", "district"),  # one added
        ("광진구 문화재단", "光進区文化財団", "district"),  # not the table's name
        ("종로구청", "鍾路区庁", None),
        ("종로구청", "鐘路区庁", None),
        ("서울문화재단", "ソウル文化財団", None),  # the source names none: not applied
    ],
)
def test_check_answer_district_for_organizers(source: str, answer: str, reason: str | None) -> None:
    assert check_answer(source, answer, field_name="organizer") == reason


def test_a_wrong_district_leaves_the_organizer_empty_and_the_right_one_is_written() -> None:
    db = _FakeSupabase()
    wrong = _event(db, organizer="마포구청")
    right = _event(db, organizer="광진구청")
    answers = {"마포구청": "西大門区庁", "광진구청": "広津区庁"}
    run = _run(
        db,
        FakeModel(
            lambda items: {"items": [{"id": i["id"], "ja": answers[i["text"]]} for i in items]}
        ),
    )
    assert _row(db, wrong["id"])["organizer_ja"] is None
    assert _row(db, right["id"])["organizer_ja"] == "広津区庁"
    counts = run.per_field["organizer"]
    assert (counts.translated, counts.refused, counts.reasons["district"]) == (1, 1, 1)


def test_an_organizer_answer_is_cut_to_255_characters() -> None:
    assert translate_details.fit("organizer", "ア" * 300) == "ア" * 255
    batch = [Unit(1, "organizer", "가" * 100, [1], (0, ""))]
    parsed = parse_answer(json.dumps({"items": [{"id": 1, "ja": "ア" * 300}]}), batch)
    assert parsed is not None and parsed.accepted == {1: "ア" * 255}

    db = _FakeSupabase()
    event = _event(db, organizer="가" * 100)
    _run(db, FakeModel(lambda items: {"items": [{"id": items[0]["id"], "ja": "ア" * 300}]}))
    assert _row(db, event["id"])["organizer_ja"] == "ア" * 255
