"""테스트·데모용 시드 데이터 (서울 행사 + 행사별 미션).

    python -m scripts.seed              # 없는 것만 추가 (여러 번 실행해도 안전)
    python -m scripts.seed --reset      # seed 행사를 지우고 다시 넣기 (관련 참여·뱃지도 삭제됨)

행사 일시는 실행 시점 기준으로 계산하므로 언제 실행해도 "진행 중 / 예정 / 종료"가 섞여 있다.
장소 좌표는 실제 장소, 행사 내용은 테스트용으로 만든 것이다.
"""

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.enums import EventCategory, MissionDifficulty, MissionVerificationMethod, SeoulRegion
from app.core.time import KST, UTC, utcnow
from app.db.session import SessionLocal
from app.models import Event, Mission

C = EventCategory
R = SeoulRegion
PHOTO = MissionVerificationMethod.photo
TEXT = MissionVerificationMethod.text


@dataclass
class SeedEvent:
    key: str
    name: str
    category: EventCategory
    venue: str
    address: str
    region: SeoulRegion
    lat: float
    lng: float
    start_days: int  # 오늘(KST 0시) 기준 시작일 오프셋
    days: int  # 기간(일)
    description: str
    is_free: bool = True
    fee_text: str | None = None
    radius: int = 300
    organizer: str | None = None
    missions: list[tuple[str, str, MissionVerificationMethod, bool]] = field(default_factory=list)


SEED_EVENTS: list[SeedEvent] = [
    SeedEvent(
        "demo-gwanghwamun", "[DEMO] 광화문 겨울 빛 축제", C.festival, "광화문광장", "서울 종로구 세종대로 172",
        R.jongno, 37.5725, 126.9769, -1, 10,
        "데모 시연용 행사입니다. 인증 반경이 넓게 설정되어 있습니다.", radius=1500, organizer="Team3 데모",
        missions=[
            ("광장 조형물 앞에서 사진 찍기", "가장 마음에 드는 조형물과 함께 사진을 남겨 보세요.", PHOTO, True),
            ("오늘의 한 줄 후기", "행사에서 가장 인상 깊었던 점을 한 줄로 적어 주세요.", TEXT, True),
            ("길거리 간식 먹어 보기", "주변 노점에서 간식을 먹고 사진을 찍어 보세요.", PHOTO, False),
        ],
    ),
    SeedEvent(
        "cheonggye-lantern", "서울 청계천 등불 축제", C.festival, "청계광장", "서울 종로구 태평로1가 1",
        R.jongno, 37.5693, 126.9784, -3, 18,
        "청계천을 따라 수백 개의 등불이 밤을 밝히는 겨울 축제입니다.", organizer="서울시",
        missions=[
            ("대표 등불 앞에서 사진 찍기", "입구의 대형 등불 앞에서 인증 사진을 찍어 주세요.", PHOTO, True),
            ("가장 예쁜 등불 소개하기", "가장 마음에 든 등불과 그 이유를 적어 주세요.", TEXT, True),
        ],
    ),
    SeedEvent(
        "gyeongbok-hanbok", "경복궁 한복 체험의 날", C.traditional, "경복궁", "서울 종로구 사직로 161",
        R.jongno, 37.5796, 126.9770, -2, 7,
        "한복을 입고 경복궁을 산책하는 전통문화 체험 프로그램입니다.", is_free=False, fee_text="입장료 3,000원 (한복 착용 시 무료)",
        radius=500, organizer="국가유산청",
        missions=[
            ("근정전 앞에서 한복 사진", "근정전을 배경으로 한복 사진을 찍어 주세요.", PHOTO, True),
            ("경회루 찾아가기", "경회루를 찾아 사진을 남겨 주세요.", PHOTO, True),
            ("체험 소감 남기기", "한복을 입어 본 소감을 적어 주세요.", TEXT, True),
        ],
    ),
    SeedEvent(
        "ddp-design", "DDP 서울 디자인 위크", C.exhibition, "동대문디자인플라자", "서울 중구 을지로 281",
        R.jung, 37.5665, 127.0092, 0, 14,
        "국내외 디자이너의 작품을 만날 수 있는 디자인 전시입니다.", organizer="서울디자인재단",
        missions=[
            ("가장 인상 깊은 작품 사진", "마음에 든 작품을 사진으로 남겨 주세요.", PHOTO, True),
            ("작품 감상평", "그 작품이 인상 깊었던 이유를 적어 주세요.", TEXT, True),
        ],
    ),
    SeedEvent(
        "museum-korea-japan", "한일 교류 특별전: 바다를 건넌 이야기", C.korea_japan, "국립중앙박물관",
        "서울 용산구 서빙고로 137", R.yongsan, 37.5240, 126.9803, -10, 40,
        "한국과 일본의 교류 역사를 유물로 살펴보는 특별 전시입니다.", organizer="국립중앙박물관", radius=400,
        missions=[
            ("전시 입구 포스터 사진", "특별전 입구 포스터를 사진으로 찍어 주세요.", PHOTO, True),
            ("일본과 관련된 유물 찾기", "일본과 관련된 유물 하나를 찾아 이름을 적어 주세요.", TEXT, True),
        ],
    ),
    SeedEvent(
        "seoulforest-market", "서울숲 주말 플리마켓", C.experience, "서울숲", "서울 성동구 뚝섬로 273",
        R.seongdong, 37.5444, 127.0374, 2, 2,
        "지역 작가와 셀러가 참여하는 주말 플리마켓입니다.", organizer="성동구",
        missions=[
            ("마음에 드는 소품 사진", "가장 마음에 든 소품을 사진으로 남겨 주세요.", PHOTO, True),
            ("셀러와 인사하기", "셀러와 나눈 대화를 짧게 적어 주세요.", TEXT, False),
        ],
    ),
    SeedEvent(
        "olympic-park-concert", "올림픽공원 겨울 야외 콘서트", C.performance, "올림픽공원 88잔디마당",
        "서울 송파구 올림픽로 424", R.songpa, 37.5202, 127.1214, 5, 1,
        "인디 밴드들이 출연하는 야외 콘서트입니다.", is_free=False, fee_text="전석 15,000원", radius=500,
        missions=[
            ("무대 사진 찍기", "공연 무대를 사진으로 남겨 주세요.", PHOTO, True),
            ("가장 좋았던 곡", "가장 기억에 남는 곡을 적어 주세요.", TEXT, True),
        ],
    ),
    SeedEvent(
        "hangang-run", "한강 여의도 나이트 런", C.sports, "여의도한강공원", "서울 영등포구 여의동로 330",
        R.yeongdeungpo, 37.5284, 126.9326, 7, 1,
        "한강변을 달리는 5km 야간 러닝 이벤트입니다.", is_free=False, fee_text="참가비 20,000원 (기념품 포함)",
        radius=800,
        missions=[
            ("출발선 인증 사진", "출발선에서 인증 사진을 찍어 주세요.", PHOTO, True),
            ("완주 소감", "완주 소감을 적어 주세요.", TEXT, True),
        ],
    ),
    SeedEvent(
        "bukchon-tea", "북촌 한옥 다도 체험", C.traditional, "북촌한옥마을", "서울 종로구 계동길 37",
        R.jongno, 37.5826, 126.9831, -5, 30,
        "한옥에서 전통차를 직접 우려 마시는 체험입니다.", is_free=False, fee_text="1인 10,000원",
        missions=[
            ("우려낸 차 사진", "직접 우려낸 차를 사진으로 남겨 주세요.", PHOTO, True),
            ("차 맛 표현하기", "마셔 본 차의 맛을 한 줄로 표현해 주세요.", TEXT, True),
        ],
    ),
    SeedEvent(
        "hongdae-busking", "홍대 거리 버스킹 페스티벌", C.performance, "홍대 걷고싶은거리", "서울 마포구 어울마당로 65",
        R.mapo, 37.5531, 126.9227, -1, 3,
        "홍대 거리 곳곳에서 열리는 버스킹 공연입니다.",
        missions=[
            ("버스킹 공연 사진", "보고 있는 버스킹 공연을 사진으로 찍어 주세요.", PHOTO, True),
        ],
    ),
    SeedEvent(
        "namsan-tower", "남산 서울타워 야경 투어", C.experience, "N서울타워", "서울 용산구 남산공원길 105",
        R.yongsan, 37.5512, 126.9882, -20, 60,
        "남산에 올라 서울 야경을 감상하는 투어 프로그램입니다.", radius=400,
        missions=[
            ("야경 사진", "타워에서 본 서울 야경을 찍어 주세요.", PHOTO, True),
            ("사랑의 자물쇠 찾기", "자물쇠 존을 찾아 사진을 남겨 주세요.", PHOTO, False),
        ],
    ),
    SeedEvent(
        "coex-anime", "코엑스 한일 애니메이션 페어", C.korea_japan, "코엑스", "서울 강남구 영동대로 513",
        R.gangnam, 37.5115, 127.0595, -30, 3,
        "한일 애니메이션 굿즈와 상영회가 열린 페어입니다 (종료된 행사 예시).", is_free=False, fee_text="입장권 12,000원",
        missions=[
            ("부스 사진", "가장 좋았던 부스 사진을 찍어 주세요.", PHOTO, True),
        ],
    ),
]


def _kst_midnight_utc(offset_days: int) -> datetime:
    today = utcnow().astimezone(KST).date()
    return datetime(today.year, today.month, today.day, tzinfo=KST).astimezone(UTC) + timedelta(days=offset_days)


def seed(db: Session, reset: bool = False) -> tuple[int, int]:
    if reset:
        db.execute(delete(Event).where(Event.source == "seed"))
        db.commit()

    added_events = added_missions = 0
    for item in SEED_EVENTS:
        external_id = f"seed-{item.key}"
        if db.scalar(select(Event.id).where(Event.external_id == external_id)) is not None:
            continue
        start = _kst_midnight_utc(item.start_days) + timedelta(hours=10)  # 10:00 KST 시작
        end = _kst_midnight_utc(item.start_days + item.days) - timedelta(minutes=1)  # 마지막 날 23:59 KST
        event = Event(
            source="seed",
            external_id=external_id,
            name=item.name,
            description=item.description,
            category=item.category,
            start_datetime=start,
            end_datetime=end,
            venue_name=item.venue,
            address=item.address,
            region=item.region,
            latitude=item.lat,
            longitude=item.lng,
            verification_radius=item.radius,
            is_free=item.is_free,
            fee_text=item.fee_text,
            participation_information="현장에서 자유롭게 참여할 수 있습니다." if item.is_free else item.fee_text,
            organizer=item.organizer,
            official_url=None,
            thumbnail_image=None,
        )
        db.add(event)
        db.flush()
        added_events += 1
        for order, (title, desc, method, required) in enumerate(item.missions):
            db.add(
                Mission(
                    event_id=event.id,
                    title=title,
                    description=desc,
                    difficulty=MissionDifficulty.easy,
                    verification_method=method,
                    required=required,
                    sort_order=order,
                )
            )
            added_missions += 1
    db.commit()
    return added_events, added_missions


def main() -> None:
    parser = argparse.ArgumentParser(description="시드 데이터 넣기")
    parser.add_argument("--reset", action="store_true", help="seed 행사를 지우고 다시 넣기")
    args = parser.parse_args()
    with SessionLocal() as db:
        events, missions = seed(db, reset=args.reset)
    print(f"seed 완료: 행사 {events}개, 미션 {missions}개 추가")


if __name__ == "__main__":
    main()
