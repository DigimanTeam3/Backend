"""AI concierge (S16), 予約券 saved conditions (S17) and notifications (S18).

INV-8 shapes this module:
- Voice audio is only ever an in-memory `bytes` object handed to OpenAI; it is never
  written to disk, Storage or a log, and the reference is dropped after the call.
- Recommendations are grounded in real `events` rows: the LLM extracts search conditions,
  `app.services.events.list_events` finds the rows, and the response `events` list is built
  from those rows only. An LLM answer can add wording, never an event.
- Any OpenAI problem (no key, HTTP error, bad output, refusal, the shared 10 s budget)
  falls back to a deterministic keyword search; it never becomes a 4xx/5xx.

The three `request_*` coroutines are the only code that touches the OpenAI SDK, and
they are called by bare name so tests can monkeypatch them. Module constants are read
at call time for the same reason. User text, history, transcripts and replies are never
logged; a fallback logs only the exception class name.
"""

import asyncio
import json
import logging
import math
import re
import struct
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Iterator
from datetime import date, timedelta
from typing import Any, Literal

import httpx
from openai import APITimeoutError, AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam
from pydantic import TypeAdapter
from starlette.concurrency import run_in_threadpool
from supabase import Client

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.core.mapping import VALID_AREAS, VALID_CATEGORIES
from app.core.time import now_kst, parse_datetime, to_kst, to_kst_iso
from app.schemas.concierge import (
    ChatTurn,
    ConciergeEvent,
    ConciergeFilters,
    ConciergeMessageRequest,
    ConciergeMessageResponse,
    ExtractedConditions,
    Notification,
    NotificationListResponse,
    RecommendationDraft,
    SavedCondition,
    SavedConditionCreate,
    SavedConditionListResponse,
    TranscribeResponse,
)
from app.schemas.event import EventSummary
from app.schemas.reward import EventBrief
from app.services.events import (
    MAX_BIGINT,
    MAX_DATE_YEAR,
    MAX_EVENT_ID_DIGITS,
    MAX_KEYWORD_LENGTH,
    MIN_DATE_YEAR,
    EventListQuery,
    list_events,
    sanitize_keyword,
)

logger = logging.getLogger(__name__)

OPENAI_TIMEOUT_SECONDS: float = 10.0
MAX_AUDIO_BYTES: int = 1024 * 1024  # exactly this many bytes is accepted
RATE_LIMIT_MAX_REQUESTS: int = 10
RATE_LIMIT_WINDOW_SECONDS: float = 60.0
MAX_CLARIFYING_TURNS: int = 2
MAX_RECOMMENDED_EVENTS: int = 3

REPLY_NOT_FOUND_JA: str = (
    "条件に合うイベントが見つかりませんでした。予約券を保存すると、"
    "新しいイベントが登録されたときにお知らせします。"
)
REPLY_FALLBACK_SPEAKING_JA: str = (
    "条件に近いイベントを見つけました。詳細をチェックしてみてください。"
)
# A model-path search whose keywords matched nothing is answered from the same date, area
# and category without them; the reply says so instead of claiming the words matched.
REPLY_RELAXED_KEYWORDS_JA: str = "{words}に一致するイベントは見つかりませんでした。"
REPLY_RELAXED_KEYWORDS_SHORT_JA: str = "キーワードに一致するイベントは見つかりませんでした。"
REPLY_RELAXED_CONDITIONS_JA: str = "代わりに、{conditions}の条件に合うイベントをご紹介します。"
FREE_LABEL_JA: str = "無料"
REPLY_RELAXED_ANY_JA: str = "代わりに、開催中・開催予定のイベントをご紹介します。"
REPLY_CLARIFY_DEFAULT_JA: str = (
    "どんなイベントをお探しですか？日にちやエリア、ジャンルを教えてください。"
)

MAX_KEYWORDS = 5
MAX_REPLY_LENGTH = 300
MAX_REASON_LENGTH = 200
MAX_RATE_LIMIT_KEYS = 10_000  # hard bound on limiter memory
MAX_LIST_ROWS = 100

ALLOWED_COMPANIONS = ("alone", "together")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_ID_RE = re.compile(r"[0-9]+")
_WEEKDAYS_JA = ("月", "火", "水", "木", "金", "土", "日")


# --------------------------------------------------------------------------
# Rate limit: in-memory sliding window per (bucket, client ip)
# --------------------------------------------------------------------------

_rate_lock = threading.Lock()
# Insertion order is last-hit order (a hit re-inserts its key), so the first keys are the stalest.
_rate_hits: dict[tuple[str, str], deque[float]] = {}


def _monotonic() -> float:
    return time.monotonic()


def _evict_stale(cutoff: float) -> None:
    """Drop keys with no hit inside the window, then the stalest keys above the hard bound."""
    for key in [key for key, hits in _rate_hits.items() if not hits or hits[-1] <= cutoff]:
        del _rate_hits[key]
    while len(_rate_hits) > MAX_RATE_LIMIT_KEYS:
        del _rate_hits[next(iter(_rate_hits))]


def check_rate_limit(bucket: str, client_key: str, limit: int | None = None) -> None:
    """Count one request; the 11th inside the window raises `429 RATE_LIMITED`.

    `limit` overrides `RATE_LIMIT_MAX_REQUESTS` for one bucket (speech allows more).
    A rejected request is not recorded, so a client is let in again as soon as its
    oldest accepted request leaves the window.
    """
    max_requests = RATE_LIMIT_MAX_REQUESTS if limit is None else limit
    now = _monotonic()
    window = RATE_LIMIT_WINDOW_SECONDS
    cutoff = now - window
    key = (bucket, client_key)
    with _rate_lock:
        hits = _rate_hits.pop(key, None) or deque()
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if len(hits) >= max_requests:
            _rate_hits[key] = hits
            retry_after = max(1, math.ceil(hits[0] + window - now))
            raise AppError(
                429,
                "RATE_LIMITED",
                "Too many requests; try again later",
                headers={"Retry-After": str(retry_after)},
            )
        hits.append(now)
        _rate_hits[key] = hits
        if len(_rate_hits) > MAX_RATE_LIMIT_KEYS // 2:
            _evict_stale(cutoff)


def reset_rate_limits() -> None:
    with _rate_lock:
        _rate_hits.clear()


# --------------------------------------------------------------------------
# OpenAI seams (the only code that touches the SDK)
# --------------------------------------------------------------------------


def _openai_client() -> AsyncOpenAI:
    """A fresh client per call: no retries, and the SDK never outlives the budget."""
    api_key = get_settings().openai_api_key
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured")
    return AsyncOpenAI(api_key=api_key, timeout=OPENAI_TIMEOUT_SECONDS, max_retries=0)


def _nullable_enum(values: tuple[str, ...]) -> dict[str, Any]:
    return {"anyOf": [{"type": "string", "enum": list(values)}, {"type": "null"}]}


_NULLABLE_STRING: dict[str, Any] = {"type": ["string", "null"]}
_STRING_LIST: dict[str, Any] = {"type": "array", "items": {"type": "string"}}

# Written by hand for Structured Outputs strict mode: every property required, no defaults.
_EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "dateFrom",
        "dateTo",
        "area",
        "category",
        "companion",
        "keywords",
        "missing",
        "clarifyingQuestionJa",
    ],
    "properties": {
        "dateFrom": _NULLABLE_STRING,
        "dateTo": _NULLABLE_STRING,
        "area": _nullable_enum(VALID_AREAS),
        "category": _nullable_enum(VALID_CATEGORIES),
        "companion": _nullable_enum(ALLOWED_COMPANIONS),
        "keywords": _STRING_LIST,
        "missing": _STRING_LIST,
        "clarifyingQuestionJa": _NULLABLE_STRING,
    },
}


def _recommendation_schema(event_ids: list[int]) -> dict[str, Any]:
    # `eventId` is an enum of the DB ids, so the model cannot even name another event.
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["reply", "items"],
        "properties": {
            "reply": {"type": "string"},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["eventId", "reasonJa"],
                    "properties": {
                        "eventId": {"type": "integer", "enum": event_ids},
                        "reasonJa": {"type": "string"},
                    },
                },
            },
        },
    }


_EXTRACTION_PROMPT = """\
あなたはソウルのイベント検索アシスタントです。ユーザーの依頼から検索条件を抽出し、JSONで返します。
今日は {today}（{weekday}曜日、韓国時間）です。
「今日」「明日」「今週末」「来週」などの相対的な日付はこの日付を基準に
YYYY-MM-DD に変換して dateFrom と dateTo に入れてください。週末は土曜日から日曜日です。
- area: 鍾路・中区・明洞・東大門なら jongno-jung、麻浦・弘大・新村・西大門なら mapo-seodaemun、
  龍山・梨泰院・汝矣島なら yongsan-yeouido、江南・蚕室・松坡なら gangnam-songpa。不明なら null。
- category: 祭り・フェスティバルは festival、展示・美術館・博物館は exhibition、
  公演・コンサート・ミュージカル・演劇は performance。不明なら null。
- companion: 一人で行くなら alone、友達・家族・恋人などと行くなら together。不明なら null。
- keywords: イベント名や会場名、テーマなど具体的な単語だけ。イベントのタイトルは韓国語
  （日本語訳がある場合もある）なので、同じ意味の日本語と韓国語の両方を入れてください
  （例: "ランタン", "등불"）。
  同行者・日付・エリア・ジャンルを表す語や「イベント」「おすすめ」は入れない。
- missing: 依頼があいまいすぎて検索がまったくできないときだけ、足りない条件の名前を入れる。
  日付やエリアが無いだけなら検索できるので空配列にする。
- clarifyingQuestionJa: missing が空でないときだけ、それを尋ねる短い日本語の質問。それ以外は null。
会話履歴がある場合は、履歴の内容も合わせて条件を決めてください。"""

_RECOMMENDATION_PROMPT = """\
あなたはソウルのイベントを紹介するアシスタントです。返答はすべて日本語で書いてください。
次のJSONの events はデータベースから取得した実在のイベントです。
紹介してよいのはこの events だけです。
- items には events の id だけを eventId として使い、
  それぞれに reasonJa（200文字以内の推薦理由）を書く。
- reasonJa と reply には events に書かれた事実だけを使う。日時・料金・場所などを推測で付け足さない。
- events に無いイベントの名前や id を出さない。
- reply はユーザーの依頼に対する全体の返答で、300文字以内。"""


def _completion_content(completion: Any) -> str:
    """The JSON text of a structured-output completion; refusals and cut-offs raise."""
    choice = completion.choices[0]
    if choice.finish_reason != "stop":
        raise ValueError(f"completion finished with {choice.finish_reason!r}")
    message = choice.message
    if message.refusal or not message.content:
        raise ValueError("completion has no content")
    return message.content


async def _structured_completion(
    messages: list[ChatCompletionMessageParam], schema_name: str, schema: dict[str, Any]
) -> str:
    client = _openai_client()
    try:
        async with client:
            completion = await client.chat.completions.create(
                model=get_settings().openai_model,
                messages=messages,
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": schema_name, "strict": True, "schema": schema},
                },
                temperature=0,
            )
    except APITimeoutError:
        raise TimeoutError("OpenAI request timed out") from None
    return _completion_content(completion)


SPEECH_INSTRUCTIONS_JA: str = (
    "日本語のネイティブ話者として話してください。"
    "イベント案内カウンターの係員のように、明るく、丁寧で、落ち着いた自然な口調で。"
)


async def request_speech(text: str) -> bytes:
    """Text to mp3 with the configured model and voice; text and audio stay in memory."""
    settings = get_settings()
    client = _openai_client()
    try:
        async with client:
            result = await client.audio.speech.create(
                model=settings.openai_tts_model,
                voice=settings.openai_tts_voice,
                input=text,
                instructions=SPEECH_INSTRUCTIONS_JA,
                response_format="mp3",
            )
    except APITimeoutError:
        raise TimeoutError("OpenAI request timed out") from None
    return result.content


# D15: ElevenLabs text to speech, plain httpx (no SDK)
ELEVENLABS_TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
ELEVENLABS_OUTPUT_FORMAT = "mp3_44100_128"
# The asyncio limits in `speak()` decide; this only bounds a connection that hangs.
ELEVENLABS_HTTP_TIMEOUT = httpx.Timeout(OPENAI_TIMEOUT_SECONDS, connect=3.0)
_PROVIDER_CODE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class SpeechProviderError(Exception):
    """A non-200 answer: the HTTP status and the provider's error code, nothing else."""

    def __init__(self, status: int, code: str | None) -> None:
        super().__init__(f"status={status} code={code or '-'}")
        self.status = status
        self.code = code


class NotAudioAnswer(Exception):
    """A 200 whose content type is not `audio/*` (a proxy or a captive page, say)."""


def _elevenlabs_client() -> httpx.AsyncClient:
    """Test seam: tests replace this to return a client on an `httpx.MockTransport`."""
    return httpx.AsyncClient(timeout=ELEVENLABS_HTTP_TIMEOUT)


def _provider_error_code(response: httpx.Response) -> str | None:
    """`detail.code`, or the older `detail.status`; only a short token, never a message."""
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return None
    if not isinstance(detail, dict):
        return None
    for field in ("code", "status"):
        value = detail.get(field)
        if isinstance(value, str) and _PROVIDER_CODE.match(value):
            return value
    return None


async def request_elevenlabs_speech(text: str, model: str) -> bytes:
    """Text to mp3 with one ElevenLabs model and the configured voice, in memory only."""
    settings = get_settings()
    url = ELEVENLABS_TTS_URL.format(voice_id=settings.elevenlabs_voice_id)
    try:
        async with _elevenlabs_client() as client:
            response = await client.post(
                url,
                params={"output_format": ELEVENLABS_OUTPUT_FORMAT},
                headers={"xi-api-key": settings.elevenlabs_api_key, "Accept": "audio/mpeg"},
                json={"text": text, "model_id": model, "language_code": "ja"},
            )
    except httpx.TimeoutException:
        raise TimeoutError("ElevenLabs request timed out") from None
    if response.status_code != 200:
        raise SpeechProviderError(response.status_code, _provider_error_code(response))
    if not response.headers.get("content-type", "").strip().lower().startswith("audio/"):
        raise NotAudioAnswer  # a failed try: the fallback is asked and nothing is cached
    return response.content


async def request_transcription(audio: bytes, filename: str, content_type: str) -> str:
    """Speech to text with the configured model; the bytes go to OpenAI from memory only."""
    client = _openai_client()
    try:
        async with client:
            result = await client.audio.transcriptions.create(
                file=(filename, audio, content_type),
                model=get_settings().openai_transcribe_model,
                language="ja",
                response_format="json",
            )
    except APITimeoutError:
        raise TimeoutError("OpenAI request timed out") from None
    text = getattr(result, "text", None)
    if not isinstance(text, str):
        raise ValueError("transcription has no text")
    return text


async def request_extraction(
    text: str, history: list[ChatTurn], today: date
) -> ExtractedConditions:
    system = _EXTRACTION_PROMPT.format(
        today=today.isoformat(), weekday=_WEEKDAYS_JA[today.weekday()]
    )
    messages: list[ChatCompletionMessageParam] = [{"role": "system", "content": system}]
    messages += [{"role": turn.role, "content": turn.content} for turn in history]
    messages.append({"role": "user", "content": text})
    content = await _structured_completion(messages, "extracted_conditions", _EXTRACTION_SCHEMA)
    return ExtractedConditions.model_validate_json(content)


def _event_context(event: EventSummary) -> dict[str, Any]:
    return {
        "id": event.id,
        "title": event.title,
        "titleJa": event.title_ja,
        "category": event.category,
        "startDate": event.start_date,
        "endDate": event.end_date,
        "venueName": event.venue_name,
        "venueNameJa": event.venue_name_ja,
        "isFree": event.is_free,
    }


async def request_recommendation(
    text: str, filters: ConciergeFilters, events: list[EventSummary]
) -> RecommendationDraft:
    context = {
        "request": text,
        "filters": filters.model_dump(by_alias=True),
        "events": [_event_context(event) for event in events],
    }
    messages: list[ChatCompletionMessageParam] = [
        {"role": "system", "content": _RECOMMENDATION_PROMPT},
        {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
    ]
    schema = _recommendation_schema([event.id for event in events])
    content = await _structured_completion(messages, "recommendation", schema)
    return RecommendationDraft.model_validate_json(content)


# --------------------------------------------------------------------------
# S16 transcription
# --------------------------------------------------------------------------

_AUDIO_TYPES: dict[str, str] = {
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/mp4": "mp4",
    "video/mp4": "mp4",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/vnd.wave": "wav",
    "audio/ogg": "ogg",
    "application/ogg": "ogg",
}
_CANONICAL_AUDIO_TYPES: dict[str, str] = {
    "webm": "audio/webm",
    "mp4": "audio/mp4",
    "m4a": "audio/mp4",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
}


# --------------------------------------------------------------------------
# S16 audio duration, read from the container in memory (INV-8: nothing on disk)
# --------------------------------------------------------------------------

MAX_AUDIO_SECONDS: float = 15.0
# A recorder stopped by a 15 s timer measures slightly over 15 s, so the refusal starts
# above MAX_AUDIO_SECONDS + this margin (16.0 s itself is accepted).
AUDIO_DURATION_TOLERANCE_SECONDS: float = 1.0
# Container elements visited for one clip, which bounds the CPU a hostile 1 MB input can
# cost (about 0.2 s at worst). A real 1 MB recording needs far fewer: Opus at 32 kbps is
# about 12,500 WebM blocks. When it runs out, WebM and Ogg keep the duration measured so
# far (a lower bound) and the other formats count as unknown.
_MAX_CONTAINER_ELEMENTS = 50_000


class _UnknownDuration(Exception):
    """Raised inside the parsers; `audio_duration_seconds` turns it into None."""


class _Budget:
    def __init__(self) -> None:
        self.left = _MAX_CONTAINER_ELEMENTS

    def spend(self, count: int = 1) -> None:
        if not self.take(count):
            raise _UnknownDuration

    def take(self, count: int = 1) -> bool:
        """Spend `count`; False once the budget is used up."""
        self.left -= count
        return self.left >= 0


def _uint(data: bytes, pos: int, size: int, order: Literal["big", "little"] = "big") -> int:
    if pos < 0 or size <= 0 or pos + size > len(data):
        raise _UnknownDuration
    return int.from_bytes(data[pos : pos + size], order)


def audio_duration_seconds(data: bytes) -> float | None:
    """Seconds of audio the container says it holds, or None when that cannot be read.

    The format is recognised by its magic bytes, not by the declared type. Truncated,
    malformed or hostile bytes give None, never an exception. A duration the header
    declares is preferred; streamed recorder output without one is measured from its
    frames (WebM block timestamps, fragmented-MP4 sample durations, Ogg granules, the
    WAV bytes present).
    """
    try:
        budget = _Budget()
        if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            seconds = _wav_duration(data, budget)
        elif data[4:8] == b"ftyp":
            seconds = _mp4_duration(data, budget)
        elif data[:4] == b"\x1a\x45\xdf\xa3":
            seconds = _webm_duration(data, budget)
        elif data[:4] == b"OggS":
            seconds = _ogg_duration(data, budget)
        else:
            return None
    except Exception:  # noqa: BLE001 - any parse problem means "unknown", never a 500
        return None
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return None
    return float(seconds)


def _wav_duration(data: bytes, budget: _Budget) -> float | None:
    """`data` chunk bytes / `fmt ` byte rate. A streamed or cut file counts the bytes present."""
    pos, byte_rate = 12, 0
    while pos + 8 <= len(data):
        budget.spend()
        chunk_id, size, body = data[pos : pos + 4], _uint(data, pos + 4, 4, "little"), pos + 8
        if chunk_id == b"fmt ":
            byte_rate = _uint(data, body + 8, 4, "little")
        elif chunk_id == b"data":
            available = len(data) - body
            if size == 0 or size > available:
                size = available
            return size / byte_rate if byte_rate else None
        pos = body + size + (size & 1)
    return None


def _mp4_boxes(
    data: bytes, start: int, end: int, budget: _Budget
) -> Iterator[tuple[bytes, int, int]]:
    """(type, body start, box end) for each ISO BMFF box in [start, end).

    A box that runs past its parent (a cut file) is clipped to the parent.
    """
    pos = start
    while pos + 8 <= end:
        budget.spend()
        size, box_type, header = _uint(data, pos, 4), data[pos + 4 : pos + 8], 8
        if size == 1:
            size, header = _uint(data, pos + 8, 8), 16
        elif size == 0:
            size = end - pos
        if size < header:
            return
        box_end = min(pos + size, end)
        yield box_type, pos + header, box_end
        pos = box_end


def _mp4_time_fields(data: bytes, body: int) -> tuple[int, int]:
    """(timescale, duration) of an `mvhd` or `mdhd` body; an all-ones duration is 0."""
    if data[body] == 1:
        timescale, duration, unknown = (
            _uint(data, body + 20, 4),
            _uint(data, body + 24, 8),
            2**64 - 1,
        )
    else:
        timescale, duration, unknown = (
            _uint(data, body + 12, 4),
            _uint(data, body + 16, 4),
            2**32 - 1,
        )
    return timescale, 0 if duration == unknown else duration


def _mp4_duration(data: bytes, budget: _Budget) -> float | None:
    """`mvhd`, else `mehd`, else the summed `trun` sample durations of fragmented output."""
    movie_timescale = movie_duration = fragment_duration = 0
    track_timescales: dict[int, int] = {}
    trex_durations: dict[int, int] = {}
    fragment_units: dict[int, int] = {}
    for box_type, body, end in _mp4_boxes(data, 0, len(data), budget):
        if box_type == b"moov":
            for child, child_body, child_end in _mp4_boxes(data, body, end, budget):
                if child == b"mvhd":
                    movie_timescale, movie_duration = _mp4_time_fields(data, child_body)
                elif child == b"trak":
                    track_id, timescale = _mp4_track(data, child_body, child_end, budget)
                    if track_id is not None and timescale:
                        track_timescales[track_id] = timescale
                elif child == b"mvex":
                    for item, item_body, _ in _mp4_boxes(data, child_body, child_end, budget):
                        if item == b"mehd":
                            width = 8 if data[item_body] == 1 else 4
                            fragment_duration = _uint(data, item_body + 4, width)
                        elif item == b"trex":
                            track_id = _uint(data, item_body + 4, 4)
                            trex_durations[track_id] = _uint(data, item_body + 12, 4)
        elif box_type == b"moof":
            for child, child_body, child_end in _mp4_boxes(data, body, end, budget):
                if child == b"traf":
                    _mp4_add_fragment(
                        data, child_body, child_end, budget, trex_durations, fragment_units
                    )
    if movie_timescale and movie_duration:
        return movie_duration / movie_timescale
    if movie_timescale and fragment_duration:
        return fragment_duration / movie_timescale
    measured = [
        units / track_timescales[track_id]
        for track_id, units in fragment_units.items()
        if track_timescales.get(track_id)
    ]
    return max(measured) if measured else None


def _mp4_track(data: bytes, start: int, end: int, budget: _Budget) -> tuple[int | None, int]:
    """(track_ID from `tkhd`, timescale from `mdia/mdhd`) of one `trak`."""
    track_id, timescale = None, 0
    for box_type, body, box_end in _mp4_boxes(data, start, end, budget):
        if box_type == b"tkhd":
            track_id = _uint(data, body + (20 if data[body] == 1 else 12), 4)
        elif box_type == b"mdia":
            for child, child_body, _ in _mp4_boxes(data, body, box_end, budget):
                if child == b"mdhd":
                    timescale = _mp4_time_fields(data, child_body)[0]
    return track_id, timescale


def _mp4_add_fragment(
    data: bytes,
    start: int,
    end: int,
    budget: _Budget,
    trex_durations: dict[int, int],
    fragment_units: dict[int, int],
) -> None:
    """Add one `traf`'s sample durations (in track timescale units) to `fragment_units`."""
    track_id: int | None = None
    default_duration: int | None = None
    for box_type, body, box_end in _mp4_boxes(data, start, end, budget):
        if box_type == b"tfhd":
            flags, track_id, pos = _uint(data, body + 1, 3), _uint(data, body + 4, 4), body + 8
            pos += 8 if flags & 0x01 else 0  # base_data_offset
            pos += 4 if flags & 0x02 else 0  # sample_description_index
            if flags & 0x08:
                default_duration = _uint(data, pos, 4)
        elif box_type == b"trun" and track_id is not None:
            flags, count, pos = _uint(data, body + 1, 3), _uint(data, body + 4, 4), body + 8
            pos += 4 if flags & 0x01 else 0  # data_offset
            pos += 4 if flags & 0x04 else 0  # first_sample_flags
            if flags & 0x100:
                # Duration is the first per-sample field; read only entries that are present.
                stride = 4 * bin(flags & 0xF00).count("1")
                present = min(count, max(box_end - pos, 0) // stride)
                budget.spend(present)
                units = sum(_uint(data, pos + i * stride, 4) for i in range(present))
            else:
                sample_duration = default_duration
                if sample_duration is None:
                    sample_duration = trex_durations.get(track_id)
                if sample_duration is None:
                    continue
                units = count * sample_duration
            fragment_units[track_id] = fragment_units.get(track_id, 0) + units


_EBML_MAGIC = 0x1A45DFA3
# Master elements walked into rather than skipped (their size may be unknown in a stream).
_EBML_SEGMENT, _EBML_INFO, _EBML_CLUSTER, _EBML_BLOCK_GROUP = (
    0x18538067,
    0x1549A966,
    0x1F43B675,
    0xA0,
)
_EBML_TIMECODE_SCALE, _EBML_DURATION, _EBML_CLUSTER_TIMECODE = 0x2AD7B1, 0x4489, 0xE7
_EBML_SIMPLE_BLOCK, _EBML_BLOCK, _EBML_BLOCK_DURATION = 0xA3, 0xA1, 0x9B


def _ebml_vint(data: bytes, pos: int, max_length: int) -> tuple[int, int, bool]:
    """(value without the length marker, length, all value bits set) of the VINT at `pos`."""
    first = _uint(data, pos, 1)
    length = 9 - first.bit_length()
    if first == 0 or length > max_length:
        raise _UnknownDuration
    raw = _uint(data, pos, length)
    mask = (1 << (7 * length)) - 1
    return raw & mask, length, raw & mask == mask


def _webm_duration(data: bytes, budget: _Budget) -> float | None:
    """`Info/Duration` × TimecodeScale, else the span of the block timestamps.

    The walk is flat: Segment, Info, Cluster and BlockGroup are entered, every other
    element is skipped by its size, so unknown-size Segments and Clusters (a recorder
    writing a stream) need no end position.
    """
    end, pos = len(data), 0
    scale, declared = 1_000_000, None
    cluster_timecode: int | None = None
    first_start: int | None = None
    last_end: int | None = None
    group_start: int | None = None
    group_duration: int | None = None

    def saw(start: int, stop: int) -> None:
        nonlocal first_start, last_end
        first_start = start if first_start is None else min(first_start, start)
        last_end = stop if last_end is None else max(last_end, stop)

    while pos < end and budget.take():
        _, id_length, _ = _ebml_vint(data, pos, 4)
        element_id = _uint(data, pos, id_length)
        size, size_length, unknown_size = _ebml_vint(data, pos + id_length, 8)
        body = pos + id_length + size_length
        if element_id in (_EBML_SEGMENT, _EBML_INFO, _EBML_CLUSTER, _EBML_BLOCK_GROUP):
            if element_id == _EBML_CLUSTER:
                cluster_timecode = None
            elif element_id == _EBML_BLOCK_GROUP:
                group_start = group_duration = None
            pos = body
            continue
        if unknown_size or body + size > end:
            break  # cannot skip it, or the clip is cut here: use what was read
        if element_id == _EBML_TIMECODE_SCALE and 0 < size <= 8:
            scale = _uint(data, body, size)
        elif element_id == _EBML_DURATION and size in (4, 8):
            declared = struct.unpack(">f" if size == 4 else ">d", data[body : body + size])[0]
        elif element_id == _EBML_CLUSTER_TIMECODE and 0 < size <= 8:
            cluster_timecode = _uint(data, body, size)
        elif element_id in (_EBML_SIMPLE_BLOCK, _EBML_BLOCK) and cluster_timecode is not None:
            _, track_length, _ = _ebml_vint(data, body, 8)
            relative = int.from_bytes(
                data[body + track_length : body + track_length + 2], "big", signed=True
            )
            start = cluster_timecode + relative
            saw(start, start)
            if element_id == _EBML_BLOCK:
                group_start = start
                if group_duration is not None:
                    saw(start, start + group_duration)
        elif element_id == _EBML_BLOCK_DURATION and 0 < size <= 8:
            group_duration = _uint(data, body, size)
            if group_start is not None:
                saw(group_start, group_start + group_duration)
        pos = body + size
    if scale <= 0:
        return None
    if declared is not None and math.isfinite(declared) and declared > 0:
        return declared * scale / 1e9
    if first_start is None or last_end is None:
        return None
    return (last_end - first_start) * scale / 1e9


def _ogg_duration(data: bytes, budget: _Budget) -> float | None:
    """Last granule position of the first stream: Opus at 48 kHz less pre-skip, or Vorbis."""
    pos, end = 0, len(data)
    serial: int | None = None
    rate = pre_skip = 0
    granule: int | None = None
    while budget.take():
        pos = data.find(b"OggS", pos)
        if pos < 0 or pos + 27 > end:
            break
        segments = data[pos + 26]
        body = pos + 27 + segments
        if body > end:
            break
        page_end = body + sum(data[pos + 27 : body])
        if page_end > end:
            break  # a cut final page
        page_serial = _uint(data, pos + 14, 4, "little")
        if serial is None:
            serial = page_serial
            if data.startswith(b"OpusHead", body):
                rate, pre_skip = 48_000, _uint(data, body + 10, 2, "little")
            elif data.startswith(b"\x01vorbis", body):
                rate = _uint(data, body + 12, 4, "little")
            else:
                return None
        if page_serial == serial:
            position = _uint(data, pos + 6, 8, "little")
            if position != 2**64 - 1:  # -1: no packet ends on this page
                granule = position
        pos = page_end
    if not rate or granule is None:
        return None
    return max(granule - pre_skip, 0) / rate


def audio_too_large() -> AppError:
    return AppError(413, "AUDIO_TOO_LARGE", "Audio exceeds the 1 MB limit")


def audio_too_long() -> AppError:
    return AppError(400, "AUDIO_TOO_LONG", "Audio exceeds the 15 second limit", field="audio")


def audio_invalid(message: str) -> AppError:
    return AppError(400, "VALIDATION_ERROR", f"audio: {message}", field="audio")


def _audio_extension(filename: str | None, content_type: str | None) -> str | None:
    """Extension from the declared type; the filename counts only for an untyped part."""
    media_type = (content_type or "").split(";")[0].strip().lower()
    if media_type and media_type != "application/octet-stream":
        return _AUDIO_TYPES.get(media_type)
    suffix = (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""
    return suffix if suffix in _CANONICAL_AUDIO_TYPES else None


# --------------------------------------------------------------------------
# D12 speech: text to mp3, with a small in-memory cache for the replay button
# --------------------------------------------------------------------------

SPEECH_CACHE_MAX_CLIPS = 64

_speech_lock = threading.Lock()
# (provider, model, voice, text) -> mp3; insertion order, so the first key is the oldest clip.
SpeechKey = tuple[str, ...]
_speech_cache: OrderedDict[SpeechKey, bytes] = OrderedDict()


def _speech_cache_get(key: SpeechKey) -> bytes | None:
    with _speech_lock:
        return _speech_cache.get(key)


def _speech_cache_put(key: SpeechKey, audio: bytes) -> None:
    with _speech_lock:
        _speech_cache[key] = audio
        while len(_speech_cache) > SPEECH_CACHE_MAX_CLIPS:
            _speech_cache.popitem(last=False)


def reset_speech_cache() -> None:
    with _speech_lock:
        _speech_cache.clear()


class _EmptyAudio(Exception):
    """The provider answered, but not with mp3 bytes."""


def _audio_or_raise(audio: Any) -> bytes:
    if not isinstance(audio, bytes) or not audio:
        raise _EmptyAudio
    return audio


def _speech_failure(exc: BaseException) -> str:
    """The class name, plus status and code for a provider answer: never text or audio."""
    name = type(exc).__name__
    return f"{name} {exc}" if isinstance(exc, SpeechProviderError) else name


def _elevenlabs_models(settings: Any) -> list[str]:
    """The first model, then the fallback when one is set and differs from the first."""
    primary = settings.elevenlabs_tts_model
    fallback = settings.elevenlabs_tts_fallback_model.strip()
    return [primary, fallback] if fallback and fallback != primary else [primary]


async def _elevenlabs_speech(
    text: str, models: list[str], primary_timeout: float
) -> tuple[str, bytes]:
    """Up to two tries; returns (model, audio). The caller's limit covers both tries.

    With a second model, the first gets `primary_timeout`; any failure of the first (slow,
    a non-200 answer, a network error, an empty body) asks the second once. Without one,
    the first try may use the whole limit.
    """
    first = models[0]
    if len(models) == 1:
        return first, _audio_or_raise(await request_elevenlabs_speech(text, first))
    try:
        audio = await asyncio.wait_for(request_elevenlabs_speech(text, first), primary_timeout)
        return first, _audio_or_raise(audio)
    except Exception as exc:
        logger.warning("Speech fallback to %s: %s", models[1], _speech_failure(exc))
    return models[1], _audio_or_raise(await request_elevenlabs_speech(text, models[1]))


async def speak(text: str) -> bytes:
    """mp3 for `text` (already validated). Errors as `/concierge/transcribe` gives them.

    `SPEECH_PROVIDER` chooses OpenAI (the default) or ElevenLabs. Neither the text, the
    audio nor a key is logged, written to disk or stored in the database.
    """
    settings = get_settings()
    if settings.speech_provider == "elevenlabs":
        key_present = bool(settings.elevenlabs_api_key)
        models = _elevenlabs_models(settings)
        voice = settings.elevenlabs_voice_id
    else:
        key_present = bool(settings.openai_api_key)
        models = [settings.openai_tts_model]
        voice = settings.openai_tts_voice
    if not key_present:
        raise AppError(503, "OPENAI_NOT_CONFIGURED", "Speech is not configured")
    provider = settings.speech_provider
    for model in models:
        cached = _speech_cache_get((provider, model, voice, text))
        if cached is not None:
            return cached
    try:
        if provider == "elevenlabs":
            work = _elevenlabs_speech(text, models, settings.elevenlabs_primary_timeout_seconds)
            model, audio = await asyncio.wait_for(work, OPENAI_TIMEOUT_SECONDS)
        else:
            model = models[0]
            audio = _audio_or_raise(
                await asyncio.wait_for(request_speech(text), OPENAI_TIMEOUT_SECONDS)
            )
    except TimeoutError:
        raise AppError(504, "TRANSCRIBE_TIMEOUT", "Speech timed out") from None
    except _EmptyAudio:
        raise AppError(502, "TRANSCRIBE_FAILED", "Speech failed") from None
    except Exception as exc:
        logger.warning("Speech failed: %s", _speech_failure(exc))
        raise AppError(502, "TRANSCRIBE_FAILED", "Speech failed") from None
    _speech_cache_put((provider, model, voice, text), audio)
    return audio


async def transcribe(
    data: bytes, filename: str | None, content_type: str | None
) -> TranscribeResponse:
    """Validate one audio clip and transcribe it; `data` is dropped when this returns."""
    try:
        if len(data) > MAX_AUDIO_BYTES:
            raise audio_too_large()
        if not data:
            raise audio_invalid("the audio file is empty")
        ext = _audio_extension(filename, content_type)
        if ext is None:
            raise AppError(
                400,
                "UNSUPPORTED_AUDIO_TYPE",
                "audio must be webm, mp4, m4a, wav or ogg",
                field="audio",
            )
        # Unknown duration is accepted: such a clip is bounded by the 1 MB cap alone.
        # Off the event loop: a hostile clip can cost a fraction of a second of parsing.
        seconds = await asyncio.to_thread(audio_duration_seconds, data)
        if seconds is not None and seconds > MAX_AUDIO_SECONDS + AUDIO_DURATION_TOLERANCE_SECONDS:
            raise audio_too_long()
        if not get_settings().openai_api_key:
            raise AppError(503, "OPENAI_NOT_CONFIGURED", "Transcription is not configured")
        try:
            text = await asyncio.wait_for(
                request_transcription(data, f"audio.{ext}", _CANONICAL_AUDIO_TYPES[ext]),
                OPENAI_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            raise AppError(504, "TRANSCRIBE_TIMEOUT", "Transcription timed out") from None
        except Exception as exc:
            logger.warning("Transcription failed: %s", type(exc).__name__)
            raise AppError(502, "TRANSCRIBE_FAILED", "Transcription failed") from None
    finally:
        del data
    if not isinstance(text, str):
        raise AppError(502, "TRANSCRIBE_FAILED", "Transcription failed")
    return TranscribeResponse(text=text.strip())


# --------------------------------------------------------------------------
# S16 messages: normalising untrusted LLM output
# --------------------------------------------------------------------------


def _valid_date(value: Any) -> date | None:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if MIN_DATE_YEAR <= parsed.year <= MAX_DATE_YEAR else None


def _choice(value: Any, allowed: tuple[str, ...]) -> Any:
    return value if isinstance(value, str) and value in allowed else None


def _clean_keywords(values: Any) -> list[str]:
    """Strings only, sanitised for PostgREST, non-empty, unique, <= 50 chars, at most 5."""
    keywords: list[str] = []
    for value in values if isinstance(values, list) else []:
        if not isinstance(value, str):
            continue
        keyword = sanitize_keyword(value)[:MAX_KEYWORD_LENGTH].strip()
        if keyword and keyword not in keywords:
            keywords.append(keyword)
        if len(keywords) == MAX_KEYWORDS:
            break
    return keywords


def _make_filters(
    date_from: date | None,
    date_to: date | None,
    area: Any,
    category: Any,
    companion: Any,
    keywords: Any,
) -> ConciergeFilters:
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from
    return ConciergeFilters(
        date_from=date_from.isoformat() if date_from else None,
        date_to=date_to.isoformat() if date_to else None,
        area=_choice(area, VALID_AREAS),
        category=_choice(category, VALID_CATEGORIES),
        companion=_choice(companion, ALLOWED_COMPANIONS),
        keywords=_clean_keywords(keywords),
    )


def normalize_extraction(extracted: ExtractedConditions) -> ConciergeFilters:
    return _make_filters(
        _valid_date(extracted.date_from),
        _valid_date(extracted.date_to),
        extracted.area,
        extracted.category,
        extracted.companion,
        extracted.keywords,
    )


# --------------------------------------------------------------------------
# S16 messages: deterministic fallback when the LLM is unavailable
# --------------------------------------------------------------------------


def _words(*lines: str) -> tuple[str, ...]:
    """Space-separated alias lists, kept short per line (CJK characters are double width)."""
    return tuple(word for line in lines for word in line.split())


# District and neighbourhood names only. Landmarks and venues (清渓川, 景福宮, COEX) are left
# in the text on purpose, so they are searched as keywords against titles and venue names.
_AREA_ALIASES: dict[str, tuple[str, ...]] = {
    "jongno-jung": _words(
        "鍾路 鐘路 チョンノ 明洞 ミョンドン 中区 東大門 トンデムン 仁寺洞 インサドン",
        "종로 명동 중구 동대문 인사동",
    ),
    "mapo-seodaemun": _words(
        "麻浦 マポ 弘大 ホンデ 新村 シンチョン 西大門 延南洞 合井",
        "마포 홍대 신촌 서대문 연남 합정",
    ),
    "yongsan-yeouido": _words(
        "龍山 ヨンサン 梨泰院 イテウォン 汝矣島 ヨイド 漢南",
        "용산 이태원 여의도 한남",
    ),
    "gangnam-songpa": _words(
        "江南 カンナム 蚕室 チャムシル 松坡 ソンパ 狎鴎亭",
        "강남 잠실 송파 압구정",
    ),
}
_CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    "festival": _words("フェスティバル フェス お祭り 祭り まつり 祭", "축제 페스티벌"),
    "exhibition": _words(
        "展示会 展覧会 展示 美術館 博物館 ギャラリー アート",
        "전시회 전시 미술관 박물관 갤러리",
    ),
    "performance": _words(
        "コンサート ミュージカル ライブ 公演 演劇 舞台",
        "공연 콘서트 뮤지컬 연극 라이브",
    ),
}
_COMPANION_ALIASES: dict[str, tuple[str, ...]] = {
    "alone": _words("一人 ひとり 1人 １人 ソロ", "혼자 1인"),
    "together": _words(
        "友達 友人 二人 ふたり 2人 ２人 家族 恋人 カップル 一緒",
        "친구 가족 연인 커플 함께 같이 둘이",
    ),
}
# Checked in this order, so 今週末 wins over 今週 and 週末.
_DATE_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("today", ("今日", "きょう", "오늘")),
    ("tomorrow", ("明日", "あした", "내일")),
    ("weekend", ("今週末", "週末", "이번 주말", "이번주말", "주말")),
    ("this_week", ("今週", "이번 주", "이번주")),
    ("next_week", ("来週", "다음 주", "다음주")),
)
_STOPWORDS = frozenset(
    _words(
        "イベント オススメ 情報 場所 予定 開催 行事",
        "이벤트 행사 추천 추천해 추천해줘 추천해주세요 알려줘 알려주세요",
        "에서 에는 있는 있어 있어요 있나요 있을까요 어디 뭐가 좋은",
        "가고 싶어 싶어요 보고 같은",
    )
)
# Runs of katakana, kanji, hangul or latin/digits; hiragana and punctuation separate them.
_KEYWORD_RUN_RE = re.compile(r"[ァ-ヺー]{2,}|[一-鿿々]{2,}|[가-힣]{2,}|[A-Za-z0-9]{2,}")


# Words for "free of charge". They set the free filter and are never searched as keywords.
# フリー and ただ are left out: フリーマーケット and ただいま are not about price.
_FREE_WORDS: tuple[str, ...] = ("入場無料", "無料", "無償", "タダ", "공짜")
_FREE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![0-9０-９,，.．])[0０]円"),  # 0円, never the end of 100円 or 1,000円
    re.compile(r"무료(?![하한해했함])"),  # 무료하다 / 무료한 means "bored"
    re.compile(r"(?<![A-Za-z-])free(?![A-Za-z])", re.IGNORECASE),  # not barrier-free
)
_KO_BORED_RE = re.compile(r"무료[하한해했함][가-힣]*")
# "Price does not matter" or a negated free word: the free word is removed from the
# keywords and no filter is set. The indifference or negation word must follow the price
# word with at most a few particles between them, so that it is about the price:
# 有料・無料問わず, 無料じゃなくても, 무료가 아니어도, 무료든 유료든 상관없어요 match, while
# ジャンル問わず無料, 週末じゃなくてもいいので無料, 장소 상관없이 무료 and 有料のは要りません
# do not (there the word is about something else).
_PRICE_WORD = "(?:無料|有料|料金|値段|무료|유료|가격)"
_PRICE_GAP = r"[・、,，/／\sはをもでとが든이도는은가]{0,3}"
_PRICE_RELEASE_RE = re.compile(
    _PRICE_WORD
    + _PRICE_GAP
    + "(?:問わず|不問|じゃなくても|でなくても|ではなくても|じゃなくていい|でなくていい"
    + "|ではなくていい|아니어도|아니라도|아니여도|상관없|상관 없|관계없)"
    + "|(?:無料|有料)でも(?:無料|有料)"
    + "|有料でも(?:いい|大丈夫|構わ|OK)"
    + r"|(?:무료|유료)(?:든|이든|도)\s*(?:무료|유료)"
    + r"|유료(?:도|여도|라도)\s*(?:괜찮|돼|상관)"
)


def _strip_free(text: str) -> tuple[bool, str]:
    """Whether `text` holds a word for "free of charge", and `text` with it blanked.

    무료하다 forms ("bored") are blanked too, but do not count as a free word.
    """
    text = _KO_BORED_RE.sub(" ", text)
    found = False
    for word in _FREE_WORDS:
        if word in text:
            found = True
            text = text.replace(word, " ")
    for pattern in _FREE_PATTERNS:
        text, count = pattern.subn(" ", text)
        found = found or count > 0
    return found, text


def free_requested(text: str) -> bool:
    """True when `text` asks for free events only (not "free or paid", not negated)."""
    return _strip_free(text)[0] and not _price_released(text)


def _price_released(text: str) -> bool:
    """True when `text` says price does not matter, lifting a free request made earlier."""
    return _PRICE_RELEASE_RE.search(text) is not None


def _wants_free(text: str, history: list[ChatTurn]) -> bool:
    """Free filter for this turn: asked now, or asked in an earlier user turn and not
    lifted now (so it survives a clarifying question)."""
    if free_requested(text):
        return True
    earlier = any(free_requested(turn.content) for turn in history if turn.role == "user")
    return earlier and not _price_released(text)


def split_free_keywords(keywords: list[str]) -> tuple[bool, list[str]]:
    """Free words removed from `keywords`; a keyword left with no searchable run is dropped."""
    found = False
    rest: list[str] = []
    for keyword in keywords:
        hit, remainder = _strip_free(keyword)
        if not hit:
            rest.append(keyword)
            continue
        found = True
        remainder = " ".join(remainder.split())
        if _KEYWORD_RUN_RE.search(remainder) and remainder not in rest:
            rest.append(remainder)
    return found, rest


# Keywords that only restate the chosen category, and generic words for "an event". They
# add nothing to the category filter but would make the search miss (no title holds them),
# so they are dropped before searching. Compared after casefold, whole keyword only.
_CATEGORY_RESTATEMENTS: dict[str, frozenset[str]] = {
    "festival": frozenset(
        _words("祭り お祭り まつり 祭 フェスティバル フェス 축제 페스티벌 festival fest")
    ),
    "exhibition": frozenset(
        _words("展示 展示会 展覧会 전시 전시회 exhibition exhibitions exhibit")
    ),
    "performance": frozenset(_words("公演 パフォーマンス 공연 퍼포먼스 performance performances")),
}
_GENERIC_EVENT_WORDS = frozenset(_words("イベント 行事 催し 催し物 이벤트 행사 event events"))


def drop_redundant_keywords(keywords: list[str], category: str | None) -> list[str]:
    """`keywords` without generic event words and, when a category is chosen, without the
    words that only name that category. A keyword that adds something is kept."""
    redundant = _GENERIC_EVENT_WORDS | _CATEGORY_RESTATEMENTS.get(category or "", frozenset())
    return [keyword for keyword in keywords if keyword.casefold() not in redundant]


_HANGUL_RE = re.compile(r"[가-힣ᄀ-ᇿ㄰-㆏]")
_KANA_RE = re.compile(r"[ぁ-ゖァ-ヺー]")


def words_in_user_language(words: list[str], text: str) -> list[str]:
    """`words` written in the script of `text`: no hangul for a Japanese question, no kana
    for a Korean one. A question with hangul and no kana counts as Korean."""
    korean = bool(_HANGUL_RE.search(text)) and not _KANA_RE.search(text)
    other = _KANA_RE if korean else _HANGUL_RE
    return [word for word in words if not other.search(word)]


def _match_alias(text: str, table: dict[str, tuple[str, ...]]) -> tuple[str | None, str]:
    """The value of the longest alias found in `text`, and `text` with every alias blanked.

    All aliases of the table are removed, so a second area or genre word never ends up
    as a free-text keyword.
    """
    pairs = sorted(
        ((alias, value) for value, aliases in table.items() for alias in aliases),
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
    match = next((value for alias, value in pairs if alias in text), None)
    for alias, _ in pairs:
        text = text.replace(alias, " ")
    return match, text


def _date_range(word: str, today: date) -> tuple[date, date]:
    weekday = today.weekday()  # Monday = 0
    if word == "today":
        return today, today
    if word == "tomorrow":
        tomorrow = today + timedelta(days=1)
        return tomorrow, tomorrow
    sunday = today + timedelta(days=6 - weekday)
    if word == "weekend":
        return max(today, sunday - timedelta(days=1)), sunday
    if word == "this_week":
        return today, sunday
    return sunday + timedelta(days=1), sunday + timedelta(days=7)  # next_week


def relative_date_range(text: str, today: date) -> tuple[date, date] | None:
    """The dates of the first relative date word in `text` (`_DATE_ALIASES` order), or None.

    Both paths use it: the model is not trusted with date arithmetic. Free words are
    blanked first, so 무료한 주말 ("a boring weekend") reads as 주말 on both paths.
    """
    _, rest = _strip_free(text)
    for word, aliases in _DATE_ALIASES:
        if any(alias in rest for alias in aliases):
            return _date_range(word, today)
    return None


# An explicit date: 12月5日, 5日, 12월 5일, 12/5, 12-05 (also inside 2026-12-05), in
# half- or full-width digits.
_EXPLICIT_DATE_RE = re.compile(
    r"[0-9０-９]{1,4}\s*(?:月|日|월|일)|[0-9０-９]{1,2}\s*[/／\-－]\s*[0-9０-９]{1,2}"
)


def with_relative_dates(
    filters: ConciergeFilters, text: str, history: list[ChatTurn], today: date
) -> ConciergeFilters:
    """Model path: a relative date word in the user's words replaces the model's dates.

    User messages are read from the newest (the current text) back. The first with a
    relative date word gives the dates; a newer one with an explicit date stops the walk
    and keeps the model's dates (やっぱり12月5日 after 今週末). Assistant turns are ignored,
    so the dates survive a clarifying question.
    """
    users = [turn.content for turn in history if turn.role == "user"]
    for message in [text, *reversed(users)]:
        found = relative_date_range(message, today)
        if found is not None:
            return filters.model_copy(
                update={"date_from": found[0].isoformat(), "date_to": found[1].isoformat()}
            )
        if _EXPLICIT_DATE_RE.search(message):
            return filters
    return filters


def fallback_filters(text: str, today: date) -> ConciergeFilters:
    """Filters built from `text` alone with alias tables; never asks a question.

    Free words are blanked first, so they never become keywords (see `free_requested`).
    """
    _, rest = _strip_free(text)
    date_from, date_to = relative_date_range(text, today) or (None, None)
    for _, aliases in _DATE_ALIASES:
        for alias in sorted(aliases, key=len, reverse=True):
            rest = rest.replace(alias, " ")
    area, rest = _match_alias(rest, _AREA_ALIASES)
    category, rest = _match_alias(rest, _CATEGORY_ALIASES)
    companion, rest = _match_alias(rest, _COMPANION_ALIASES)
    words = [word for word in _KEYWORD_RUN_RE.findall(rest) if word not in _STOPWORDS]
    return _make_filters(date_from, date_to, area, category, companion, words)


# --------------------------------------------------------------------------
# S16 messages: grounded search and reply
# --------------------------------------------------------------------------


def _to_summary(item: EventSummary) -> EventSummary:
    return EventSummary.model_validate(item.model_dump(include=set(EventSummary.model_fields)))


def find_events(
    db: Client,
    filters: ConciergeFilters,
    today: date,
    *,
    relax_keywords: bool,
    free_only: bool = False,
) -> list[EventSummary]:
    """Real `events` rows for `filters`, at most `MAX_RECOMMENDED_EVENTS`, in DB order.

    One query per keyword, merged by id. `relax_keywords` (fallback path only) retries
    with the structured filters alone when no keyword matched anything.
    """
    limit = MAX_RECOMMENDED_EVENTS
    date_from = _valid_date(filters.date_from)
    date_to = _valid_date(filters.date_to)
    if date_from is not None and date_from < today:
        date_from = today
    if date_to is not None and (date_to < today or (date_from and date_from > date_to)):
        return []

    def query(keyword: str | None) -> list[EventSummary]:
        params = EventListQuery(
            keyword=keyword,
            category=filters.category,
            area=filters.area,
            date_from=date_from,
            date_to=date_to,
            sort="date",
            size=limit,
            free_only=free_only,
        )
        return [_to_summary(item) for item in list_events(db, params).items]

    if not filters.keywords:
        return query(None)[:limit]
    found: dict[int, EventSummary] = {}
    for keyword in filters.keywords:
        for event in query(keyword):
            found.setdefault(event.id, event)
        if len(found) >= limit:
            break
    if not found and relax_keywords:
        return query(None)[:limit]
    return list(found.values())[:limit]


def _remaining_conditions(
    filters: ConciergeFilters, today: date, *, free_only: bool = False
) -> list[str]:
    """Japanese labels of the conditions `find_events` applies besides keywords."""
    labels: list[str] = []
    date_from, date_to = _valid_date(filters.date_from), _valid_date(filters.date_to)
    if date_from is not None and date_from < today:
        date_from = today  # find_events searches from today at the earliest
    if date_from and date_to:
        labels.append(
            _month_day(date_from)
            if date_from == date_to
            else f"{_month_day(date_from)}〜{_month_day(date_to)}"
        )
    elif date_from:
        labels.append(f"{_month_day(date_from)}以降")
    elif date_to:
        labels.append(f"{_month_day(date_to)}まで")
    if filters.area in AREA_LABELS_JA:
        labels.append(AREA_LABELS_JA[filters.area])
    if filters.category in CATEGORY_LABELS_JA:
        labels.append(CATEGORY_LABELS_JA[filters.category])
    if free_only:
        labels.append(FREE_LABEL_JA)
    return labels


def relaxed_reply(
    dropped: list[str], applied: ConciergeFilters, today: date, *, free_only: bool = False
) -> str:
    """The reply for events found without `dropped`: names the conditions they do meet."""
    conditions = _remaining_conditions(applied, today, free_only=free_only)
    tail = (
        REPLY_RELAXED_CONDITIONS_JA.format(conditions="・".join(conditions))
        if conditions
        else REPLY_RELAXED_ANY_JA
    )
    head = REPLY_RELAXED_KEYWORDS_JA.format(words="".join(f"「{word}」" for word in dropped))
    if not dropped or len(head) + len(tail) > MAX_REPLY_LENGTH:
        head = REPLY_RELAXED_KEYWORDS_SHORT_JA
    return head + tail


def _date_label(value: str) -> str:
    day = to_kst(parse_datetime(value))
    return f"{day.month}月{day.day}日"


def deterministic_reason(event: EventSummary) -> str:
    """A reason made only of this row's own fields."""
    venue = event.venue_name_ja or event.venue_name
    start, end = _date_label(event.start_date), _date_label(event.end_date)
    period = start if start == end else f"{start}〜{end}"
    reason = f"{venue}で{period}に開催されます。"
    return reason + ("入場無料です。" if event.is_free else "")


def _bounded_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if text and len(text) <= limit else None


def _grounded_events(
    events: list[EventSummary], draft: RecommendationDraft | None
) -> tuple[list[ConciergeEvent], str]:
    """Response events from the DB rows only; the draft may supply wording, never events."""
    ids = {event.id for event in events}
    reasons: dict[int, str] = {}
    unknown_id = False
    if draft is not None:
        for item in draft.items:
            if item.event_id not in ids:
                unknown_id = True
                continue
            reason = _bounded_text(item.reason_ja, MAX_REASON_LENGTH)
            if reason is not None:
                reasons.setdefault(item.event_id, reason)
    reply = None
    if draft is not None and not unknown_id:
        reply = _bounded_text(draft.reply, MAX_REPLY_LENGTH)
    items = [
        ConciergeEvent(event=event, reason_ja=reasons.get(event.id) or deterministic_reason(event))
        for event in events
    ]
    return items, reply or REPLY_FALLBACK_SPEAKING_JA


async def _within_budget[T](call: Callable[[], Awaitable[T]], deadline: float) -> T:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("concierge LLM budget exhausted")
    return await asyncio.wait_for(call(), remaining)


def _assistant_turns(history: list[ChatTurn]) -> int:
    return sum(1 for turn in history if turn.role == "assistant")


async def answer_message(db: Client, payload: ConciergeMessageRequest) -> ConciergeMessageResponse:
    """Extract conditions, query real rows, then word a reply grounded in those rows."""
    deadline = time.monotonic() + OPENAI_TIMEOUT_SECONDS
    today = now_kst().date()
    text, history = payload.text, payload.history

    filters: ConciergeFilters | None = None
    free_only = _wants_free(text, history)
    try:
        extracted = await _within_budget(lambda: request_extraction(text, history, today), deadline)
        extracted = ExtractedConditions.model_validate(extracted, from_attributes=True)
        filters = with_relative_dates(normalize_extraction(extracted), text, history, today)
        # A free word is never a keyword (the model may add it, or its Korean translation).
        # Whether the filter applies is decided from the user's own words (`_wants_free`).
        _, keywords = split_free_keywords(filters.keywords)
        keywords = drop_redundant_keywords(keywords, filters.category)
        if keywords != filters.keywords:
            filters = filters.model_copy(update={"keywords": keywords})
        missing = [item for item in extracted.missing if isinstance(item, str) and item.strip()]
        if missing and _assistant_turns(history) < MAX_CLARIFYING_TURNS:
            question = _bounded_text(extracted.clarifying_question_ja, MAX_REPLY_LENGTH)
            return ConciergeMessageResponse(
                state="clarifying",
                reply=question or REPLY_CLARIFY_DEFAULT_JA,
                filters=filters,
                events=[],
                suggest_ticket=False,
            )
    except Exception as exc:
        logger.warning("Concierge extraction fell back: %s", type(exc).__name__)
        filters = None

    used_llm = filters is not None
    if filters is None:
        filters = fallback_filters(text, today)
        keywords = drop_redundant_keywords(filters.keywords, filters.category)
        if keywords != filters.keywords:
            filters = filters.model_copy(update={"keywords": keywords})

    events = await run_in_threadpool(
        find_events, db, filters, today, relax_keywords=not used_llm, free_only=free_only
    )
    # Model path: keywords the model chose must not turn a searchable request into
    # "not found". Retry once with the same date, area and category, and report the
    # filters that produced the answer. (The fallback path relaxes inside find_events.)
    dropped: list[str] = []
    relaxed = False
    if not events and used_llm and filters.keywords:
        without_keywords = filters.model_copy(update={"keywords": []})
        events = await run_in_threadpool(
            find_events, db, without_keywords, today, relax_keywords=False, free_only=free_only
        )
        if events:
            # Only the words in the user's own language are named (the model also adds
            # Korean translations to search Korean titles).
            dropped = words_in_user_language(list(filters.keywords), text)
            filters = without_keywords
            relaxed = True
    if not events:
        return ConciergeMessageResponse(
            state="not_found",
            reply=REPLY_NOT_FOUND_JA,
            filters=filters,
            events=[],
            suggest_ticket=True,
        )

    draft: RecommendationDraft | None = None
    # A relaxed answer gets fixed wording and row-only reasons: the model's text could
    # still present the events as matching the dropped words.
    if used_llm and not relaxed:
        try:
            raw = await _within_budget(
                lambda: request_recommendation(text, filters, events), deadline
            )
            draft = RecommendationDraft.model_validate(raw, from_attributes=True)
        except Exception as exc:
            logger.warning("Concierge recommendation fell back: %s", type(exc).__name__)
            draft = None

    items, reply = _grounded_events(events, draft)
    if relaxed:
        reply = relaxed_reply(dropped, filters, today, free_only=free_only)
    return ConciergeMessageResponse(
        state="speaking", reply=reply, filters=filters, events=items, suggest_ticket=False
    )


# --------------------------------------------------------------------------
# S17 saved conditions, S18 notifications
# --------------------------------------------------------------------------

SAVED_CONDITION_COLUMNS = (
    "id,user_id,label_ja,date_from,date_to,area,category,companion,keywords,notify_line,created_at"
)
NOTIFICATION_COLUMNS = "id,user_id,event_id,condition_id,channel,message_ja,sent_at"

# Ticket chip labels, the frontend's own Japanese wording (S03 `ja.areas`, S16
# `ja.concierge.conditions`). A stored value outside a table gets no chip.
AREA_LABELS_JA = {
    "jongno-jung": "鍾路・中区",
    "mapo-seodaemun": "麻浦・西大門",
    "yongsan-yeouido": "龍山・汝矣島",
    "gangnam-songpa": "江南・松坡",
}
CATEGORY_LABELS_JA = {"festival": "祭り", "exhibition": "展示", "performance": "公演"}
COMPANION_LABELS_JA = {"alone": "一人で", "together": "誰かと"}
_OPTIONAL_DATE: TypeAdapter[date | None] = TypeAdapter(date | None)


def _condition_not_found() -> AppError:
    return AppError(404, "CONDITION_NOT_FOUND", "Saved condition not found")


def _notification_not_found() -> AppError:
    return AppError(404, "NOTIFICATION_NOT_FOUND", "Notification not found")


def _forbidden() -> AppError:
    return AppError(403, "FORBIDDEN", "This resource belongs to another user")


def _parse_id(value: str, not_found: Callable[[], AppError]) -> int:
    """1..19 ASCII digits giving 1..2**63-1, else the resource's 404."""
    if len(value) <= MAX_EVENT_ID_DIGITS and _ID_RE.fullmatch(value):
        parsed = int(value)
        if 1 <= parsed <= MAX_BIGINT:
            return parsed
    raise not_found()


def _month_day(value: date) -> str:
    return f"{value.month}/{value.day}"


def condition_labels(
    date_from: date | None,
    date_to: date | None,
    area: str | None,
    category: str | None,
    companion: str | None,
    keywords: list[str],
) -> list[str]:
    """Ticket chips from the stored condition only: dates, area, category, companion, keywords."""
    labels: list[str] = []
    # One stored date, or the same day twice, is a single day.
    first, last = date_from or date_to, date_to or date_from
    if first is not None and last is not None:
        same_day = first == last
        labels.append(_month_day(first) if same_day else f"{_month_day(first)}〜{_month_day(last)}")
    for value, table in (
        (area, AREA_LABELS_JA),
        (category, CATEGORY_LABELS_JA),
        (companion, COMPANION_LABELS_JA),
    ):
        if value is not None and value in table:
            labels.append(table[value])
    labels += [keyword for keyword in keywords if keyword]
    return labels


def _saved_condition(row: dict[str, Any], matched_ids: set[int]) -> SavedCondition:
    raw_keywords = row.get("keywords")
    keywords = (
        [k for k in raw_keywords if isinstance(k, str)] if isinstance(raw_keywords, list) else []
    )
    label_ja = row.get("label_ja") or ""
    # Parsed with the model's own date rule, so the chips match the dates the response carries.
    date_from = _OPTIONAL_DATE.validate_python(row.get("date_from"))
    date_to = _OPTIONAL_DATE.validate_python(row.get("date_to"))
    area, category, companion = row.get("area"), row.get("category"), row.get("companion")
    condition_id = int(row["id"])
    return SavedCondition(
        id=condition_id,
        label_ja=label_ja,
        date_from=date_from,
        date_to=date_to,
        area=area,
        category=category,
        companion=companion,
        keywords=keywords,
        notify_line=bool(row.get("notify_line", True)),
        created_at=to_kst_iso(row.get("created_at") or now_kst()) or "",
        condition=label_ja,
        labels=condition_labels(date_from, date_to, area, category, companion, keywords),
        matched=condition_id in matched_ids,
    )


def _matched_condition_ids(db: Client, user_id: int, condition_ids: list[int]) -> set[int]:
    """Ids among `condition_ids` with at least one notification of this user; one query."""
    if not condition_ids:
        return set()
    rows = (
        db.table("notifications")
        .select("condition_id")
        .eq("user_id", user_id)
        .in_("condition_id", condition_ids)
        .execute()
        .data
        or []
    )
    return {int(row["condition_id"]) for row in rows if row.get("condition_id") is not None}


def _condition_labels_by_id(db: Client, user_id: int, condition_ids: list[int]) -> dict[int, str]:
    """`label_ja` of each of this user's saved conditions among `condition_ids`; one query.

    Scoped to the owner, so a label is never read from another user's condition.
    """
    if not condition_ids:
        return {}
    rows = (
        db.table("saved_conditions")
        .select("id,label_ja")
        .eq("user_id", user_id)
        .in_("id", condition_ids)
        .execute()
        .data
        or []
    )
    return {int(row["id"]): row.get("label_ja") or "" for row in rows}


def _event_briefs_by_id(db: Client, event_ids: list[int]) -> dict[int, EventBrief]:
    """One `events` query; an id whose row is gone (concurrent delete) is absent."""
    if not event_ids:
        return {}
    rows = db.table("events").select("*").in_("id", event_ids).execute().data or []
    return {int(row["id"]): EventBrief.from_row(row) for row in rows}


def _notifications(db: Client, user_id: int, rows: list[dict[str, Any]]) -> list[Notification]:
    """Build one user's notifications with their event brief and condition label, batched."""
    event_ids = list(dict.fromkeys(int(row["event_id"]) for row in rows))
    condition_ids = list(
        dict.fromkeys(
            int(row["condition_id"]) for row in rows if row.get("condition_id") is not None
        )
    )
    events = _event_briefs_by_id(db, event_ids)
    labels = _condition_labels_by_id(db, user_id, condition_ids)
    items = []
    for row in rows:
        condition_id = row.get("condition_id")
        parsed_condition_id = None if condition_id is None else int(condition_id)
        event_id = int(row["event_id"])
        items.append(
            Notification(
                id=int(row["id"]),
                event_id=event_id,
                condition_id=parsed_condition_id,
                channel=row.get("channel") or "line",
                message_ja=row.get("message_ja") or "",
                sent_at=to_kst_iso(row["sent_at"]) or "",
                event=events.get(event_id),
                condition=None if parsed_condition_id is None else labels.get(parsed_condition_id),
            )
        )
    return items


def list_saved_conditions(db: Client, user_id: int) -> SavedConditionListResponse:
    rows = (
        db.table("saved_conditions")
        .select(SAVED_CONDITION_COLUMNS)
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .order("id", desc=True)
        .limit(MAX_LIST_ROWS)
        .execute()
        .data
        or []
    )
    matched = _matched_condition_ids(db, user_id, [int(row["id"]) for row in rows])
    return SavedConditionListResponse(items=[_saved_condition(row, matched) for row in rows])


def create_saved_condition(db: Client, user_id: int, body: SavedConditionCreate) -> SavedCondition:
    keywords = [k.strip() for k in body.keywords or [] if k.strip()]
    row: dict[str, Any] = {
        "user_id": user_id,
        "label_ja": body.label_ja or "",
        "date_from": body.date_from.isoformat() if body.date_from else None,
        "date_to": body.date_to.isoformat() if body.date_to else None,
        "area": body.area,
        "category": body.category,
        "companion": body.companion,
        "keywords": keywords,
        "notify_line": body.notify_line,
    }
    stored = db.table("saved_conditions").insert(row).execute().data or []
    if not stored:
        raise RuntimeError("saved_conditions insert returned no row")
    created = {**row, **stored[0]}
    matched = _matched_condition_ids(db, user_id, [int(created["id"])])
    return _saved_condition(created, matched)


def delete_saved_condition(db: Client, user_id: int, condition_id: str) -> None:
    parsed_id = _parse_id(condition_id, _condition_not_found)
    rows = (
        db.table("saved_conditions")
        .select("id,user_id")
        .eq("id", parsed_id)
        .limit(1)
        .execute()
        .data
    )
    if not rows:
        raise _condition_not_found()
    if int(rows[0]["user_id"]) != user_id:
        raise _forbidden()
    db.table("saved_conditions").delete().eq("id", parsed_id).eq("user_id", user_id).execute()


def list_notifications(db: Client, user_id: int) -> NotificationListResponse:
    rows = (
        db.table("notifications")
        .select(NOTIFICATION_COLUMNS)
        .eq("user_id", user_id)
        .order("sent_at", desc=True)
        .order("id", desc=True)
        .limit(MAX_LIST_ROWS)
        .execute()
        .data
        or []
    )
    return NotificationListResponse(items=_notifications(db, user_id, rows))


def get_notification(db: Client, user_id: int, notification_id: str) -> Notification:
    parsed_id = _parse_id(notification_id, _notification_not_found)
    rows = (
        db.table("notifications")
        .select(NOTIFICATION_COLUMNS)
        .eq("id", parsed_id)
        .limit(1)
        .execute()
        .data
    )
    if not rows:
        raise _notification_not_found()
    if int(rows[0]["user_id"]) != user_id:
        raise _forbidden()
    # The event and condition lookups run only after the ownership check.
    return _notifications(db, user_id, rows[:1])[0]
