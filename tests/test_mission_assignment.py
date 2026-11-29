"""D11: catalog missions for events without missions, chosen by the local decision model.

Hermetic: the fake Supabase from `test_rpc_idempotency` and an `httpx.MockTransport` for the
decision endpoint. Nothing here reaches the network.
"""

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import get_settings
from app.services import mission_assignment as ma
from pipelines import assign_missions
from tests.test_rpc_idempotency import _FakeSupabase

BASE_URL = "http://decisions.test/v1"
MODEL = "d1-test"


# ---- fixtures ------------------------------------------------------------------
class _CountingDb(_FakeSupabase):
    """Records every insert request (table, payload) so tests can count requests."""

    def __init__(self) -> None:
        super().__init__()
        self.inserts: list[tuple[str, Any]] = []

    def table(self, name: str) -> Any:
        query = super().table(name)
        original = query.insert

        def insert(payload: Any, **kwargs: Any) -> Any:
            self.inserts.append((name, payload))
            return original(payload, **kwargs)

        query.insert = insert
        return query


@pytest.fixture
def db() -> _CountingDb:
    return _CountingDb()


@pytest.fixture
def catalog() -> list[ma.CatalogMission]:
    return ma.load_catalog()


def _event(db: _FakeSupabase, n: int, **fields: Any) -> dict[str, Any]:
    values = {
        "source": "seoul_culture",
        "external_id": f"d11-{n}",
        "title": f"행사 {n}",
        "category": "exhibition",
        "area": "mapo-seodaemun",
        "region": "마포구",
        "start_date": "2026-12-01T00:00:00+09:00",
        "end_date": "2026-12-03T23:59:00+09:00",
        "venue_name": "홍대 갤러리",
        **fields,
    }
    return db.seed("events", **values)


def _mission(db: _FakeSupabase, event_id: int, sort_order: int = 1, **fields: Any) -> None:
    values = {
        "event_id": event_id,
        "title": "기존 미션",
        "verification_method": "photo",
        "source": "manual",
        "sort_order": sort_order,
        **fields,
    }
    db.seed("missions", **values)


def _answer(name: str, choice: str | None, probabilities: dict[str, float]) -> dict[str, Any]:
    answer: dict[str, Any] = {
        "type": "choice",
        "name": name,
        "probabilities": [{"value": k, "probability": p} for k, p in probabilities.items()],
        "confidence": max(probabilities.values()) if probabilities else None,
    }
    if choice is not None:
        answer["choice"] = choice
    return answer


class FakeDecisions:
    """A MockTransport handler: answers from `pick(question)` and records each request body."""

    def __init__(
        self,
        pick: Callable[[dict[str, Any]], str | None] | None = None,
        status: int = 200,
        raise_exc: Exception | None = None,
    ) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.urls: list[str] = []
        self.pick = pick or (lambda q: q["choices"][-1]["value"])
        self.status = status
        self.raise_exc = raise_exc

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        body = json.loads(request.content)
        self.bodies.append(body)
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.status != 200:
            error = {"message": "boom", "type": "server_error", "param": None, "code": None}
            return httpx.Response(self.status, json={"error": error})
        answers = []
        for question in body["questions"]:
            values = [c["value"] for c in question["choices"]]
            choice = self.pick(question)
            share = 0.9 if choice in values else 1 / len(values)
            rest = (1 - share) / max(len(values) - 1, 1)
            probabilities = {v: (share if v == choice else rest) for v in values}
            answers.append(_answer(question["name"], choice, probabilities))
        return httpx.Response(200, json={"model": body["model"], "answers": answers})

    def decider(self) -> ma.Decider:
        client = httpx.Client(transport=httpx.MockTransport(self))
        return ma.make_decider(BASE_URL, MODEL, timeout=5.0, client=client)


def _run(db: _FakeSupabase, fake: FakeDecisions, **kwargs: Any) -> ma.AssignmentRun:
    return ma.assign_missions(db, ma.load_catalog(), fake.decider(), **kwargs)


# ---- catalog --------------------------------------------------------------------
def test_catalog_file_loads_six_photo_and_four_text_missions(
    catalog: list[ma.CatalogMission],
) -> None:
    assert [m.key for m in catalog] == [f"m{n}" for n in range(1, 11)]
    methods = [m.verification_method for m in catalog]
    assert methods.count("photo") == 6 and methods.count("text") == 4


def test_catalog_file_is_the_owners_file_byte_for_byte() -> None:
    source = Path("/home/pj/dev/Backend/.local/missions/mission_catalog.json")
    if not source.exists():
        pytest.skip("the owner's source file is only on the build host")
    assert ma.CATALOG_PATH.read_bytes() == source.read_bytes()


def _broken(path: Path, change: Callable[[dict[str, Any]], None]) -> Path:
    data = json.loads(ma.CATALOG_PATH.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _set(index: int, field: str, value: Any) -> Callable[[dict[str, Any]], None]:
    return lambda data: data["missions"][index].__setitem__(field, value)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda d: d["missions"].pop(), id="nine-missions"),
        pytest.param(_set(1, "key", "m1"), id="duplicate-key"),
        pytest.param(_set(0, "verification_method", "video"), id="unknown-method"),
        pytest.param(
            lambda d: [m.__setitem__("verification_method", "photo") for m in d["missions"]],
            id="no-text-mission",
        ),
        pytest.param(_set(2, "fits", ["museum"]), id="unknown-fits"),
        pytest.param(_set(2, "fits", []), id="empty-fits"),
        pytest.param(_set(3, "title", "  "), id="blank-title"),
        pytest.param(_set(3, "description_ja", ""), id="blank-description-ja"),
        pytest.param(lambda d: d["missions"][4].pop("title_ja"), id="missing-field"),
        pytest.param(lambda d: d.pop("missions"), id="no-missions-list"),
    ],
)
def test_a_broken_catalog_is_refused(
    tmp_path: Path, change: Callable[[dict[str, Any]], None]
) -> None:
    with pytest.raises(ma.CatalogError):
        ma.load_catalog(_broken(tmp_path / "catalog.json", change))


def test_a_catalog_that_is_not_json_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "catalog.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ma.CatalogError):
        ma.load_catalog(path)


# ---- kind and candidates ---------------------------------------------------------
@pytest.mark.parametrize(
    ("event", "kind"),
    [
        ({"source": "seoul_culture", "category": "exhibition"}, "exhibition"),
        ({"source": "tour_api", "category": "performance"}, "performance"),
        ({"source": "curated", "category": "festival"}, "festival"),
        ({"source": "popup_map_kr", "category": "exhibition"}, "popup"),
        ({"source": "seoul_culture", "category": "lecture"}, "other"),
        ({"source": "seoul_culture", "category": None}, "other"),
    ],
)
def test_event_kind(event: dict[str, Any], kind: str) -> None:
    assert ma.event_kind(event) == kind


@pytest.mark.parametrize(
    ("kind", "photo"),
    [
        ("exhibition", ["m1", "m3", "m8"]),
        ("performance", ["m1", "m4", "m8"]),
        ("festival", ["m1", "m5", "m7", "m8"]),
        ("popup", ["m1", "m5", "m7", "m8"]),
        ("other", ["m1", "m8"]),
    ],
)
def test_candidates_per_kind(catalog: list[ma.CatalogMission], kind: str, photo: list[str]) -> None:
    found = ma.candidates(catalog, kind)
    assert [m.key for m in found["photo"]] == photo
    assert [m.key for m in found["text"]] == ["m2", "m6", "m9", "m10"]


@pytest.mark.parametrize(
    ("kind", "photo"),
    [
        ("exhibition", "m3"),
        ("performance", "m4"),
        ("festival", "m5"),
        ("popup", "m5"),
        ("other", "m1"),
    ],
)
def test_fallback_rule(catalog: list[ma.CatalogMission], kind: str, photo: str) -> None:
    found = ma.candidates(catalog, kind)
    assert ma.rule_choice(found["photo"]) == photo
    assert ma.rule_choice(found["text"]) == "m2"


# ---- the decision request ------------------------------------------------------------
def test_decision_request_body(db: _CountingDb) -> None:
    event = _event(
        db,
        1,
        title="서울 일러스트레이션 페어",
        description="국내외 일러스트 작가 " + "가" * 2000,
    )
    fake = FakeDecisions()
    _run(db, fake, dry_run=True)
    assert fake.urls == [f"{BASE_URL}/decisions"]
    (body,) = fake.bodies
    assert body["model"] == MODEL
    assert "서울 일러스트레이션 페어" in body["input"] and "전시" in body["input"]
    assert "홍대 갤러리" in body["input"] and "마포구" in body["input"]
    assert "국내외 일러스트 작가" in body["input"]
    assert len(body["input"]) < 600
    assert [q["name"] for q in body["questions"]] == ["photo", "text"]
    assert all(q["type"] == "choice" and q["instructions"] for q in body["questions"])
    catalog = {m.key: m for m in ma.load_catalog()}
    photo, text = body["questions"]
    assert [c["value"] for c in photo["choices"]] == ["m1", "m3", "m8"]
    assert [c["value"] for c in text["choices"]] == ["m2", "m6", "m9", "m10"]
    for choice in photo["choices"] + text["choices"]:
        mission = catalog[choice["value"]]
        assert mission.title in choice["description"]
        assert mission.description in choice["description"]
    assert event["id"]


def test_an_event_without_description_sends_no_empty_description_field(db: _CountingDb) -> None:
    _event(db, 1, description="  ")
    fake = FakeDecisions()
    _run(db, fake, dry_run=True)
    assert "소개" not in fake.bodies[0]["input"]


def test_a_valid_answer_is_applied(db: _CountingDb) -> None:
    _event(db, 1)
    result = _run(db, FakeDecisions(), dry_run=True)
    (assigned,) = result.assignments
    assert (assigned.photo.key, assigned.photo.chosen_by) == ("m8", "model")
    assert (assigned.text.key, assigned.text.chosen_by) == ("m10", "model")
    assert assigned.photo.probabilities["m8"] == pytest.approx(0.9)
    assert assigned.photo.confidence == pytest.approx(0.9)


def _pick_outside(question: dict[str, Any]) -> str | None:
    return "m4" if question["name"] == "photo" else question["choices"][-1]["value"]


def _pick_missing(question: dict[str, Any]) -> str | None:
    return None if question["name"] == "text" else question["choices"][-1]["value"]


def test_an_answer_outside_the_candidates_falls_back_for_that_question(db: _CountingDb) -> None:
    _event(db, 1)  # exhibition: m4 is a performance mission
    (assigned,) = _run(db, FakeDecisions(pick=_pick_outside), dry_run=True).assignments
    assert (assigned.photo.key, assigned.photo.chosen_by) == ("m3", "rule")
    assert assigned.photo.probabilities == {}
    assert (assigned.text.key, assigned.text.chosen_by) == ("m10", "model")


def test_a_missing_answer_falls_back_for_that_question(db: _CountingDb) -> None:
    _event(db, 1)
    (assigned,) = _run(db, FakeDecisions(pick=_pick_missing), dry_run=True).assignments
    assert (assigned.photo.key, assigned.photo.chosen_by) == ("m8", "model")
    assert (assigned.text.key, assigned.text.chosen_by) == ("m2", "rule")


@pytest.mark.parametrize(
    "fake",
    [
        pytest.param(FakeDecisions(status=500), id="http-500"),
        pytest.param(FakeDecisions(status=404), id="http-404"),
        pytest.param(FakeDecisions(raise_exc=httpx.ReadTimeout("slow")), id="timeout"),
        pytest.param(FakeDecisions(raise_exc=httpx.ConnectError("down")), id="no-server"),
    ],
)
def test_a_failed_request_falls_back_for_both_questions(
    db: _CountingDb, fake: FakeDecisions
) -> None:
    _event(db, 1, source="popup_map_kr")
    result = _run(db, fake)
    (assigned,) = result.assignments
    assert (assigned.photo.key, assigned.photo.chosen_by) == ("m5", "rule")
    assert (assigned.text.key, assigned.text.chosen_by) == ("m2", "rule")
    assert result.counts.by_rule == 2 and result.counts.by_model == 0
    assert len(db.rows("missions")) == 2


def test_a_response_that_is_not_json_falls_back() -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<")))
    decider = ma.make_decider(BASE_URL, MODEL, timeout=5.0, client=client)
    catalog = ma.load_catalog()
    assigned = ma.choose(catalog, {"id": 1, "category": "performance", "title": "t"}, decider)
    assert (assigned.photo.key, assigned.photo.chosen_by) == ("m4", "rule")


# ---- targets and rows ---------------------------------------------------------------
def test_events_with_missions_are_never_touched(db: _CountingDb) -> None:
    full = _event(db, 1)
    _mission(db, full["id"], 1)
    _mission(db, full["id"], 2, verification_method="text")
    single = _event(db, 2)
    _mission(db, single["id"], 1)
    empty = _event(db, 3)
    before = db.rows("missions")
    fake = FakeDecisions()
    result = _run(db, fake)
    assert [a.event_id for a in result.assignments] == [empty["id"]]
    assert len(fake.bodies) == 1
    assert (result.counts.seen, result.counts.skipped, result.counts.assigned) == (3, 2, 1)
    after = db.rows("missions")
    assert after[: len(before)] == before
    assert [m["event_id"] for m in after[len(before) :]] == [empty["id"]] * 2


def test_inserted_rows(db: _CountingDb) -> None:
    event = _event(db, 1, category="performance", source="tour_api")
    db.inserts.clear()
    _run(db, FakeDecisions())
    assert len(db.inserts) == 1  # both missions in one request
    table, payload = db.inserts[0]
    assert table == "missions" and len(payload) == 2
    catalog = {m.key: m for m in ma.load_catalog()}
    photo, text = sorted(db.rows("missions", event_id=event["id"]), key=lambda r: r["sort_order"])
    for row, key, order, method in ((photo, "m8", 1, "photo"), (text, "m10", 2, "text")):
        mission = catalog[key]
        assert row["sort_order"] == order and row["verification_method"] == method
        assert (row["title"], row["title_ja"]) == (mission.title, mission.title_ja)
        assert (row["description"], row["description_ja"]) == (
            mission.description,
            mission.description_ja,
        )
        assert row["difficulty"] == "easy" and row["required"] is True
        assert row["is_published"] is True and row["source"] == "catalog"


def test_a_second_run_is_a_no_op(db: _CountingDb) -> None:
    _event(db, 1)
    _event(db, 2)
    _run(db, FakeDecisions())
    rows = db.rows("missions")
    fake = FakeDecisions()
    again = _run(db, fake)
    assert again.counts.assigned == 0 and again.counts.skipped == 2
    assert fake.bodies == [] and db.rows("missions") == rows


def test_dry_run_writes_nothing(db: _CountingDb) -> None:
    _event(db, 1)
    db.inserts.clear()
    result = _run(db, FakeDecisions(), dry_run=True)
    assert result.counts.assigned == 1 and db.inserts == [] and db.rows("missions") == []


def test_event_filter_and_limit(db: _CountingDb) -> None:
    ids = [_event(db, n)["id"] for n in range(5)]
    _mission(db, ids[1])
    result = _run(db, FakeDecisions(), event_ids=[ids[1], ids[3], ids[4]])
    assert (result.counts.seen, result.counts.skipped, result.counts.assigned) == (3, 1, 2)
    assert result.skipped_ids == [ids[1]]
    assert {r["event_id"] for r in db.rows("missions", source="catalog")} == {ids[3], ids[4]}

    limited = _run(db, FakeDecisions(), limit=1)
    assert limited.counts.assigned == 1
    assert [a.event_id for a in limited.assignments] == [ids[0]]


def test_every_page_of_both_tables_is_read(
    db: _CountingDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ma, "PAGE_SIZE", 2)
    ids = [_event(db, n)["id"] for n in range(7)]
    for event_id in ids[:5]:  # 5 events with missions: 10 rows, five pages
        _mission(db, event_id, 1)
        _mission(db, event_id, 2, verification_method="text")
    result = _run(db, FakeDecisions(), dry_run=True)
    assert result.counts.seen == 7 and result.counts.skipped == 5
    assert [a.event_id for a in result.assignments] == ids[5:]


# ---- the command ------------------------------------------------------------------------
@pytest.fixture
def hermetic(monkeypatch: pytest.MonkeyPatch, db: _CountingDb) -> Iterator[_CountingDb]:
    monkeypatch.setenv("DECISION_API_BASE_URL", BASE_URL)
    monkeypatch.setenv("DECISION_MODEL", MODEL)
    get_settings.cache_clear()
    monkeypatch.setattr(assign_missions, "get_supabase", lambda: db)
    yield db
    get_settings.cache_clear()


def _use_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeDecisions) -> None:
    transport = httpx.MockTransport(fake)
    original = ma.make_decider

    def make_decider(base_url: str, model: str, *, timeout: float, client: Any = None) -> Any:
        assert (base_url, model) == (BASE_URL, MODEL)
        return original(base_url, model, timeout=timeout, client=httpx.Client(transport=transport))

    monkeypatch.setattr(assign_missions, "make_decider", make_decider)


def test_command_writes_rows_report_and_summary(
    hermetic: _CountingDb,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = hermetic
    kept = _event(db, 1)
    _mission(db, kept["id"])
    first = _event(db, 2)
    second = _event(db, 3, source="popup_map_kr")
    _use_fake(monkeypatch, FakeDecisions(pick=_pick_missing))
    report = tmp_path / "report.json"

    assert assign_missions.main(["--report", str(report)]) == 0

    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[-1] == (
        "mission assignment: seen=3 skipped=1 assigned=2 by_model=2 by_rule=2 dry_run=false"
    )
    assert "m8=2" in lines and "m2=2" in lines and "m1=0" in lines
    assert len(db.rows("missions", source="catalog")) == 4

    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["model"] == MODEL and data["base_url"] == BASE_URL and data["dry_run"] is False
    assert data["generated_at"].endswith("+09:00")
    by_id = {e["id"]: e for e in data["events"]}
    assert set(by_id) == {first["id"], second["id"]}
    entry = by_id[second["id"]]
    assert entry["kind"] == "popup"
    assert entry["photo"]["key"] == "m8" and entry["photo"]["chosen_by"] == "model"
    assert entry["photo"]["probabilities"]["m8"] == pytest.approx(0.9)
    assert entry["text"] == {"key": "m2", "chosen_by": "rule"}
    assert data["skipped_event_ids"] == [kept["id"]]


def test_command_dry_run_with_events(
    hermetic: _CountingDb, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = hermetic
    ids = [_event(db, n)["id"] for n in range(3)]
    _use_fake(monkeypatch, FakeDecisions())
    assert assign_missions.main(["--dry-run", "--event", str(ids[0]), str(ids[2])]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert out[-1].startswith("mission assignment (dry run): seen=2 skipped=0 assigned=2")
    assert out[-1].endswith("dry_run=true")
    assert db.rows("missions") == []


def test_command_stops_on_a_broken_catalog_before_the_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "catalog.json"
    broken.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(ma, "CATALOG_PATH", broken)

    def no_database() -> Any:
        raise AssertionError("the database must not be opened")

    monkeypatch.setattr(assign_missions, "get_supabase", no_database)
    assert assign_missions.main([]) == assign_missions.EXIT_FAILED
    assert "mission catalog" in capsys.readouterr().err


def test_command_database_error_is_a_non_zero_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Broken:
        def table(self, name: str) -> Any:
            raise RuntimeError("database down")

    monkeypatch.setattr(assign_missions, "get_supabase", lambda: Broken())
    _use_fake(monkeypatch, FakeDecisions())
    get_settings.cache_clear()
    monkeypatch.setenv("DECISION_API_BASE_URL", BASE_URL)
    monkeypatch.setenv("DECISION_MODEL", MODEL)
    assert assign_missions.main([]) == assign_missions.EXIT_FAILED
    assert "database" in capsys.readouterr().err
    get_settings.cache_clear()


def test_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DECISION_API_BASE_URL", "DECISION_MODEL", "DECISION_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.decision_api_base_url == "http://127.0.0.1:1234/v1"
        assert settings.decision_model == "d1-2b"
        assert settings.decision_timeout_seconds == 60
    finally:
        get_settings.cache_clear()


# ---- hardening (review of 968dec9) ----------------------------------------------------
@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda d: [
                m.__setitem__("fits", ["exhibition"])
                for m in d["missions"]
                if m["verification_method"] == "text"
            ],
            id="performance-has-no-text-candidate",
        ),
        pytest.param(
            lambda d: [
                m.__setitem__("fits", ["exhibition"])
                for m in d["missions"]
                if m["key"] in ("m1", "m8")
            ],
            id="other-kind-has-no-photo-candidate",
        ),
    ],
)
def test_a_catalog_with_a_kind_lacking_a_method_is_refused(
    tmp_path: Path, change: Callable[[dict[str, Any]], None]
) -> None:
    with pytest.raises(ma.CatalogError, match="no .* candidate"):
        ma.load_catalog(_broken(tmp_path / "catalog.json", change))


class _Sequenced:
    """Fails or answers per request, in order: True = answer, False = time out."""

    def __init__(self, plan: list[bool]) -> None:
        self.plan = list(plan)
        self.calls = 0
        self.ok = FakeDecisions()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if not self.plan.pop(0):
            raise httpx.ReadTimeout("no answer")
        return self.ok(request)

    def decider(self) -> ma.Decider:
        client = httpx.Client(transport=httpx.MockTransport(self))
        return ma.make_decider(BASE_URL, MODEL, timeout=5.0, client=client)


def test_three_consecutive_failures_stop_the_model_for_the_rest_of_the_run(
    db: _CountingDb,
) -> None:
    for n in range(6):
        _event(db, n)
    fake = _Sequenced([True, False, False, False, True, True])
    result = ma.assign_missions(db, ma.load_catalog(), fake.decider())
    assert fake.calls == 4  # one answer, three failures, then no more requests
    assert result.model_stopped is True
    chosen = [(a.photo.chosen_by, a.text.chosen_by) for a in result.assignments]
    assert chosen == [("model", "model")] + [("rule", "rule")] * 5
    assert (result.counts.by_model, result.counts.by_rule) == (2, 10)
    assert len(db.rows("missions")) == 12


def test_a_success_resets_the_failure_count(db: _CountingDb) -> None:
    for n in range(7):
        _event(db, n)
    fake = _Sequenced([False, False, True, False, False, True, False])
    result = ma.assign_missions(db, ma.load_catalog(), fake.decider(), dry_run=True)
    assert fake.calls == 7 and result.model_stopped is False
    assert result.counts.by_model == 4


def test_the_summary_output_says_the_model_was_stopped(
    hermetic: _CountingDb, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for n in range(5):
        _event(hermetic, n)
    _use_fake(monkeypatch, FakeDecisions(raise_exc=httpx.ReadTimeout("no answer")))
    assert assign_missions.main(["--dry-run"]) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[-2] == (
        "decision model: stopped after 3 consecutive failures; the rule answered the rest"
    )
    assert lines[-1].endswith("by_model=0 by_rule=10 dry_run=true")


def _raw_decider(answers: list[Any]) -> ma.Decider:
    # json.dumps writes NaN and Infinity literals, as a non-strict server could
    content = json.dumps({"model": MODEL, "answers": answers}).encode()
    headers = {"content-type": "application/json"}
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, content=content, headers=headers)
        )
    )
    return ma.make_decider(BASE_URL, MODEL, timeout=5.0, client=client)


_EXHIBITION = {"id": 1, "category": "exhibition", "title": "t"}


@pytest.mark.parametrize(
    "photo",
    [
        pytest.param({"type": "choice", "name": "photo", "choice": ["m3"]}, id="choice-list"),
        pytest.param({"type": "choice", "name": "photo", "choice": {"x": 1}}, id="choice-object"),
        pytest.param({"type": "choice", "name": "photo", "choice": 8}, id="choice-number"),
        pytest.param(
            _answer("photo", "m8", {"m8": 0.9})
            | {"probabilities": [{"value": "m8", "probability": None}]},
            id="probability-null",
        ),
        pytest.param(
            _answer("photo", "m8", {"m8": 0.9})
            | {"probabilities": [{"value": "m8", "probability": "0.9"}]},
            id="probability-string",
        ),
        pytest.param(
            _answer("photo", "m8", {"m8": 0.9})
            | {"probabilities": [{"value": "m8", "probability": float("nan")}]},
            id="probability-nan",
        ),
        pytest.param(
            _answer("photo", "m8", {"m8": 0.9})
            | {"probabilities": [{"value": "m8", "probability": float("inf")}]},
            id="probability-inf",
        ),
        pytest.param(
            _answer("photo", "m8", {"m8": 0.9})
            | {"probabilities": [{"value": "m8", "probability": True}]},
            id="probability-bool",
        ),
        pytest.param(
            _answer("photo", "m8", {"m8": 0.9}) | {"probabilities": {"m8": 0.9}},
            id="probabilities-object",
        ),
        pytest.param(
            _answer("photo", "m8", {"m8": 0.9}) | {"probabilities": ["m8"]},
            id="probability-item-not-object",
        ),
        pytest.param(
            _answer("photo", "m8", {"m8": 0.9}) | {"confidence": "high"},
            id="confidence-string",
        ),
        pytest.param("photo", id="answer-not-object"),
    ],
)
def test_strange_answer_shapes_end_in_the_rule(photo: Any) -> None:
    text = _answer("text", "m9", {"m2": 0.1, "m6": 0.1, "m9": 0.7, "m10": 0.1})
    assigned = ma.choose(ma.load_catalog(), _EXHIBITION, _raw_decider([photo, text]))
    assert (assigned.photo.key, assigned.photo.chosen_by) == ("m3", "rule")
    assert (assigned.text.key, assigned.text.chosen_by) == ("m9", "model")
    assert assigned.request_failed is False  # an odd answer is not a failed request


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"answers": "m3"}, id="answers-string"),
        pytest.param({"answers": [None, 3]}, id="answers-not-objects"),
        pytest.param(["m3"], id="body-list"),
    ],
)
def test_strange_response_bodies_end_in_the_rule(body: Any) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
    decider = ma.make_decider(BASE_URL, MODEL, timeout=5.0, client=client)
    assigned = ma.choose(ma.load_catalog(), _EXHIBITION, decider)
    assert (assigned.photo.chosen_by, assigned.text.chosen_by) == ("rule", "rule")


def test_reads_do_not_depend_on_the_server_row_cap(db: _CountingDb) -> None:
    from tests.test_rpc_idempotency import _Response

    class CappedSupabase(_CountingDb):
        """A server whose row cap (2) is far below PAGE_SIZE (1000)."""

        def _execute(self, query: Any) -> Any:
            response = super()._execute(query)
            if query._verb == "select" and isinstance(response.data, list):
                return _Response(response.data[:2], response.count)
            return response

    capped = CappedSupabase()
    ids = [_event(capped, n)["id"] for n in range(7)]
    for event_id in ids[:5]:  # 10 mission rows, five capped pages
        _mission(capped, event_id, 1)
        _mission(capped, event_id, 2, verification_method="text")
    assert ma.PAGE_SIZE == 1000
    result = ma.assign_missions(capped, ma.load_catalog(), FakeDecisions().decider())
    assert (result.counts.seen, result.counts.skipped) == (7, 5)
    assert [a.event_id for a in result.assignments] == ids[5:]
    again = ma.assign_missions(capped, ma.load_catalog(), FakeDecisions().decider())
    assert again.counts.assigned == 0 and again.counts.skipped == 7
