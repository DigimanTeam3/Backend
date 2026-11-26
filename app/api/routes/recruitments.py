from fastapi import APIRouter, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import CurrentUser, DbSession, OptionalUser, Pagination
from app.core.exceptions import AppError
from app.models import Comment, RecruitmentPost, User
from app.schemas.common import Page, UserBrief
from app.schemas.recruitment import (
    CommentCreate,
    CommentOut,
    RecruitmentCreate,
    RecruitmentOut,
    RecruitmentUpdate,
)
from app.services.events import get_event_or_404
from app.services.media import ensure_own_media_url

router = APIRouter(tags=["recruitments"])


def _comment_count(db: Session, recruitment_ids: list[int]) -> dict[int, int]:
    if not recruitment_ids:
        return {}
    rows = db.execute(
        select(Comment.recruitment_id, func.count(Comment.id))
        .where(Comment.recruitment_id.in_(recruitment_ids))
        .group_by(Comment.recruitment_id)
    ).all()
    return dict(rows)


def to_recruitment_out(post: RecruitmentPost, comment_count: int, user: User | None) -> RecruitmentOut:
    return RecruitmentOut(
        id=post.id,
        event_id=post.event_id,
        event_name=post.event.name,
        author=UserBrief.model_validate(post.author),
        title=post.title,
        content=post.content,
        image=post.image,
        comment_count=comment_count,
        is_mine=user is not None and post.user_id == user.id,
        created_at=post.created_at,
        updated_at=post.updated_at,
    )


def recruitment_page(db: Session, stmt, pagination, user: User | None) -> Page[RecruitmentOut]:
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    posts = list(
        db.scalars(
            stmt.order_by(RecruitmentPost.created_at.desc(), RecruitmentPost.id.desc())
            .offset(pagination.offset)
            .limit(pagination.size)
        )
    )
    counts = _comment_count(db, [p.id for p in posts])
    items = [to_recruitment_out(p, counts.get(p.id, 0), user) for p in posts]
    return Page(items=items, total=total, page=pagination.page, size=pagination.size)


def _get_post_or_404(db: Session, recruitment_id: int) -> RecruitmentPost:
    post = db.get(RecruitmentPost, recruitment_id)
    if post is None:
        raise AppError(404, "RECRUITMENT_NOT_FOUND", "모집글을 찾을 수 없습니다.")
    return post


def _ensure_author(owner_id: int, user: User) -> None:
    if owner_id != user.id:
        raise AppError(403, "FORBIDDEN", "작성자만 수정·삭제할 수 있습니다.")


def _to_comment_out(comment: Comment, user: User | None) -> CommentOut:
    return CommentOut(
        id=comment.id,
        recruitment_id=comment.recruitment_id,
        author=UserBrief.model_validate(comment.author),
        content=comment.content,
        is_mine=user is not None and comment.user_id == user.id,
        created_at=comment.created_at,
    )


# --- 모집글 ---


@router.get("/events/{event_id}/recruitments", response_model=Page[RecruitmentOut])
def list_event_recruitments(
    event_id: int, db: DbSession, pagination: Pagination, user: OptionalUser
) -> Page[RecruitmentOut]:
    get_event_or_404(db, event_id)
    stmt = select(RecruitmentPost).where(RecruitmentPost.event_id == event_id)
    return recruitment_page(db, stmt, pagination, user)


@router.post("/events/{event_id}/recruitments", response_model=RecruitmentOut, status_code=status.HTTP_201_CREATED)
def create_recruitment(event_id: int, body: RecruitmentCreate, db: DbSession, user: CurrentUser) -> RecruitmentOut:
    get_event_or_404(db, event_id)
    ensure_own_media_url(body.image, "image")
    post = RecruitmentPost(event_id=event_id, user_id=user.id, title=body.title, content=body.content, image=body.image)
    db.add(post)
    db.commit()
    db.refresh(post)
    return to_recruitment_out(post, 0, user)


@router.get("/recruitments/{recruitment_id}", response_model=RecruitmentOut)
def get_recruitment(recruitment_id: int, db: DbSession, user: OptionalUser) -> RecruitmentOut:
    post = _get_post_or_404(db, recruitment_id)
    return to_recruitment_out(post, _comment_count(db, [post.id]).get(post.id, 0), user)


@router.patch("/recruitments/{recruitment_id}", response_model=RecruitmentOut)
def update_recruitment(
    recruitment_id: int, body: RecruitmentUpdate, db: DbSession, user: CurrentUser
) -> RecruitmentOut:
    post = _get_post_or_404(db, recruitment_id)
    _ensure_author(post.user_id, user)
    changes = body.model_dump(exclude_unset=True)
    if "image" in changes:
        ensure_own_media_url(changes["image"], "image")
    for field in ("title", "content"):
        if field in changes and changes[field] is None:
            raise AppError(422, "VALIDATION_ERROR", f"{field}는 비울 수 없습니다.")
    for field, value in changes.items():
        setattr(post, field, value)
    db.commit()
    db.refresh(post)
    return to_recruitment_out(post, _comment_count(db, [post.id]).get(post.id, 0), user)


@router.delete("/recruitments/{recruitment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_recruitment(recruitment_id: int, db: DbSession, user: CurrentUser) -> Response:
    post = _get_post_or_404(db, recruitment_id)
    _ensure_author(post.user_id, user)
    db.delete(post)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- 댓글 ---


@router.get("/recruitments/{recruitment_id}/comments", response_model=Page[CommentOut])
def list_comments(recruitment_id: int, db: DbSession, pagination: Pagination, user: OptionalUser) -> Page[CommentOut]:
    _get_post_or_404(db, recruitment_id)
    stmt = select(Comment).where(Comment.recruitment_id == recruitment_id)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    comments = db.scalars(
        stmt.order_by(Comment.created_at, Comment.id).offset(pagination.offset).limit(pagination.size)
    )
    return Page(
        items=[_to_comment_out(c, user) for c in comments], total=total, page=pagination.page, size=pagination.size
    )


@router.post(
    "/recruitments/{recruitment_id}/comments", response_model=CommentOut, status_code=status.HTTP_201_CREATED
)
def create_comment(recruitment_id: int, body: CommentCreate, db: DbSession, user: CurrentUser) -> CommentOut:
    _get_post_or_404(db, recruitment_id)
    comment = Comment(recruitment_id=recruitment_id, user_id=user.id, content=body.content)
    db.add(comment)
    db.commit()
    db.refresh(comment)
    return _to_comment_out(comment, user)


@router.delete("/comments/{comment_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_comment(comment_id: int, db: DbSession, user: CurrentUser) -> Response:
    comment = db.get(Comment, comment_id)
    if comment is None:
        raise AppError(404, "COMMENT_NOT_FOUND", "댓글을 찾을 수 없습니다.")
    _ensure_author(comment.user_id, user)
    db.delete(comment)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
