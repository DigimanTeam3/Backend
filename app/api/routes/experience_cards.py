from fastapi import APIRouter

from app.api.deps import CurrentUser, DbSession
from app.core.exceptions import AppError
from app.models import ExperienceCard, User
from app.schemas.badge import ExperienceCardOut, ExperienceCardUpdate
from app.services.media import ensure_own_media_url

router = APIRouter(prefix="/experience-cards", tags=["experience-cards"])


def _get_my_card(db, card_id: int, user: User) -> ExperienceCard:
    card = db.get(ExperienceCard, card_id)
    # 다른 사람 카드는 존재 여부도 알리지 않는다
    if card is None or card.user_id != user.id:
        raise AppError(404, "CARD_NOT_FOUND", "Experience Card를 찾을 수 없습니다.")
    return card


@router.get("/{card_id}", response_model=ExperienceCardOut)
def get_card(card_id: int, db: DbSession, user: CurrentUser) -> ExperienceCardOut:
    return ExperienceCardOut.model_validate(_get_my_card(db, card_id, user))


@router.patch("/{card_id}", response_model=ExperienceCardOut)
def update_card(card_id: int, body: ExperienceCardUpdate, db: DbSession, user: CurrentUser) -> ExperienceCardOut:
    """메모와 카드 대표 사진(user_image) 수정. 보낸 필드만 바뀐다."""
    card = _get_my_card(db, card_id, user)
    changes = body.model_dump(exclude_unset=True)
    if "user_image" in changes:
        ensure_own_media_url(changes["user_image"], "user_image")
    for field, value in changes.items():
        setattr(card, field, value)
    db.commit()
    db.refresh(card)
    return ExperienceCardOut.model_validate(card)
