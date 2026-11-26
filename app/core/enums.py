"""DB·API에서 함께 쓰는 코드값. 화면 문구는 프론트 locales에서 코드값 → 문구로 변환한다."""

from enum import StrEnum


class AuthProvider(StrEnum):
    line = "line"
    demo = "demo"


class Language(StrEnum):
    ja = "ja"
    ko = "ko"


class EventCategory(StrEnum):
    festival = "festival"  # 축제
    exhibition = "exhibition"  # 전시
    performance = "performance"  # 공연
    sports = "sports"  # 스포츠
    traditional = "traditional"  # 전통문화
    experience = "experience"  # 체험
    korea_japan = "korea_japan"  # 한일교류
    etc = "etc"  # 기타


class SeoulRegion(StrEnum):
    """서울 25개 자치구 (핵심 타겟이 서울 거주자이므로 지역 = 자치구)."""

    gangnam = "gangnam"
    gangdong = "gangdong"
    gangbuk = "gangbuk"
    gangseo = "gangseo"
    gwanak = "gwanak"
    gwangjin = "gwangjin"
    guro = "guro"
    geumcheon = "geumcheon"
    nowon = "nowon"
    dobong = "dobong"
    dongdaemun = "dongdaemun"
    dongjak = "dongjak"
    mapo = "mapo"
    seodaemun = "seodaemun"
    seocho = "seocho"
    seongdong = "seongdong"
    seongbuk = "seongbuk"
    songpa = "songpa"
    yangcheon = "yangcheon"
    yeongdeungpo = "yeongdeungpo"
    yongsan = "yongsan"
    eunpyeong = "eunpyeong"
    jongno = "jongno"
    jung = "jung"
    jungnang = "jungnang"
    etc = "etc"  # 서울 외 또는 알 수 없음


SEOUL_GU_TO_REGION: dict[str, SeoulRegion] = {
    "강남구": SeoulRegion.gangnam,
    "강동구": SeoulRegion.gangdong,
    "강북구": SeoulRegion.gangbuk,
    "강서구": SeoulRegion.gangseo,
    "관악구": SeoulRegion.gwanak,
    "광진구": SeoulRegion.gwangjin,
    "구로구": SeoulRegion.guro,
    "금천구": SeoulRegion.geumcheon,
    "노원구": SeoulRegion.nowon,
    "도봉구": SeoulRegion.dobong,
    "동대문구": SeoulRegion.dongdaemun,
    "동작구": SeoulRegion.dongjak,
    "마포구": SeoulRegion.mapo,
    "서대문구": SeoulRegion.seodaemun,
    "서초구": SeoulRegion.seocho,
    "성동구": SeoulRegion.seongdong,
    "성북구": SeoulRegion.seongbuk,
    "송파구": SeoulRegion.songpa,
    "양천구": SeoulRegion.yangcheon,
    "영등포구": SeoulRegion.yeongdeungpo,
    "용산구": SeoulRegion.yongsan,
    "은평구": SeoulRegion.eunpyeong,
    "종로구": SeoulRegion.jongno,
    "중구": SeoulRegion.jung,
    "중랑구": SeoulRegion.jungnang,
}


class EventStatus(StrEnum):
    upcoming = "upcoming"
    ongoing = "ongoing"
    ended = "ended"


class EventSort(StrEnum):
    start_asc = "start_asc"
    start_desc = "start_desc"
    distance = "distance"


class ParticipationStatus(StrEnum):
    joined = "joined"  # 참여 기록만 생성
    verified = "verified"  # 위치 인증 완료


class ParticipationVerificationMethod(StrEnum):
    gps = "gps"  # LATER: qr, ticket


class MissionDifficulty(StrEnum):
    easy = "easy"
    normal = "normal"
    hard = "hard"


class MissionVerificationMethod(StrEnum):
    photo = "photo"
    text = "text"  # LATER: location, quiz, qr


class SubmissionStatus(StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class BadgeType(StrEnum):
    participation = "participation"
    complete = "complete"
