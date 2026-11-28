"""D11: give every event without missions one photo and one text mission from the catalog.

The rule decides which catalog missions fit an event (its kind against each mission's
`fits`); the local decision model only ranks those candidates. When the model fails or
answers outside the candidates, a fixed rule answers instead. Events that already have
any mission are never touched. The API never calls this; only `pipelines.assign_missions`.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

CATALOG_PATH = Path(__file__).resolve().parents[2] / "pipelines" / "data" / "mission_catalog.json"
METHODS = ("photo", "text")
FITS = ("all", "exhibition", "performance", "festival", "popup")
POPUP_SOURCE = "popup_map_kr"
CATEGORY_KINDS = ("exhibition", "performance", "festival")
KIND_KO = {
    "exhibition": "전시",
    "performance": "공연",
    "festival": "축제",
    "popup": "팝업스토어",
    "other": "기타 행사",
}
INSTRUCTIONS = {
    "photo": "이 행사에 가장 잘 어울리는 사진 미션은 무엇인가?",
    "text": "이 행사에 가장 잘 어울리는 글 미션은 무엇인가?",
}
DESCRIPTION_LIMIT = 300
EVENT_COLUMNS = "id,source,category,title,venue_name,area,region,description"
PAGE_SIZE = 1000
_TEXT_FIELDS = ("title", "description", "title_ja", "description_ja")


class CatalogError(ValueError):
    """The catalog file is missing, unreadable or does not have the expected shape."""


@dataclass(frozen=True)
class CatalogMission:
    key: str
    number: int
    title: str
    description: str
    title_ja: str
    description_ja: str
    verification_method: str
    fits: tuple[str, ...]


@dataclass
class Choice:
    key: str
    chosen_by: str  # "model" or "rule"
    probabilities: dict[str, float] = field(default_factory=dict)
    confidence: float | None = None

    def as_report(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"key": self.key, "chosen_by": self.chosen_by}
        if self.chosen_by == "model":
            entry["probabilities"] = self.probabilities
            entry["confidence"] = self.confidence
        return entry


@dataclass
class Assignment:
    event_id: Any
    kind: str
    photo: Choice
    text: Choice


@dataclass
class AssignmentCounts:
    seen: int = 0
    skipped: int = 0
    assigned: int = 0
    by_model: int = 0
    by_rule: int = 0

    def summary(self, dry_run: bool) -> str:
        return (
            f"seen={self.seen} skipped={self.skipped} assigned={self.assigned} "
            f"by_model={self.by_model} by_rule={self.by_rule} dry_run={str(dry_run).lower()}"
        )


@dataclass
class AssignmentRun:
    counts: AssignmentCounts
    assignments: list[Assignment]
    skipped_ids: list[Any]
    per_key: dict[str, int]


Decider = Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]]


# ---- catalog ------------------------------------------------------------------------
def _mission(raw: Any) -> CatalogMission:
    if not isinstance(raw, dict):
        raise CatalogError("every mission must be an object")
    try:
        key, number, method, fits = (
            raw["key"],
            raw["number"],
            raw["verification_method"],
            raw["fits"],
        )
        texts = {name: raw[name] for name in _TEXT_FIELDS}
    except KeyError as exc:
        raise CatalogError(f"mission field missing: {exc.args[0]}") from exc
    if not isinstance(key, str) or not key.strip():
        raise CatalogError("mission key must be a non-empty string")
    if method not in METHODS:
        raise CatalogError(f"{key}: unknown verification_method {method!r}")
    if not isinstance(fits, list) or not fits or any(f not in FITS for f in fits):
        raise CatalogError(f"{key}: fits must be a non-empty list from {', '.join(FITS)}")
    for name, value in texts.items():
        if not isinstance(value, str) or not value.strip():
            raise CatalogError(f"{key}: {name} must be non-empty text")
    return CatalogMission(key, int(number), **texts, verification_method=method, fits=tuple(fits))


def load_catalog(path: Path | None = None) -> list[CatalogMission]:
    """Read and validate the catalog: ten unique keys, both methods, known `fits`, texts."""
    path = path or CATALOG_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CatalogError(f"cannot read {path.name}: {type(exc).__name__}") from exc
    raw = data.get("missions") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise CatalogError("the file has no missions list")
    missions = [_mission(item) for item in raw]
    keys = [m.key for m in missions]
    if len(missions) != 10 or len(set(keys)) != 10:
        raise CatalogError(f"expected ten unique missions, found {len(set(keys))} of {len(keys)}")
    for method in METHODS:
        if not any(m.verification_method == method for m in missions):
            raise CatalogError(f"no {method} mission in the catalog")
    return missions


# ---- selection ------------------------------------------------------------------------
def event_kind(event: dict[str, Any]) -> str:
    """`popup` by source (pop-ups are stored as exhibitions), else the category, else `other`."""
    if event.get("source") == POPUP_SOURCE:
        return "popup"
    category = event.get("category")
    return category if category in CATEGORY_KINDS else "other"


def candidates(catalog: list[CatalogMission], kind: str) -> dict[str, list[CatalogMission]]:
    """Missions whose `fits` has `all` or the kind, by method, in catalog order."""
    fitting = [m for m in catalog if "all" in m.fits or kind in m.fits]
    return {method: [m for m in fitting if m.verification_method == method] for method in METHODS}


def rule_choice(options: list[CatalogMission]) -> str:
    """The first candidate specific to the kind, else the first candidate."""
    specific = [m for m in options if "all" not in m.fits]
    return (specific or options)[0].key


def event_input(event: dict[str, Any], kind: str) -> str:
    parts = [f"행사: {(event.get('title') or '').strip()}", f"분류: {KIND_KO[kind]}"]
    if event.get("venue_name"):
        parts.append(f"장소: {str(event['venue_name']).strip()}")
    place = event.get("region") or event.get("area")
    if place:
        parts.append(f"지역: {str(place).strip()}")
    description = " ".join(str(event.get("description") or "").split())
    if description:
        parts.append(f"소개: {description[:DESCRIPTION_LIMIT]}")
    return ". ".join(parts) + "."


def questions_for(options: dict[str, list[CatalogMission]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "choice",
            "name": method,
            "instructions": INSTRUCTIONS[method],
            "choices": [
                {"value": m.key, "description": f"{m.title}: {m.description}"}
                for m in options[method]
            ],
        }
        for method in METHODS
    ]


def make_decider(
    base_url: str, model: str, *, timeout: float, client: httpx.Client | None = None
) -> Decider:
    """POST `{base_url}/decisions` and return its `answers`. Raises on any failure."""
    url = f"{base_url.rstrip('/')}/decisions"
    http = client or httpx.Client(timeout=timeout)

    def decide(text: str, questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        body = {"model": model, "input": text, "questions": questions}
        response = http.post(url, json=body, timeout=timeout)
        response.raise_for_status()
        answers = response.json().get("answers")
        if not isinstance(answers, list):
            raise ValueError("no answers in the response")
        return answers

    return decide


def _probabilities(answer: dict[str, Any]) -> dict[str, float]:
    found: dict[str, float] = {}
    for item in answer.get("probabilities") or []:
        if isinstance(item, dict) and "value" in item and "probability" in item:
            found[str(item["value"])] = float(item["probability"])
    return found


def choose(catalog: list[CatalogMission], event: dict[str, Any], decider: Decider) -> Assignment:
    """One decision request with two questions; each question falls back to the rule alone."""
    kind = event_kind(event)
    options = candidates(catalog, kind)
    answers: dict[str, dict[str, Any]] = {}
    try:
        for answer in decider(event_input(event, kind), questions_for(options)):
            if isinstance(answer, dict) and isinstance(answer.get("name"), str):
                answers[answer["name"]] = answer
    except Exception as exc:  # the rule answers; never stop the run, never log the body
        logger.warning("decision failed for event %s: %s", event.get("id"), type(exc).__name__)

    chosen: dict[str, Choice] = {}
    for method in METHODS:
        allowed = {m.key for m in options[method]}
        answer = answers.get(method) or {}
        key = answer.get("choice")
        if key in allowed:
            confidence = answer.get("confidence")
            chosen[method] = Choice(
                key,
                "model",
                _probabilities(answer),
                float(confidence) if isinstance(confidence, int | float) else None,
            )
        else:
            chosen[method] = Choice(rule_choice(options[method]), "rule")
    return Assignment(event.get("id"), kind, chosen["photo"], chosen["text"])


# ---- database ---------------------------------------------------------------------------
def _read_all(client: Any, table: str, columns: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    start = 0
    while True:  # PostgREST caps one response (1000 rows by default)
        page = (
            client.table(table)
            .select(columns)
            .order("id")
            .range(start, start + PAGE_SIZE - 1)
            .execute()
        ).data or []
        rows.extend(page)
        if len(page) < PAGE_SIZE:
            return rows
        start += PAGE_SIZE


def mission_rows(catalog: list[CatalogMission], assignment: Assignment) -> list[dict[str, Any]]:
    by_key = {m.key: m for m in catalog}
    rows = []
    for order, choice in enumerate((assignment.photo, assignment.text), start=1):
        mission = by_key[choice.key]
        rows.append(
            {
                "event_id": assignment.event_id,
                "title": mission.title,
                "title_ja": mission.title_ja,
                "description": mission.description,
                "description_ja": mission.description_ja,
                "difficulty": "easy",
                "verification_method": mission.verification_method,
                "required": True,
                "is_published": True,
                "source": "catalog",
                "sort_order": order,
            }
        )
    return rows


def assign_missions(
    client: Any,
    catalog: list[CatalogMission],
    decider: Decider,
    *,
    event_ids: list[Any] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
) -> AssignmentRun:
    """Assign two catalog missions to each event that has no mission row at all."""
    events = _read_all(client, "events", EVENT_COLUMNS)
    if event_ids is not None:
        wanted = set(event_ids)
        events = [e for e in events if e["id"] in wanted]
    with_missions = {row["event_id"] for row in _read_all(client, "missions", "id,event_id")}

    counts = AssignmentCounts(seen=len(events))
    skipped = [e["id"] for e in events if e["id"] in with_missions]
    counts.skipped = len(skipped)
    targets = [e for e in events if e["id"] not in with_missions]
    if limit is not None:
        targets = targets[:limit]

    per_key = {m.key: 0 for m in catalog}
    assignments: list[Assignment] = []
    for event in targets:
        assignment = choose(catalog, event, decider)
        if not dry_run:  # both rows in one request: an event never ends up with one mission
            client.table("missions").insert(mission_rows(catalog, assignment)).execute()
        assignments.append(assignment)
        counts.assigned += 1
        for choice in (assignment.photo, assignment.text):
            per_key[choice.key] += 1
            if choice.chosen_by == "model":
                counts.by_model += 1
            else:
                counts.by_rule += 1
    return AssignmentRun(counts, assignments, skipped, per_key)
