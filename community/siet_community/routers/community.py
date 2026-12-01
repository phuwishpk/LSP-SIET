"""
SIET Space community API (Facebook-style feed + point wallet).

All routes require a workspace JWT (``get_current_user``) because every
action is attributed to a MariaDB user id.
"""

from __future__ import annotations

import os
import re
import asyncio
import shutil
import time
import uuid
from collections import deque
from datetime import date, datetime, timedelta
from typing import Any, Deque, Dict, List, Literal, Optional, Union

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from siet_platform.auth_jwt import get_current_user
from siet_community import moderation
from siet_platform import audit, library, notifications as inbox, points, ratelimit, throttle, usage
from siet_community import repository as repo
from siet_platform.cache.service import cache_service
from siet_core.config import DATA_FOLDER
from siet_quiz.domain import QuizSession
from siet_roadmap.domain import RoadmapSession
from siet_platform.http import (
    _guard_spam,
    _insufficient,
    _internal_error,
    _library_error,
    _owner,
    _resolve_pick,
    _resolve_scope,
    _uid,
)
from siet_platform.users import USER_ROLE_ADMIN, USER_ROLE_TEACHER, User
from siet_core.exceptions import (
    ConfigurationError,
    ExternalServiceError,
    InvalidInputError,
    NotFoundError,
    RateLimitError,
)

router = APIRouter(prefix="/community", tags=["community"])

UPLOAD_DIR = os.path.join(DATA_FOLDER, "community")
MAX_UPLOAD_MB = int(os.getenv("COMMUNITY_MAX_UPLOAD_MB", "50"))
ALLOWED_UPLOAD_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".md", ".txt", ".docx", ".pptx", ".zip"}
# Minimum substance before something counts as a post / knowledge document.
MIN_POST_CHARS = int(os.getenv("SPAM_MIN_POST_CHARS", "15"))
MIN_DOCUMENT_CHARS = int(os.getenv("SPAM_MIN_DOCUMENT_CHARS", "80"))
MIN_ROOM_NAME_CHARS = int(os.getenv("SPAM_MIN_ROOM_NAME_CHARS", "3"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _generate_room_code() -> str:
    """Discussion rooms have no course code, so give them a stable handle."""
    return f"TALK-{uuid.uuid4().hex[:6].upper()}"


def _is_staff(user: User) -> bool:
    return (user.role or "") in {USER_ROLE_ADMIN, USER_ROLE_TEACHER}


ROOM_POST_FORBIDDEN = (
    "เฉพาะสมาชิกที่เข้าร่วมชั้นเรียนนี้หรือผู้สอนประจำวิชาเท่านั้นที่สามารถสร้างโพสต์ได้ กรุณาเข้าร่วมชั้นเรียนก่อน"
)


async def _require_room_post_access(course_id: int, user: User) -> Dict[str, Any]:
    """
    Posting into a room: the room must exist and be active, and the author must
    be a member, the room's creator, or staff (teacher/admin). Every route that
    can put a post into a room goes through here, so the rule has one home.
    """
    room = await repo.get_course(course_id)
    if not room:
        raise HTTPException(status_code=404, detail="Course not found")
    if (room.get("status") or repo.STATUS_ACTIVE) == repo.STATUS_ARCHIVED:
        raise HTTPException(status_code=400, detail="ห้องนี้ถูกเก็บถาวรแล้ว โพสต์เพิ่มไม่ได้")
    uid = _uid(user)
    if _is_staff(user) or int(room.get("created_by") or 0) == uid:
        return room
    if await repo.member_role(course_id, uid) is None:
        raise HTTPException(status_code=403, detail=ROOM_POST_FORBIDDEN)
    return room


def _display(user: User) -> str:
    return user.display_name or user.username


def _duplicate(exc: ratelimit.DuplicateContent) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=exc.message,
        headers={"X-Duplicate-Of": str(exc.existing_id or "")},
    )


async def _post_or_404(post_id: int) -> Dict[str, Any]:
    post = await repo.get_post_raw(post_id)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    return post


async def _visible_post_or_404(post_id: int, user: User) -> Dict[str, Any]:
    """
    The raw post, but only if this viewer may read it. A hidden post answers
    404 exactly like a missing one, so nobody can probe for private ids.
    """
    post = await _post_or_404(post_id)
    uid = _uid(user)
    room, is_member = None, False
    room_id = post.get("course_id") or post.get("room_id")
    if room_id:
        room = await repo.get_course(int(room_id))
        is_member = await repo.member_role(int(room_id), uid) is not None
    if not repo.post_visible_to(
        post, uid, is_admin=user.role == USER_ROLE_ADMIN, room=room, is_member=is_member
    ):
        raise HTTPException(status_code=404, detail="Post not found")
    return post


def _clean_visibility(value: Optional[str], *, has_room: bool) -> str:
    """``course`` only means something inside a room; elsewhere it is public."""
    v = (value or repo.VISIBILITY_PUBLIC).strip().lower()
    if v not in repo.VISIBILITIES:
        raise HTTPException(status_code=400, detail="visibility ต้องเป็น public, course หรือ private")
    if v == repo.VISIBILITY_COURSE and not has_room:
        return repo.VISIBILITY_PUBLIC
    return v


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class CourseCreate(BaseModel):
    """
    A room. ``kind="course"`` is an official course room (staff only, needs a
    course code); ``kind="club"`` is a discussion room any student may open,
    where the code is generated for them.
    """

    name: str = Field(..., min_length=2, max_length=128)
    code: Optional[str] = Field(default=None, max_length=32)
    description: Optional[str] = Field(default=None, max_length=255)
    kind: Literal["course", "club"] = "course"
    category_id: Optional[int] = Field(default=None, ge=1)
    term: Optional[str] = Field(default=None, max_length=16)
    join_code: Optional[str] = Field(default=None, max_length=32)
    is_private: bool = False


class CourseUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=128)
    code: Optional[str] = Field(default=None, min_length=2, max_length=32)
    description: Optional[str] = Field(default=None, max_length=255)
    # 0 clears the category; "" clears the term / join code.
    category_id: Optional[int] = Field(default=None, ge=0)
    term: Optional[str] = Field(default=None, max_length=16)
    join_code: Optional[str] = Field(default=None, max_length=32)
    is_private: Optional[bool] = None


class CourseJoin(BaseModel):
    code: Optional[str] = Field(default=None, max_length=32)


class MemberRoleUpdate(BaseModel):
    role: Literal["member", "ta"]


class ReportCreate(BaseModel):
    target_type: Literal["post", "comment", "user", "document"]
    target_id: int = Field(..., ge=1)
    reason: Literal["spam", "harassment", "inappropriate", "copyright", "other"]
    detail: Optional[str] = Field(default=None, max_length=500)


class RoomReportResolve(BaseModel):
    """What a room owner may do about a report in their room."""

    status: Literal["dismissed", "actioned"]
    action: Literal["none", "hide_post", "delete_comment"] = "none"
    note: Optional[str] = Field(default=None, max_length=255)


class SavedCollectionCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)


class ReactionBody(BaseModel):
    kind: Literal["like", "helpful"]


class PostEditBody(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    content: Optional[str] = Field(default=None, max_length=20000)
    tags: Optional[str] = Field(default=None, max_length=255)
    # 0 or negative clears the course link
    course_id: Optional[int] = None
    # who may read it; "private" is how an author hides a post without deleting it
    visibility: Optional[Literal["public", "course", "private"]] = None


class CommentBody(BaseModel):
    content: str = Field(..., min_length=1, max_length=4000)
    parent_id: Optional[int] = Field(default=None, gt=0)


class QuizSubmitBody(BaseModel):
    play_id: int
    answers: Dict[str, Optional[str]] = Field(default_factory=dict)


class StudyQuizBody(BaseModel):
    topic: str = Field(..., min_length=1, max_length=500)
    question_count: int = Field(default=10, ge=1, le=20)
    language: str = "th"
    difficulty: Literal["easy", "medium", "hard"] = "medium"
    # "mixed" mixes multiple choice, fill in the blank and matching.
    question_type: Literal["mcq", "fill", "matching", "mixed"] = "mcq"
    # Same knowledge picker as the roadmap: "none" = no library, the model only.
    scope: Literal["auto", "course", "personal", "document", "notebook", "none"] = "auto"
    course_id: Optional[int] = None
    document_ids: List[int] = Field(default_factory=list, max_length=20)
    notebook_ids: List[str] = Field(default_factory=list, max_length=20)
    source_ids: List[str] = Field(default_factory=list, max_length=20)


class StudyRoadmapBody(BaseModel):
    description: str = Field(..., min_length=1, max_length=2000)
    title: Optional[str] = Field(default=None, max_length=200)
    # None = the model decides how big the plan is.
    node_count: Optional[int] = Field(default=None, ge=3, le=300)
    language: str = "th"
    # Same knowledge picker as POST /ask, plus "none": no library, only the web
    # (per ``web``) and the model's own knowledge.
    scope: Literal["auto", "course", "personal", "document", "notebook", "none"] = "auto"
    course_id: Optional[int] = None
    # Several documents may be picked at once, together with notebook sources,
    # whole courses and all of the learner's own files.
    document_ids: List[int] = Field(default_factory=list, max_length=50)
    notebook_ids: List[str] = Field(default_factory=list, max_length=20)
    source_ids: List[str] = Field(default_factory=list, max_length=50)
    course_ids: List[int] = Field(default_factory=list, max_length=10)
    include_personal: bool = False
    # Web support: "auto" = web text only where the library has nothing (every node
    # still gets reading links), "always" = web text everywhere, "off" = no web.
    web: Literal["auto", "always", "off"] = "auto"
    # What the learner says about themselves (None = not given).
    level: Optional[Literal["beginner", "intermediate", "advanced"]] = None
    duration: Optional[Literal["1w", "2w", "1m", "semester"]] = None
    focus: Optional[Literal["theory", "practice", "project", "exam"]] = None

    def preferences(self) -> Dict[str, str]:
        return {k: v for k, v in (("level", self.level), ("duration", self.duration), ("focus", self.focus)) if v}


class NotificationsRead(BaseModel):
    ids: Optional[List[int]] = None


# ---------------------------------------------------------------------------
# Profile / wallet
# ---------------------------------------------------------------------------


@router.get("/me")
async def community_me(user: User = Depends(get_current_user)) -> Dict[str, Any]:
    uid = _uid(user)
    return {
        "user": {
            "id": str(uid),
            "username": user.username,
            "display_name": user.display_name,
            "email": user.email,
            "avatar_url": user.avatar_url,
            "role": user.role,
            "student_id": user.student_id,
        },
        "balance": await points.get_balance(uid),
        "exempt": user.is_points_exempt,
        "costs": dict(points.COSTS),
        "stats": await repo.user_stats(uid),
    }


@router.get("/wallet")
async def wallet(
    limit: int = Query(default=30, ge=1, le=200),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    uid = _uid(user)
    return {
        "balance": await points.get_balance(uid),
        "exempt": user.is_points_exempt,
        "role": user.role,
        "rules": points.rules_summary(),
        "history": await points.history(uid, limit),
        "stats": await repo.user_stats(uid),
    }


@router.get("/me/usage")
async def my_token_usage(
    days: int = Query(default=30, ge=1, le=365),
    limit: int = Query(default=30, ge=1, le=100),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Per-user token consumption, cost estimate, cache-hit savings, and recent question ledger."""
    uid = _uid(user)
    summary = await usage.get_user_token_summary(uid, days=days, limit=limit)
    return {
        **summary,
        "balance": await points.get_balance(uid),
        "exempt": user.is_points_exempt,
    }


# ---------------------------------------------------------------------------
# Courses ("ห้องวิชา")
# ---------------------------------------------------------------------------


@router.get("/categories")
async def list_categories(user: User = Depends(get_current_user)) -> List[Dict[str, Any]]:
    """The course categories (ภาควิชา/สาขา) with how many active rooms each holds."""
    return await repo.list_categories()


def _public_room(room: Dict[str, Any], *, manager: bool) -> Dict[str, Any]:
    """
    A room as the API hands it out. The join code is a secret the owner shares
    in class, so only the room's managers get it back; everyone else learns
    just whether one is required.
    """
    out = dict(room)
    code = out.pop("join_code", None)
    # List queries do not select the code itself, only a computed
    # ``requires_code`` flag; detail queries carry the real column.
    out["requires_code"] = bool(code) or bool(room.get("requires_code"))
    if manager and "join_code" in room:
        out["join_code"] = code
    out["status"] = out.get("status") or repo.STATUS_ACTIVE
    out["archived"] = out["status"] == repo.STATUS_ARCHIVED
    out["is_private"] = bool(out.get("is_private"))
    out["can_manage"] = manager
    return out


async def _room_or_404(course_id: int) -> Dict[str, Any]:
    course = await repo.get_course(course_id)
    if not course:
        raise HTTPException(status_code=404, detail="ไม่พบห้องนี้")
    return course


def _is_room_owner(course: Dict[str, Any], user: User) -> bool:
    return user.role == USER_ROLE_ADMIN or int(course.get("created_by") or 0) == _uid(user)


async def _can_manage_room(course: Dict[str, Any], user: User) -> bool:
    """
    Owner, admin, or a teaching assistant. The owner appoints TAs by hand, so
    the account's role is beside the point - a graduate student assisting a
    course manages its material like the teacher does.
    """
    if _is_room_owner(course, user):
        return True
    return await repo.member_role(int(course["id"]), _uid(user)) == repo.MEMBER_ROLE_TA


async def _room_or_403(course_id: int, user: User) -> Dict[str, Any]:
    """
    Fetch a room the caller owns (or any room, for an admin). Settings,
    archiving and the member list are the owner's call - a teaching assistant
    manages content, not the room itself.
    """
    course = await _room_or_404(course_id)
    if _is_room_owner(course, user):
        return course
    raise HTTPException(status_code=403, detail="แก้ไขได้เฉพาะห้องที่คุณสร้างเอง")


async def _managed_room_or_403(course_id: int, user: User) -> Dict[str, Any]:
    """Owner, admin or TA: the people who may add material and see the roster."""
    course = await _room_or_404(course_id)
    if await _can_manage_room(course, user):
        return course
    raise HTTPException(
        status_code=403,
        detail="เฉพาะผู้สอนหรือผู้ช่วยสอนของห้องนี้เท่านั้น",
    )


async def _category_or_400(category_id: Optional[int]) -> Optional[int]:
    if not category_id:
        return None
    if not await repo.get_category(int(category_id)):
        raise HTTPException(status_code=400, detail="ไม่พบหมวดหมู่ที่เลือก")
    return int(category_id)


@router.get("/courses")
async def list_courses(
    include_archived: bool = False,
    category_id: Optional[int] = Query(default=None, ge=1),
    user: User = Depends(get_current_user),
) -> List[Dict[str, Any]]:
    uid = _uid(user)
    rows = await repo.list_courses(uid, include_archived=include_archived, category_id=category_id)
    admin = user.role == USER_ROLE_ADMIN
    return [
        _public_room(
            r,
            manager=admin
            or int(r.get("created_by") or 0) == uid
            or r.get("membership_role") == repo.MEMBER_ROLE_TA,
        )
        for r in rows
    ]


@router.get("/courses/{course_id}")
async def get_course(course_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """One room, with the join code and management flags for its managers."""
    course = await _room_or_404(course_id)
    manager = await _can_manage_room(course, user)
    out = _public_room(course, manager=manager)
    out["is_owner"] = _is_room_owner(course, user)
    out["membership_role"] = await repo.member_role(course_id, _uid(user))
    out["joined"] = out["membership_role"] is not None
    if course.get("category_id"):
        category = await repo.get_category(int(course["category_id"]))
        out["category_name"] = category["name"] if category else None
        out["category_slug"] = category["slug"] if category else None
    return out


@router.post("/courses", status_code=201)
async def create_course(body: CourseCreate, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """
    Open a room.

    Official course rooms stay staff-only. Discussion rooms are open to every
    signed-in user, rate-limited so the sidebar cannot be flooded, and refused
    when a room with the same name already exists (the caller is pointed at it
    instead through ``X-Existing-Room``).
    """
    name = " ".join(body.name.split())
    if body.kind == repo.KIND_CLUB:
        if len(name) < MIN_ROOM_NAME_CHARS:
            raise HTTPException(
                status_code=400,
                detail=f"ตั้งชื่อห้องให้ยาวอย่างน้อย {MIN_ROOM_NAME_CHARS} ตัวอักษร",
            )
        await _guard_spam(user, "room")
        existing = await repo.find_room_by_name(name)
        if existing:
            raise HTTPException(
                status_code=409,
                detail=f'มีห้อง "{existing["name"]}" อยู่แล้ว เข้าร่วมห้องเดิมได้เลย',
                headers={"X-Existing-Room": str(existing["id"])},
            )
        code = _generate_room_code()
    else:
        if not _is_staff(user):
            raise HTTPException(
                status_code=403,
                detail="เฉพาะอาจารย์หรือผู้ดูแลเท่านั้นที่สร้างห้องวิชาได้ — นักศึกษาสร้างห้องพูดคุยได้",
            )
        if not body.code or len(body.code.strip()) < 2:
            raise HTTPException(status_code=400, detail="กรุณากรอกรหัสวิชา")
        code = body.code.strip()
        if await repo.find_course_by_code(code):
            raise HTTPException(status_code=409, detail="รหัสนี้ถูกใช้ไปแล้ว")

    category_id = await _category_or_400(body.category_id)
    try:
        course = await repo.create_course(
            code,
            name,
            body.description,
            _uid(user),
            kind=body.kind,
            category_id=category_id,
            term=body.term,
            join_code=body.join_code,
            is_private=bool(body.is_private) and body.kind != repo.KIND_CLUB,
        )
    except IntegrityError:
        # Two teachers raced for the same code; the pre-check above is advisory.
        raise HTTPException(status_code=409, detail="รหัสนี้ถูกใช้ไปแล้ว")
    return _public_room(course, manager=True)


@router.patch("/courses/{course_id}")
async def update_course(
    course_id: int, body: CourseUpdate, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """Rename a room, fix its code, file it under a category, set the term or join code."""
    course = await _room_or_403(course_id, user)
    code = body.code
    if code is not None and course.get("kind") == repo.KIND_CLUB:
        # Discussion-room handles are generated; there is nothing to edit.
        code = None
    if code is not None:
        clash = await repo.find_course_by_code(code)
        if clash and int(clash["id"]) != course_id:
            raise HTTPException(status_code=409, detail="รหัสนี้ถูกใช้ไปแล้ว")
    name = " ".join(body.name.split()) if body.name else None
    if name and course.get("kind") == repo.KIND_CLUB:
        clash = await repo.find_room_by_name(name)
        if clash and int(clash["id"]) != course_id:
            raise HTTPException(
                status_code=409,
                detail=f'มีห้อง "{clash["name"]}" อยู่แล้ว',
                headers={"X-Existing-Room": str(clash["id"])},
            )
    category_id = body.category_id
    if category_id:
        category_id = await _category_or_400(category_id)
    try:
        updated = await repo.update_course(
            course_id,
            name=name,
            description=body.description,
            code=code,
            category_id=category_id,
            term=body.term,
            join_code=body.join_code,
            is_private=body.is_private,
        )
    except IntegrityError:
        raise HTTPException(status_code=409, detail="รหัสนี้ถูกใช้ไปแล้ว")
    return _public_room(updated or course, manager=True)


@router.post("/courses/{course_id}/archive")
async def archive_course(course_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """
    Put a room away. It leaves the sidebar and pickers and stops taking members;
    posts stay in the feed and the library stays readable. Reversible.
    """
    await _room_or_403(course_id, user)
    await repo.set_course_status(course_id, archived=True)
    return _public_room(await _room_or_404(course_id), manager=True)


@router.post("/courses/{course_id}/restore")
async def restore_course(course_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    await _room_or_403(course_id, user)
    await repo.set_course_status(course_id, archived=False)
    return _public_room(await _room_or_404(course_id), manager=True)


@router.delete("/courses/{course_id}")
async def delete_course(course_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """
    Close a room.

    For an owner this archives it (see ``/archive``) - nothing is lost and it
    can be restored. An admin removes it for good: course documents, their
    SurrealDB sources and embeddings, the course notebook and the memberships
    go; posts survive and return to the main feed.
    """
    course = await _room_or_403(course_id, user)
    if user.role != USER_ROLE_ADMIN:
        await repo.set_course_status(course_id, archived=True)
        return {"ok": True, "id": course_id, "archived": True, "deleted": None}
    purged = await library.purge_course_library(course)
    await repo.delete_course(course_id)
    await audit.log_action(
        _uid(user), "room.purge", target_type="room", target_id=course_id,
        detail={"code": course.get("code"), "name": course.get("name"), "purged": purged},
    )
    return {"ok": True, "id": course_id, "archived": False, "deleted": course_id, "purged": purged}


@router.post("/courses/{course_id}/join")
async def join_course(
    course_id: int,
    body: Optional[CourseJoin] = None,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Join a room. A room with a join code admits students only with that code
    (``X-Join-Code-Required: 1`` on the 403 tells the client to ask for it);
    the room's managers never need it. Archived rooms take nobody new.
    """
    course = await _room_or_404(course_id)
    if (course.get("status") or repo.STATUS_ACTIVE) == repo.STATUS_ARCHIVED:
        raise HTTPException(status_code=400, detail="ห้องนี้ถูกเก็บถาวรแล้ว ไม่รับสมาชิกใหม่")
    uid = _uid(user)
    if await repo.member_role(course_id, uid) is not None:
        return {"ok": True, "joined": True}
    if not await _can_manage_room(course, user) and not repo.join_code_matches(
        course, body.code if body else None
    ):
        raise HTTPException(
            status_code=403,
            detail="ห้องนี้ต้องใช้รหัสเข้าห้องจากผู้สอน" if not (body and body.code) else "รหัสเข้าห้องไม่ถูกต้อง",
            headers={"X-Join-Code-Required": "1"},
        )
    await repo.set_course_membership(course_id, uid, True)
    return {"ok": True, "joined": True}


@router.delete("/courses/{course_id}/join")
async def leave_course(course_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    await _room_or_404(course_id)
    await repo.set_course_membership(course_id, _uid(user), False)
    return {"ok": True, "joined": False}


@router.get("/courses/{course_id}/members")
async def list_course_members(
    course_id: int, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """The roster, for the room's managers: who is in, since when, and who assists."""
    course = await _managed_room_or_403(course_id, user)
    items = await repo.list_course_members(course_id)
    owner_id = int(course.get("created_by") or 0)
    for m in items:
        m["is_owner"] = int(m["user_id"]) == owner_id
    return {
        "items": items,
        "owner_id": owner_id or None,
        "totals": {
            "members": len(items),
            "assistants": sum(1 for m in items if m["role"] == repo.MEMBER_ROLE_TA),
        },
    }


@router.patch("/courses/{course_id}/members/{member_id}")
async def set_member_role(
    course_id: int,
    member_id: int,
    body: MemberRoleUpdate,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Make a member a teaching assistant (or a plain member again). Owner only."""
    course = await _room_or_403(course_id, user)
    if member_id == int(course.get("created_by") or 0):
        raise HTTPException(status_code=400, detail="ผู้สร้างห้องเป็นผู้สอนอยู่แล้ว")
    if not await repo.set_member_role(course_id, member_id, body.role):
        raise HTTPException(status_code=404, detail="คนนี้ไม่ได้อยู่ในห้อง")
    return {"ok": True, "user_id": member_id, "role": body.role}


@router.delete("/courses/{course_id}/members/{member_id}")
async def remove_member(
    course_id: int, member_id: int, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """Take someone out of the room. Owner only; the owner cannot remove themselves here."""
    course = await _room_or_403(course_id, user)
    if member_id == int(course.get("created_by") or 0):
        raise HTTPException(status_code=400, detail="ผู้สร้างห้องออกจากห้องตัวเองไม่ได้ — เก็บถาวรห้องแทน")
    if await repo.member_role(course_id, member_id) is None:
        raise HTTPException(status_code=404, detail="คนนี้ไม่ได้อยู่ในห้อง")
    await repo.set_course_membership(course_id, member_id, False)
    return {"ok": True, "user_id": member_id, "removed": True}


# ---------------------------------------------------------------------------
# Reports (รายงานเนื้อหา)
# ---------------------------------------------------------------------------


@router.post("/reports", status_code=201)
async def create_report(body: ReportCreate, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """
    Flag a post, comment, person or document. One report per person per
    target; nothing is hidden until a moderator looks. The room's teacher sees
    reports about their own room, admins see everything.
    """
    uid = _uid(user)
    if body.target_type == "post":
        await _visible_post_or_404(body.target_id, user)   # you can only report what you can see
    try:
        created = await moderation.create_report(uid, body.target_type, body.target_id, body.reason, body.detail)
    except moderation.DuplicateReport as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except moderation.ReportError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "report_id": created["id"], "message": "ส่งรายงานแล้ว ผู้ดูแลจะตรวจสอบโดยเร็ว"}


@router.get("/reports/mine")
async def my_reports(
    target_type: Literal["post", "comment", "user", "document"] = "post",
    ids: str = Query(default="", max_length=2000, description="comma separated target ids"),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Which of these targets the caller already reported (to grey out the button)."""
    wanted = [int(x) for x in ids.split(",") if x.strip().isdigit()]
    reported = await moderation.reported_targets(_uid(user), target_type, wanted)
    return {"target_type": target_type, "reported": sorted(reported)}


@router.get("/courses/{course_id}/reports")
async def room_reports(
    course_id: int,
    status: Literal["open", "dismissed", "actioned", "all"] = "open",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Reports about content in this room, for the people who run it."""
    await _managed_room_or_403(course_id, user)
    return await moderation.list_reports(status=status, room_id=course_id, limit=limit, offset=offset)


@router.post("/courses/{course_id}/reports/{report_id}")
async def resolve_room_report(
    course_id: int, report_id: int, body: RoomReportResolve, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """
    The room owner settles a report in their room: dismiss it, hide the post,
    or remove the comment. Anything about people (suspending) stays with the
    admins. Every action is written to the audit log.
    """
    await _room_or_403(course_id, user)
    report = await moderation.get_report(report_id)
    if not report or int(report.get("room_id") or 0) != course_id:
        raise HTTPException(status_code=404, detail="ไม่พบรายงานนี้ในห้อง")
    if report["status"] != "open":
        raise HTTPException(status_code=400, detail="รายงานนี้ถูกจัดการไปแล้ว")
    uid = _uid(user)
    if body.action == "hide_post":
        if report["target_type"] != "post":
            raise HTTPException(status_code=400, detail="รายงานนี้ไม่ใช่โพสต์")
        await repo.soft_delete_post(int(report["target_id"]))
    elif body.action == "delete_comment":
        if report["target_type"] != "comment":
            raise HTTPException(status_code=400, detail="รายงานนี้ไม่ใช่ความคิดเห็น")
        comment = await repo.get_comment(int(report["target_id"]))
        if comment:
            await repo.delete_comment(int(comment["id"]), int(comment["post_id"]))
    await moderation.resolve_report(report_id, status=body.status, action=body.action, reviewer_id=uid, note=body.note)
    if body.status == "actioned":
        await moderation.resolve_sibling_reports(
            report["target_type"], int(report["target_id"]), status="actioned", action=body.action, reviewer_id=uid
        )
    await audit.log_action(
        uid, f"room.report.{body.action}", target_type=report["target_type"], target_id=report["target_id"],
        detail={"report_id": report_id, "room_id": course_id, "status": body.status, "note": body.note},
    )
    return {"ok": True, "report": await moderation.get_report(report_id)}


# ---------------------------------------------------------------------------
# Posts
# ---------------------------------------------------------------------------


@router.get("/posts")
async def list_posts(
    course_id: Optional[int] = None,
    type: Optional[str] = Query(default=None, pattern="^(summary|quiz|roadmap|question|material)$"),
    author_id: Optional[int] = None,
    q: Optional[str] = Query(default=None, max_length=200),
    saved: bool = False,
    saved_collection_id: Optional[int] = Query(default=None, gt=0),
    my_courses: bool = False,
    profile_visibility: bool = False,
    embed: Optional[str] = Query(default=None, description="comma separated: quiz,roadmap"),
    before_id: Optional[int] = None,
    limit: int = Query(default=20, ge=1, le=100),
    order: Literal["newest", "popular"] = "newest",
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    items = await repo.list_posts(
        _uid(user),
        viewer_is_admin=user.role == USER_ROLE_ADMIN,
        course_id=course_id,
        post_type=type,
        author_id=author_id,
        query=q,
        saved_only=saved,
        saved_collection_id=saved_collection_id,
        my_courses_only=my_courses,
        profile_visibility_only=profile_visibility,
        embed_types=[e.strip() for e in embed.split(",")] if embed else None,
        before_id=before_id,
        limit=limit,
        order=order,
    )
    next_cursor = items[-1]["id"] if len(items) >= limit else None
    return {"items": items, "next_before_id": next_cursor}


def _safe_filename(name: str) -> str:
    base = os.path.basename(name or "file")
    base = re.sub(r"[^\w.\-]+", "_", base, flags=re.UNICODE).strip("._") or "file"
    return base[:120]


async def _store_upload(file: UploadFile) -> Dict[str, Any]:
    original = _safe_filename(file.filename or "file")
    ext = os.path.splitext(original)[1].lower()
    if ext not in ALLOWED_UPLOAD_EXT:
        raise HTTPException(status_code=400, detail=f"File type {ext or '(none)'} is not allowed")
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    stored_name = f"{uuid.uuid4().hex}_{original}"
    path = os.path.join(UPLOAD_DIR, stored_name)
    limit = MAX_UPLOAD_MB * 1024 * 1024
    size = 0
    with open(path, "wb") as fh:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                fh.close()
                os.remove(path)
                raise HTTPException(status_code=413, detail=f"File larger than {MAX_UPLOAD_MB} MB")
            fh.write(chunk)
    return {"name": original, "path": path, "size": size, "mime": file.content_type}


@router.post("/posts", status_code=201)
async def create_post(
    type: str = Form(default="summary"),
    title: Optional[str] = Form(default=None),
    content: Optional[str] = Form(default=None),
    course_id: Optional[int] = Form(default=None),
    tags: Optional[str] = Form(default=None),
    visibility: Optional[str] = Form(default=None),
    embed_type: Optional[str] = Form(default=None),
    embed_id: Optional[str] = Form(default=None),
    file: Optional[UploadFile] = File(default=None),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    uid = _uid(user)
    post_type = (type or "summary").strip().lower()
    if post_type not in repo.POST_TYPES:
        raise HTTPException(status_code=400, detail="Invalid post type")
    if post_type == "material" and not _is_staff(user):
        raise HTTPException(status_code=403, detail="Only teachers can publish course materials")
    if course_id is not None and course_id > 0:
        # Only members, the room's creator, or staff may post in a room (PR #37).
        await _require_room_post_access(course_id, user)
    if course_id is not None and course_id <= 0:
        course_id = None
    post_visibility = _clean_visibility(visibility, has_room=course_id is not None)

    snapshot: Optional[Dict[str, Any]] = None
    embed_type = (embed_type or "").strip().lower() or None
    if embed_type:
        if not embed_id:
            raise HTTPException(status_code=400, detail="embed_id is required")
        try:
            if embed_type == "quiz":
                session = await QuizSession.get_for_owner(session_id=embed_id, owner_id=_owner(user))
                snapshot = _quiz_snapshot(session)
                post_type = "quiz"
                if not title:
                    title = session.topic
            elif embed_type == "roadmap":
                session = await RoadmapSession.get_for_owner(session_id=embed_id, owner_id=_owner(user))
                # A followed roadmap is somebody else's work: it stays private.
                if _roadmap_origin(session)[0] == "followed":
                    raise HTTPException(
                        status_code=403,
                        detail="Roadmap ที่เดินตามจากโพสต์ของคนอื่นแชร์ต่อไม่ได้ เปิดดูโพสต์ต้นทางแทน",
                    )
                # One post per roadmap; after sharing, the post is updated instead.
                embed_id = str(session.id)
                already = (await repo.roadmap_posts_for_author(uid, [embed_id])).get(embed_id)
                if already:
                    raise HTTPException(
                        status_code=409,
                        detail="Roadmap นี้แชร์ลงฟีดไปแล้ว",
                        headers={"X-Duplicate-Of": str(already)},
                    )
                snapshot = _roadmap_snapshot(session)
                post_type = "roadmap"
                if not title:
                    title = session.title
            else:
                raise HTTPException(status_code=400, detail="embed_type must be quiz or roadmap")
        except NotFoundError:
            raise HTTPException(status_code=404, detail="Session not found or not yours")

    text_body = (content or "").strip()
    heading = (title or "").strip()
    if not text_body and not snapshot and file is None:
        raise HTTPException(status_code=400, detail="โพสต์ต้องมีเนื้อหา ไฟล์แนบ หรือควิซ/Roadmap ที่ฝังไว้")
    # Reject one-character "aaa" posts outright – they exist only to farm points.
    if not snapshot and file is None and len(text_body) + len(heading) < MIN_POST_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"เขียนอย่างน้อย {MIN_POST_CHARS} ตัวอักษร เพื่อให้เพื่อนเข้าใจว่าโพสต์นี้เกี่ยวกับอะไร",
        )

    await _guard_spam(user, "post")
    content_hash = ratelimit.fingerprint(heading, text_body, embed_id or "")
    try:
        await ratelimit.check_duplicate_post(uid, content_hash)
    except ratelimit.DuplicateContent as exc:
        raise _duplicate(exc)

    attachment = await _store_upload(file) if file is not None and file.filename else None
    tag_list = [t for t in re.split(r"[,#\s]+", tags or "") if t]

    post_id = await repo.create_post(
        author_id=uid,
        post_type=post_type,
        title=title,
        content=content,
        course_id=course_id,
        tags=tag_list,
        embed_type=embed_type,
        embed_id=embed_id,
        embed_snapshot=snapshot,
        attachment=attachment,
        content_hash=content_hash,
        visibility=post_visibility,
    )

    # --- earn points for contributing ------------------------------------
    # A substantial lecture summary is worth more than a one-line question,
    # and both are capped per day so the feed cannot be farmed.
    bonus = 0
    substantial = bool(attachment) or bool(snapshot) or len((content or "").strip()) >= 100
    if post_type == "summary" and substantial:
        bonus = await points.grant_capped(
            uid, points.CREATOR_BONUS_SUMMARY, "creator_bonus",
            ref_type="post", ref_id=str(post_id), note="shared a summary",
        )
    elif substantial or (title or "").strip():
        bonus = await points.grant_capped(
            uid, points.POST_BONUS, "post_bonus",
            ref_type="post", ref_id=str(post_id), note=f"posted {post_type}",
        )

    post = await repo.get_post(post_id, uid)
    return {"post": post, "creator_bonus": bonus, "balance": await points.get_balance(uid)}


@router.get("/posts/{post_id}")
async def get_post(post_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    post = await repo.get_post(post_id, _uid(user), viewer_is_admin=user.role == USER_ROLE_ADMIN)
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    post["comments"] = await repo.list_comments(post_id)
    return post


@router.put("/posts/{post_id}")
async def edit_post(
    post_id: int, body: PostEditBody, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """
    Edit your own post (admins may edit any). Attachments and embedded
    quizzes/roadmaps are left untouched; only the text, tags and course move.
    """
    uid = _uid(user)
    post = await _visible_post_or_404(post_id, user)
    if int(post["author_id"]) != uid and user.role != USER_ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="แก้ไขได้เฉพาะโพสต์ของตัวเอง")
    if body.course_id is not None and body.course_id > 0 and not await repo.get_course(body.course_id):
        raise HTTPException(status_code=404, detail="ไม่พบรายวิชานี้")

    will_have_room = (
        (body.course_id or 0) > 0
        if body.course_id is not None
        else bool(post.get("course_id") or post.get("room_id"))
    )
    await repo.update_post(
        post_id,
        title=body.title,
        content=body.content,
        tags=[t for t in re.split(r"[,#\s]+", body.tags) if t] if body.tags is not None else None,
        course_id=body.course_id if (body.course_id or 0) > 0 else None,
        clear_course=body.course_id is not None and body.course_id <= 0,
        visibility=_clean_visibility(body.visibility, has_room=will_have_room) if body.visibility else None,
    )

    # Improving an existing post is worth a small, tightly capped reward.
    bonus = 0
    if int(post["author_id"]) == uid and points.EDIT_BONUS:
        improved = len((body.content or "").strip()) > len((post.get("content") or "").strip())
        if improved:
            bonus = await points.grant_capped(
                uid, points.EDIT_BONUS, "edit_bonus",
                ref_type="post", ref_id=str(post_id), note="improved a post",
            )

    return {
        "post": await repo.get_post(post_id, uid),
        "edit_bonus": bonus,
        "balance": await points.get_balance(uid),
    }


@router.delete("/posts/{post_id}")
async def delete_post(post_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    post = await _visible_post_or_404(post_id, user)
    if int(post["author_id"]) != _uid(user) and user.role != USER_ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="You can only delete your own posts")
    await repo.soft_delete_post(post_id)
    return {"ok": True}


@router.get("/posts/{post_id}/attachment")
async def download_attachment(post_id: int, user: User = Depends(get_current_user)):
    post = await _visible_post_or_404(post_id, user)
    path = post.get("attachment_path")
    if not path or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Attachment not found")
    return FileResponse(
        path,
        filename=post.get("attachment_name") or os.path.basename(path),
        media_type=post.get("attachment_mime") or "application/octet-stream",
    )


@router.post("/posts/{post_id}/reactions")
async def react(post_id: int, body: ReactionBody, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    uid = _uid(user)
    post = await _visible_post_or_404(post_id, user)
    active = await repo.toggle_reaction(post_id, uid, body.kind)
    author_id = int(post["author_id"])
    if active and author_id != uid:
        label = "ถูกใจ" if body.kind == "like" else "บอกว่าโพสต์นี้มีประโยชน์"
        await inbox.add_notification(
            author_id, body.kind, f"{_display(user)} {label} โพสต์ของคุณ", post_id=post_id, actor_id=uid
        )
        # The author earns for the attention their post gets. Each reactor can
        # only pay out once per post, and there is a daily ceiling per kind.
        bonus_kind = "like_bonus" if body.kind == "like" else "helpful_bonus"
        bonus_amount = points.LIKE_BONUS if body.kind == "like" else points.HELPFUL_BONUS
        if bonus_amount and not await repo.has_actor_bonus(bonus_kind, post_id, uid):
            await points.grant_capped(
                author_id, bonus_amount, bonus_kind,
                ref_type="post", ref_id=str(post_id), note=repo.actor_note(bonus_kind, uid),
            )
    fresh = await repo.get_post(post_id, uid)
    return {"active": active, "counts": fresh["counts"] if fresh else {}, "viewer": fresh["viewer"] if fresh else {}}


def _mark_deletable(
    comments: List[Dict[str, Any]], user: User, post: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """
    Flag the comments this viewer is allowed to remove.

    Three people can: whoever wrote it, whoever owns the post (moderating their
    own thread, as on any social feed), and an admin.
    """
    uid = _uid(user)
    owns_post = int(post.get("author_id") or 0) == uid
    is_admin = user.role == USER_ROLE_ADMIN
    for c in comments:
        c["can_delete"] = bool(int(c.get("author_id") or 0) == uid or owns_post or is_admin)
    return comments


@router.get("/posts/{post_id}/comments")
async def list_comments(post_id: int, user: User = Depends(get_current_user)) -> List[Dict[str, Any]]:
    post = await _visible_post_or_404(post_id, user)
    return _mark_deletable(await repo.list_comments(post_id), user, post)


@router.post("/posts/{post_id}/comments", status_code=201)
async def add_comment(post_id: int, body: CommentBody, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    uid = _uid(user)
    post = await _visible_post_or_404(post_id, user)
    parent = None
    if body.parent_id is not None:
        parent = await repo.get_comment(body.parent_id)
        if not parent or int(parent["post_id"]) != post_id:
            raise HTTPException(status_code=404, detail="ไม่พบความคิดเห็นที่ต้องการตอบกลับ")
        if parent.get("parent_id") is not None:
            raise HTTPException(status_code=400, detail="ตอบกลับได้เฉพาะความคิดเห็นหลัก")
    await _guard_spam(user, "comment")
    await repo.add_comment(post_id, uid, body.content, body.parent_id)
    notification_user_id = int(parent["author_id"]) if parent else int(post["author_id"])
    await inbox.add_notification(
        notification_user_id, "comment",
        f"{_display(user)} {'ตอบกลับความคิดเห็นของคุณ' if parent else 'แสดงความคิดเห็นในโพสต์ของคุณ'}",
        post_id=post_id, actor_id=uid,
    )
    return {"comments": _mark_deletable(await repo.list_comments(post_id), user, post)}


@router.delete("/posts/{post_id}/comments/{comment_id}")
async def delete_comment(
    post_id: int, comment_id: int, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """Remove a comment. Unlike a post, this really deletes the row."""
    post = await _visible_post_or_404(post_id, user)
    comment = await repo.get_comment(comment_id)
    if not comment or int(comment["post_id"]) != post_id:
        raise HTTPException(status_code=404, detail="ไม่พบความคิดเห็นนี้")

    uid = _uid(user)
    allowed = (
        int(comment["author_id"]) == uid
        or int(post.get("author_id") or 0) == uid
        or user.role == USER_ROLE_ADMIN
    )
    if not allowed:
        raise HTTPException(
            status_code=403, detail="ลบได้เฉพาะความคิดเห็นของตัวเอง หรือในโพสต์ของคุณเอง"
        )

    await repo.delete_comment(comment_id, post_id)
    return {
        "ok": True,
        "deleted": comment_id,
        "comments": _mark_deletable(await repo.list_comments(post_id), user, post),
    }


@router.get("/saved-collections")
async def list_saved_collections(user: User = Depends(get_current_user)) -> Dict[str, Any]:
    return {"items": await repo.list_saved_collections(_uid(user))}


@router.post("/saved-collections", status_code=201)
async def create_saved_collection(
    body: SavedCollectionCreate, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    from sqlalchemy.exc import IntegrityError

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="กรุณาระบุชื่อคลัง")
    try:
        collection = await repo.create_saved_collection(_uid(user), name)
    except IntegrityError:
        raise HTTPException(status_code=409, detail="มีคลังชื่อนี้อยู่แล้ว")
    return collection


@router.post("/saved-collections/{collection_id}/posts/{post_id}")
async def add_post_to_saved_collection(
    collection_id: int, post_id: int, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    added = await repo.add_saved_post_to_collection(collection_id, post_id, _uid(user))
    if not added:
        raise HTTPException(status_code=404, detail="ไม่พบคลังหรือโพสต์ที่บันทึกไว้")
    return {"ok": True}


@router.delete("/saved-collections/{collection_id}/posts/{post_id}")
async def remove_post_from_saved_collection(
    collection_id: int, post_id: int, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    removed = await repo.remove_saved_post_from_collection(collection_id, post_id, _uid(user))
    if not removed:
        raise HTTPException(status_code=404, detail="ไม่พบโพสต์ในคลังนี้")
    return {"ok": True}


@router.post("/posts/{post_id}/save")
async def toggle_save(post_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    await _visible_post_or_404(post_id, user)
    saved = await repo.toggle_saved(post_id, _uid(user))
    return {"saved": saved}


@router.post("/posts/{post_id}/share")
async def reshare(post_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    uid = _uid(user)
    post = await _visible_post_or_404(post_id, user)
    author_id = int(post["author_id"])

    # One share per person per post. The insert itself decides: a second call
    # changes nothing, so the count, the bonus and the notification cannot be
    # inflated by sharing your own post or by sharing again after the daily
    # point cap was reached.
    first_share = await repo.record_share(post_id, uid)
    if not first_share:
        fresh = await repo.get_post(post_id, uid)
        return {
            "ok": True,
            "counted": False,
            "already_shared": True,
            "counts": fresh["counts"] if fresh else {},
            "message": "คุณแชร์โพสต์นี้ไปแล้ว",
        }

    await repo.bump_counter(post_id, "share_count", 1)
    if author_id != uid and points.SHARE_BONUS:
        await points.grant_capped(
            author_id, points.SHARE_BONUS, "share_bonus",
            ref_type="post", ref_id=str(post_id), note=repo.actor_note("share_bonus", uid),
        )
    await inbox.add_notification(
        author_id, "share", f"{_display(user)} แชร์โพสต์ของคุณ", post_id=post_id, actor_id=uid
    )
    fresh = await repo.get_post(post_id, uid)
    return {
        "ok": True,
        "counted": True,
        "already_shared": False,
        "counts": fresh["counts"] if fresh else {},
    }


# ---------------------------------------------------------------------------
# Interactive quiz cards
# ---------------------------------------------------------------------------


def _quiz_snapshot(session: QuizSession) -> Dict[str, Any]:
    """
    What a quiz post keeps of the quiz: its multiple-choice questions.

    The feed plays and grades only multiple choice (the answer is one option's
    text), so fill-in-the-blank and matching questions - made in the AI Quiz
    app - stay out of it.
    """
    questions = [q for q in session.questions or [] if (q.get("type") or "mcq") == "mcq"]
    if not questions:
        raise HTTPException(
            status_code=400,
            detail="แบบทดสอบนี้มีแต่ข้อเติมคำ/จับคู่ ซึ่งยังแชร์ลงฟีดไม่ได้ (ฟีดเล่นได้เฉพาะข้อปรนัย)",
        )
    return {
        "topic": session.topic,
        "language": session.language,
        "question_count": len(questions),
        "questions": questions,
    }


def _quiz_questions(post: Dict[str, Any]) -> List[Dict[str, Any]]:
    if post.get("embed_type") != "quiz" or not post.get("embed_snapshot"):
        raise HTTPException(status_code=400, detail="This post has no quiz")
    return list(post["embed_snapshot"].get("questions") or [])


@router.post("/posts/{post_id}/quiz/start")
async def quiz_start(post_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    uid = _uid(user)
    post = await _visible_post_or_404(post_id, user)
    questions = _quiz_questions(post)
    is_author = int(post["author_id"]) == uid
    plays = await repo.count_plays(post_id, uid)
    public = await repo.get_post(post_id, uid)
    imported = bool(public and public["viewer"]["imported"])
    if not is_author and not user.is_points_exempt and plays["total"] >= 1 and not imported:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="คุณใช้สิทธิ์เล่นฟรี 1 ครั้งของควิซชุดนี้แล้ว นำเข้าคลังส่วนตัว (1 แต้ม) เพื่อซ้อมซ้ำได้ไม่จำกัด",
            headers={"X-Points-Required": str(points.COSTS["quiz_import"]), "X-Points-Kind": "quiz_import"},
        )
    play_id = await repo.create_play(post_id, uid, len(questions))
    return {
        "play_id": play_id,
        "free": True,
        "questions": [
            {
                "id": q.get("id"),
                "question": q.get("question"),
                "options": [o.get("text") if isinstance(o, dict) else o for o in (q.get("options") or [])],
            }
            for q in questions
        ],
    }


@router.post("/posts/{post_id}/quiz/submit")
async def quiz_submit(post_id: int, body: QuizSubmitBody, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    uid = _uid(user)
    post = await _visible_post_or_404(post_id, user)
    questions = _quiz_questions(post)
    play = await repo.get_play(body.play_id)
    if not play or int(play["user_id"]) != uid or int(play["post_id"]) != post_id:
        raise HTTPException(status_code=404, detail="Play not found")
    if play.get("completed"):
        raise HTTPException(status_code=409, detail="This play was already submitted")

    results = []
    score = 0
    for q in questions:
        qid = str(q.get("id"))
        given = (body.answers.get(qid) or "").strip()
        correct_answer = (q.get("correct_answer") or "").strip()
        is_correct = bool(given) and given == correct_answer
        if is_correct:
            score += 1
        results.append(
            {
                "id": q.get("id"),
                "your_answer": given or None,
                "correct": is_correct,
                "correct_answer": correct_answer,
                "explanation": q.get("explanation"),
            }
        )

    author_id = int(post["author_id"])
    cashback_paid = False
    if (
        author_id != uid
        and points.CASHBACK_PER_PLAY
        and int(post.get("cashback_earned") or 0) < points.CASHBACK_MAX_PER_POST
        and not await repo.has_completed_before(post_id, uid, body.play_id)
    ):
        await points.grant(
            author_id, points.CASHBACK_PER_PLAY, "cashback",
            ref_type="post", ref_id=str(post_id), note=f"{_display(user)} finished your quiz",
        )
        await repo.bump_counter(post_id, "cashback_earned", points.CASHBACK_PER_PLAY)
        await inbox.add_notification(
            author_id, "cashback",
            f"{_display(user)} ทำควิซของคุณจนจบ คุณได้รับแต้มคืน +{points.CASHBACK_PER_PLAY}",
            post_id=post_id, actor_id=uid,
        )
        cashback_paid = True

    await repo.complete_play(body.play_id, score, len(questions), cashback_paid)
    return {"score": score, "total": len(questions), "results": results, "cashback_paid": cashback_paid}


@router.post("/posts/{post_id}/quiz/import")
async def quiz_import(post_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    uid = _uid(user)
    post = await _visible_post_or_404(post_id, user)
    questions = _quiz_questions(post)
    if int(post["author_id"]) == uid:
        raise HTTPException(status_code=400, detail="This quiz is already in your library")
    public = await repo.get_post(post_id, uid)
    if public and public["viewer"]["imported"]:
        raise HTTPException(status_code=409, detail="You already imported this quiz")

    try:
        charge = await points.charge(user, "quiz_import", ref_type="post", ref_id=str(post_id))
    except points.InsufficientPoints as exc:
        raise _insufficient(exc)

    snapshot = post["embed_snapshot"]
    try:
        session = QuizSession(
            owner_id=_owner(user),
            topic=snapshot.get("topic") or post.get("title") or "Imported quiz",
            language=snapshot.get("language") or "th",
            question_count=len(questions),
            questions=questions,
            prompt_hash=f"import:{post_id}",
        )
        await session.save()
    except Exception as exc:
        await points.refund(charge, "quiz import failed")
        raise HTTPException(status_code=500, detail=f"Could not import quiz: {exc}")

    await inbox.add_notification(
        int(post["author_id"]), "import", f"{_display(user)} นำควิซของคุณเข้าคลังส่วนตัว", post_id=post_id, actor_id=uid
    )
    return {"session_id": session.id, "charged": charge.amount, "balance": await points.get_balance(uid)}


# ---------------------------------------------------------------------------
# Roadmap cards
# ---------------------------------------------------------------------------


@router.post("/posts/{post_id}/roadmap/follow")
async def roadmap_follow(post_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    uid = _uid(user)
    post = await _visible_post_or_404(post_id, user)
    if post.get("embed_type") != "roadmap" or not post.get("embed_snapshot"):
        raise HTTPException(status_code=400, detail="This post has no roadmap")
    snapshot = post["embed_snapshot"]

    marker = f"follow:{post_id}"
    existing = [s for s in await RoadmapSession.list_for_owner(_owner(user), limit=200) if s.prompt_hash == marker]
    if existing:
        session = existing[0]
        created = False
    else:
        session = RoadmapSession(
            owner_id=_owner(user),
            title=snapshot.get("title") or post.get("title") or "Roadmap",
            description=snapshot.get("description") or "",
            language="th",
            node_count=len(snapshot.get("nodes") or []),
            nodes=snapshot.get("nodes") or [],
            edges=snapshot.get("edges") or [],
            prompt_hash=marker,
            grounding=snapshot.get("grounding") or None,
            settings={"scope": "auto", "web": (snapshot.get("grounding") or {}).get("web_mode") or "auto"},
        )
        await session.save()
        created = True
        await repo.bump_counter(post_id, "roadmap_follow_count", 1)
        if int(post["author_id"]) != uid:
            await inbox.add_notification(
                int(post["author_id"]), "follow", f"{_display(user)} เริ่มเดินตาม Roadmap ของคุณ", post_id=post_id, actor_id=uid
            )
    await repo.save_item(post_id, uid)
    return {"session_id": session.id, "created": created, "charged": 0}


# ---------------------------------------------------------------------------
# "Roadmap ของฉัน" - what the roadmap app lists, opens and deletes
# ---------------------------------------------------------------------------


def _roadmap_origin(session: RoadmapSession) -> tuple[str, Optional[int]]:
    """``("followed", source post id)`` for a copy made by Follow, else ``("own", None)``."""
    marker = session.prompt_hash or ""
    if marker.startswith("follow:"):
        try:
            return "followed", int(marker.split(":", 1)[1])
        except ValueError:
            return "followed", None
    return "own", None


def _roadmap_snapshot(session: RoadmapSession) -> Dict[str, Any]:
    """What a post stores of a roadmap: everything readers may see, nothing private."""
    from siet_community import roadmap_plan

    grounding_info = session.grounding or {}
    return {
        "title": session.title,
        "description": session.description,
        "nodes": roadmap_plan.public_nodes(session.nodes or []),
        "edges": session.edges,
        "grounding": {
            key: grounding_info[key]
            for key in ("library", "web", "label", "web_mode", "web_sources")
            if key in grounding_info
        },
    }


def _iso_or_none(value: Any) -> Optional[str]:
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value else None)


def _roadmap_summary(session: RoadmapSession, shared: Dict[str, int]) -> Dict[str, Any]:
    origin, source_post_id = _roadmap_origin(session)
    return {
        "id": str(session.id),
        "title": session.title,
        "description": session.description,
        "node_count": len(session.nodes or []),
        "origin": origin,
        "source_post_id": source_post_id,
        "shared_post_id": shared.get(str(session.id)),
        "course_id": (session.settings or {}).get("course_id"),
        "grounding": session.grounding,
        "created_at": _iso_or_none(session.created_at),
        "updated_at": _iso_or_none(session.updated_at),
    }


async def _my_roadmap_or_404(session_id: str, user: User) -> RoadmapSession:
    try:
        return await RoadmapSession.get_for_owner(session_id=session_id, owner_id=_owner(user))
    except (NotFoundError, InvalidInputError):
        raise HTTPException(status_code=404, detail="ไม่พบ Roadmap นี้ หรือไม่ใช่ของคุณ")
    except Exception:
        # A malformed id fails inside the database driver; to the caller that
        # is the same thing as "no such roadmap".
        raise HTTPException(status_code=404, detail="ไม่พบ Roadmap นี้ หรือไม่ใช่ของคุณ")


@router.get("/roadmaps/mine")
async def my_roadmaps(
    limit: int = Query(default=100, ge=1, le=200),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Every roadmap the caller generated or followed, newest first."""
    sessions = await RoadmapSession.list_for_owner(_owner(user), limit=limit)
    shared = await repo.roadmap_posts_for_author(_uid(user), [str(s.id) for s in sessions])
    return {"items": [_roadmap_summary(s, shared) for s in sessions]}


@router.get("/roadmaps/mine/{session_id}")
async def my_roadmap(session_id: str, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    session = await _my_roadmap_or_404(session_id, user)
    shared = await repo.roadmap_posts_for_author(_uid(user), [str(session.id)])
    return await _roadmap_detail(session, shared)


async def _roadmap_detail(session: RoadmapSession, shared: Dict[str, int]) -> Dict[str, Any]:
    from siet_community import roadmap_edit, roadmap_plan

    # The post keeps its own copy; after an expansion it lags behind until the
    # author pushes the new version.
    outdated = False
    post_id = shared.get(str(session.id))
    if post_id:
        post = await repo.get_post_raw(post_id)
        copy = ((post or {}).get("embed_snapshot") or {}).get("nodes") or []
        outdated = roadmap_plan.graph_fingerprint(copy) != roadmap_plan.graph_fingerprint(session.nodes or [])
    node_chats: Dict[str, List[Dict[str, Any]]] = {}
    if str(session.owner_id).isdigit():
        node_chats = await repo.list_roadmap_node_messages(int(session.owner_id), str(session.id or ""))
    return {
        **_roadmap_summary(session, shared),
        "nodes": session.nodes or [],
        "edges": session.edges or [],
        "settings": session.settings,
        "post_outdated": outdated,
        "can_undo": await roadmap_edit.can_undo(session),
        "node_chats": node_chats,
    }


class RoadmapExpandBody(BaseModel):
    node_id: str = Field(..., min_length=1, max_length=64)
    # Optional override: True searches the web for references & facts on the new
    # sub-nodes even if the roadmap was originally created with web="off".
    include_web: Optional[bool] = None


class RoadmapReferencesBody(BaseModel):
    node_id: str = Field(..., min_length=1, max_length=64)
    include_web: bool = True
    enrich_description: bool = True


class RoadmapAskBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    node_id: Optional[str] = Field(default=None, max_length=64)
    web: Literal["auto", "always", "off"] = "auto"
    history: List[Dict[str, str]] = Field(default_factory=list, max_length=12)


class RoadmapAskRememberBody(BaseModel):
    """Save one helpful AI answer (from a roadmap node) into the user's personal memory."""

    node_id: Optional[str] = Field(default=None, max_length=64)
    question: str = Field(..., min_length=1, max_length=2000)
    answer: str = Field(..., min_length=20, max_length=30000)
    target: Literal["personal", "shared"] = "personal"


class RoadmapEditBody(BaseModel):
    instruction: str = Field(..., min_length=1, max_length=500)


async def _expansion_scope(user: User, session: RoadmapSession) -> tuple[List[str], Optional[List[str]]]:
    """
    The knowledge an expansion may read: the scope saved with the roadmap, as
    long as the user may still read it - otherwise their own "auto" scope.
    """
    saved = session.settings or {}
    try:
        body = StudyRoadmapBody(
            description="-",
            scope=saved.get("scope") or "auto",
            course_id=saved.get("course_id"),
            document_ids=saved.get("document_ids") or [],
            notebook_ids=saved.get("notebook_ids") or [],
            source_ids=saved.get("source_ids") or [],
            course_ids=saved.get("course_ids") or [],
            include_personal=bool(saved.get("include_personal")),
        )
        notebook_ids, source_ids, _label = await _study_scope(user, body)
        return notebook_ids, source_ids
    except Exception as exc:
        # A deleted document, a room the user left, settings from an older
        # version: fall back rather than refuse to expand.
        logger.info(f"roadmap expand: saved scope unusable for {session.id} ({exc}); using auto")
        notebook_ids, _label, _fallback = await _resolve_scope(user, "auto", None, [])
        return notebook_ids, None


@router.post("/roadmaps/mine/{session_id}/expand")
async def expand_my_roadmap(
    session_id: str, body: RoadmapExpandBody, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """Break one node into sub-nodes - as many as the model finds it needs (charged per expansion)."""
    from siet_community import roadmap_plan

    uid = _uid(user)
    session = await _my_roadmap_or_404(session_id, user)
    blocked = roadmap_plan.expansion_block(session.nodes or [], body.node_id)
    if blocked:
        raise HTTPException(status_code=400, detail=blocked)
    notebook_ids, source_ids = await _expansion_scope(user, session)
    try:
        charge = await points.charge(user, "roadmap_expand", ref_type="roadmap_session", ref_id=str(session.id))
    except points.InsufficientPoints as exc:
        raise _insufficient(exc)

    saved_web = (session.settings or {}).get("web") or "auto"
    if body.include_web is True:
        effective_web = "always" if saved_web == "always" else "auto"
    elif body.include_web is False:
        effective_web = "off"
    else:
        effective_web = saved_web

    try:
        with usage.track_request() as req_usage:
            added = await roadmap_plan.expand_node(
                session=session,
                node_id=body.node_id,
                notebook_ids=notebook_ids,
                source_ids=source_ids,
                web_mode=effective_web,
                files_only=_files_only(session.settings or {}),
            )
    except (InvalidInputError, ConfigurationError) as exc:
        await points.refund(charge, "roadmap expansion failed")
        raise HTTPException(status_code=400, detail=str(exc))
    except ExternalServiceError as exc:
        await points.refund(charge, "roadmap expansion failed")
        raise HTTPException(status_code=502, detail=str(exc))
    except (throttle.ProviderBusy, RateLimitError):
        await points.refund(charge, "roadmap expansion failed")
        raise
    except Exception as exc:
        await points.refund(charge, "roadmap expansion failed")
        raise _internal_error(exc, "roadmap expansion failed")

    await usage.record_user_question_tokens(
        user_id=uid,
        feature="roadmap_expand",
        question=f"expand:{body.node_id}",
        req_usage=req_usage,
        session_id=str(session.id or ""),
        node_id=body.node_id,
        points_charged=charge.amount if charge and charge.charged else 0,
        cached=False,
    )
    shared = await repo.roadmap_posts_for_author(uid, [str(session.id)])
    # A roadmap that is already in the feed shows the new sub-nodes right away:
    # readers follow the plan as it grows, no "update the post" step needed.
    synced_post_id = shared.get(str(session.id))
    if synced_post_id:
        await repo.update_post_snapshot(int(synced_post_id), _roadmap_snapshot(session))
    return {
        **await _roadmap_detail(session, shared),
        "added": [node["id"] for node in added],
        "synced_post_id": synced_post_id,
        "charged": charge.amount,
        "balance": await points.get_balance(uid),
        "usage": req_usage,
    }


@router.post("/roadmaps/mine/{session_id}/references")
async def find_node_references(
    session_id: str, body: RoadmapReferencesBody, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """Find and attach additional library + web reference sources for one node (free)."""
    from siet_community import roadmap_plan

    uid = _uid(user)
    session = await _my_roadmap_or_404(session_id, user)
    notebook_ids, source_ids = await _expansion_scope(user, session)
    try:
        with usage.track_request() as req_usage:
            enriched = await roadmap_plan.enrich_node_references(
                session=session,
                node_id=body.node_id,
                notebook_ids=notebook_ids,
                source_ids=source_ids,
                include_web=body.include_web,
                enrich_description=body.enrich_description,
                files_only=_files_only(session.settings or {}),
            )
    except (InvalidInputError, ConfigurationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except ExternalServiceError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    except (throttle.ProviderBusy, RateLimitError):
        raise
    except Exception as exc:
        raise _internal_error(exc, "roadmap reference lookup failed")

    await usage.record_user_question_tokens(
        user_id=uid,
        feature="roadmap_ref",
        question=f"references:{body.node_id}",
        req_usage=req_usage,
        session_id=str(session.id or ""),
        node_id=body.node_id,
        points_charged=0,
        cached=False,
    )
    shared, synced_post_id = await _sync_roadmap_post(uid, session)
    return {
        **await _roadmap_detail(session, shared),
        "added_sources": enriched["added_sources"],
        "web_available": enriched["web_available"],
        "web_used": enriched["web_used"],
        "synced_post_id": synced_post_id,
        "usage": req_usage,
    }


@router.post("/roadmaps/mine/{session_id}/ask")
async def ask_my_roadmap(
    session_id: str, body: RoadmapAskBody, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """Ask AI directly about a specific node (or whole roadmap) grounded in its sources."""
    from siet_community import roadmap_plan

    uid = _uid(user)
    session = await _my_roadmap_or_404(session_id, user)
    notebook_ids, source_ids = await _expansion_scope(user, session)
    try:
        charge = await points.charge(user, "rag_question", ref_type="roadmap_ask", ref_id=str(session.id))
    except points.InsufficientPoints as exc:
        raise _insufficient(exc)

    try:
        with usage.track_request() as req_usage:
            result = await roadmap_plan.ask_node(
                session=session,
                owner_id=_owner(user),
                question=body.question,
                node_id=body.node_id,
                notebook_ids=notebook_ids,
                source_ids=source_ids,
                web_mode=body.web,
                history=body.history,
                personal_notebook_id=str(getattr(user, "library_notebook_id", "") or "") or None,
            )
    except (InvalidInputError, ConfigurationError) as exc:
        await points.refund(charge, "roadmap ask failed")
        raise HTTPException(status_code=400, detail=str(exc))
    except ExternalServiceError as exc:
        await points.refund(charge, "roadmap ask failed")
        raise HTTPException(status_code=502, detail=str(exc))
    except (throttle.ProviderBusy, RateLimitError):
        await points.refund(charge, "roadmap ask failed")
        raise
    except Exception as exc:
        await points.refund(charge, "roadmap ask failed")
        raise _internal_error(exc, "roadmap ask failed")

    # Charge the ask point on every successful answer (including verified cache hits).
    charged_amount = charge.amount if charge and charge.charged else 0

    await usage.record_user_question_tokens(
        user_id=uid,
        feature="roadmap_ask",
        question=body.question,
        req_usage=req_usage,
        session_id=str(session.id or ""),
        node_id=result.get("node_id"),
        points_charged=charged_amount,
        cached=bool(result.get("cached")),
        cache_match=result.get("cache_match"),
    )
    await repo.save_roadmap_node_exchange(
        user_id=uid,
        session_id=str(session.id or ""),
        node_id=result.get("node_id"),
        question=body.question,
        answer=result["answer"],
        meta={
            "citations": result.get("citations") or [],
            "web_sources": result.get("web_sources") or [],
            "cached": bool(result.get("cached")),
            "charged": charged_amount,
            "usage": req_usage,
        },
    )

    return {
        "answer": result["answer"],
        "citations": result.get("citations") or [],
        "web_sources": result.get("web_sources") or [],
        "web_used": bool(result.get("web_used")),
        "coverage": result.get("coverage") or "full",
        "cached": bool(result.get("cached")),
        "cache_match": result.get("cache_match"),
        "node_id": result.get("node_id"),
        "node_label": result.get("node_label"),
        "charged": charged_amount,
        "balance": await points.get_balance(uid),
        "usage": req_usage,
    }


@router.post("/roadmaps/mine/{session_id}/ask/remember")
async def remember_roadmap_answer(
    session_id: str, body: RoadmapAskRememberBody, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """
    Save an AI answer from a roadmap Q&A into the user's own personal knowledge
    notebook (with embedding) so THAT user's future questions in KMITL RAG AI or
    AI Roadmap can retrieve and reuse it in context.
    """
    from siet_platform import knowledge_memory

    session = await _my_roadmap_or_404(session_id, user)
    nodes = list(session.nodes or [])
    target_node = next((n for n in nodes if str(n.get("id")) == str(body.node_id)), None) if body.node_id else None
    label = str(target_node.get("label") or "") if target_node else str(session.title or "Roadmap")

    if body.target == "shared":
        notebook_ids, source_ids = await _expansion_scope(user, session)
        allow_personal = False
    else:
        personal_nb = await library.ensure_personal_notebook(user)
        notebook_ids, source_ids = [personal_nb], None
        allow_personal = True

    saved = await knowledge_memory.remember_knowledge(
        title=f"{label}: {body.question[:80]}",
        content=f"# {session.title} — {label}\n\n**คำถาม:** {body.question}\n\n{body.answer}",
        notebook_ids=notebook_ids,
        source_ids=source_ids,
        kind="user_saved_answer",
        allow_personal=allow_personal,
        personal_notebook_id=str(getattr(user, "library_notebook_id", "") or "") or None,
    )
    if not saved.get("stored"):
        raise HTTPException(status_code=400, detail="ไม่สามารถบันทึกคำตอบลงคลังความรู้ได้")
    return {
        "stored": True,
        "note_ids": saved.get("note_ids", []),
        "target": body.target,
    }


async def _sync_roadmap_post(uid: int, session: RoadmapSession) -> tuple[Dict[str, int], Optional[int]]:
    """A roadmap already in the feed shows its new version right away (as expansion does)."""
    shared = await repo.roadmap_posts_for_author(uid, [str(session.id)])
    synced_post_id = shared.get(str(session.id))
    if synced_post_id:
        await repo.update_post_snapshot(int(synced_post_id), _roadmap_snapshot(session))
    return shared, synced_post_id


@router.post("/roadmaps/mine/{session_id}/edit")
async def edit_my_roadmap(
    session_id: str, body: RoadmapEditBody, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """Change the roadmap as the typed instruction asks ("สั่งแก้ด้วย AI"); one undo is kept."""
    from siet_community import roadmap_edit

    uid = _uid(user)
    session = await _my_roadmap_or_404(session_id, user)
    notebook_ids, source_ids = await _expansion_scope(user, session)
    try:
        charge = await points.charge(user, "roadmap_edit", ref_type="roadmap_session", ref_id=str(session.id))
    except points.InsufficientPoints as exc:
        raise _insufficient(exc)

    try:
        with usage.track_request() as req_usage:
            changes = await roadmap_edit.edit_roadmap(
                session=session,
                instruction=body.instruction,
                notebook_ids=notebook_ids,
                source_ids=source_ids,
                web_mode=(session.settings or {}).get("web") or "auto",
                files_only=_files_only(session.settings or {}),
            )
    except (InvalidInputError, ConfigurationError) as exc:
        await points.refund(charge, "roadmap edit failed")
        raise HTTPException(status_code=400, detail=str(exc))
    except ExternalServiceError as exc:
        await points.refund(charge, "roadmap edit failed")
        raise HTTPException(status_code=502, detail=str(exc))
    except (throttle.ProviderBusy, RateLimitError):
        await points.refund(charge, "roadmap edit failed")
        raise
    except Exception as exc:
        await points.refund(charge, "roadmap edit failed")
        raise _internal_error(exc, "roadmap edit failed")

    await usage.record_user_question_tokens(
        user_id=uid,
        feature="roadmap_edit",
        question=body.instruction,
        req_usage=req_usage,
        session_id=str(session.id or ""),
        points_charged=charge.amount if charge and charge.charged else 0,
        cached=False,
    )
    shared, synced_post_id = await _sync_roadmap_post(uid, session)
    return {
        **await _roadmap_detail(session, shared),
        "changes": {key: changes[key] for key in ("added", "removed", "updated")},
        "summary": changes.get("summary") or "",
        "synced_post_id": synced_post_id,
        "charged": charge.amount,
        "balance": await points.get_balance(uid),
        "usage": req_usage,
    }


@router.post("/roadmaps/mine/{session_id}/edit/undo")
async def undo_my_roadmap_edit(session_id: str, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """Put back the version before the last AI edit (free; only while nothing changed since)."""
    from siet_community import roadmap_edit

    uid = _uid(user)
    session = await _my_roadmap_or_404(session_id, user)
    try:
        await roadmap_edit.undo_edit(session)
    except InvalidInputError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    shared, synced_post_id = await _sync_roadmap_post(uid, session)
    return {**await _roadmap_detail(session, shared), "synced_post_id": synced_post_id}


@router.delete("/roadmaps/mine/{session_id}")
async def delete_my_roadmap(session_id: str, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """Delete the roadmap. A post made from it keeps its own copy and stays."""
    session = await _my_roadmap_or_404(session_id, user)
    await session.delete_for_owner(_owner(user))
    return {"ok": True}


@router.post("/posts/{post_id}/roadmap/sync")
async def sync_roadmap_post(post_id: int, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """
    Replace the post's copy of a roadmap with the author's current version.
    Expansions sync the post by themselves; this is for anything else.
    """
    uid = _uid(user)
    post = await _visible_post_or_404(post_id, user)
    if int(post["author_id"]) != uid:
        raise HTTPException(status_code=403, detail="อัปเดตได้เฉพาะโพสต์ของตัวเอง")
    if post.get("embed_type") != "roadmap" or not post.get("embed_id"):
        raise HTTPException(status_code=400, detail="โพสต์นี้ไม่มี Roadmap")
    try:
        session = await RoadmapSession.get_for_owner(session_id=post["embed_id"], owner_id=_owner(user))
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Roadmap ต้นฉบับถูกลบไปแล้ว จึงอัปเดตโพสต์ไม่ได้")
    await repo.update_post_snapshot(post_id, _roadmap_snapshot(session))
    return {"post": await repo.get_post(post_id, uid)}


# ---------------------------------------------------------------------------
# Widgets: leaderboard / popular / notifications / search / materials
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Teacher console
#
# Everything a teacher owns, gathered in one place: the rooms they opened, the
# course material sitting in those rooms, and how students are doing on the
# quizzes posted there. Students never see these routes.
# ---------------------------------------------------------------------------


@router.get("/teacher/overview")
async def teacher_overview(user: User = Depends(get_current_user)) -> Dict[str, Any]:
    if not _is_staff(user):
        raise HTTPException(status_code=403, detail="ส่วนนี้สำหรับอาจารย์และผู้ดูแลระบบเท่านั้น")
    uid = _uid(user)
    courses = await repo.courses_owned_by(uid)
    rooms = [c for c in courses if c.get("kind") != repo.KIND_CLUB]
    return {
        "courses": courses,
        "totals": {
            "courses": len(rooms),
            "members": sum(int(c["member_count"]) for c in rooms),
            "posts": sum(int(c["post_count"]) for c in rooms),
            "documents": sum(int(c["document_count"]) for c in rooms),
        },
    }


@router.get("/teacher/quiz-results")
async def teacher_quiz_results(
    course_id: Optional[int] = None,
    limit: int = Query(default=100, ge=1, le=300),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    if not _is_staff(user):
        raise HTTPException(status_code=403, detail="ส่วนนี้สำหรับอาจารย์และผู้ดูแลระบบเท่านั้น")
    items = await repo.quiz_results_for_teacher(_uid(user), course_id=course_id, limit=limit)
    finished = [i for i in items if i["completed"] and i.get("total")]
    average = (
        round(sum(int(i["score"] or 0) / int(i["total"]) for i in finished) / len(finished) * 100)
        if finished
        else None
    )
    return {
        "items": items,
        "summary": {
            "attempts": len(items),
            "finished": len(finished),
            "students": len({i["student_id"] for i in items}),
            "average_percent": average,
        },
    }


@router.get("/leaderboard")
async def leaderboard(days: int = Query(default=7, ge=1, le=90), user: User = Depends(get_current_user)) -> Dict[str, Any]:
    weekly = await points.top_creators(days=days, limit=10)
    return {"days": days, "items": weekly}


@router.get("/roadmaps/popular")
async def popular_roadmaps(limit: int = Query(default=5, ge=1, le=20), user: User = Depends(get_current_user)) -> List[Dict[str, Any]]:
    posts = await repo.list_posts(_uid(user), embed_types=["roadmap"], limit=limit, order="popular")
    return [
        {
            "id": p["id"],
            "title": p.get("title") or (p.get("embed") or {}).get("title"),
            "author": p["author"],
            "node_count": len((p.get("embed") or {}).get("nodes") or []),
            "counts": p["counts"],
            "created_at": p["created_at"],
        }
        for p in posts
    ]


@router.get("/notifications")
async def notifications(limit: int = Query(default=20, ge=1, le=100), user: User = Depends(get_current_user)) -> Dict[str, Any]:
    return await inbox.list_notifications(_uid(user), limit)


@router.post("/notifications/read")
async def notifications_read(body: NotificationsRead, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    await inbox.mark_notifications_read(_uid(user), body.ids)
    return {"ok": True}


# Document search embeds the query (one provider call per distinct query), so
# it gets a small per-process burst limit. Posts/courses/users are plain SQL.
SEARCH_DOCS_PER_MINUTE = int(os.getenv("SEARCH_DOCS_PER_MINUTE", "20"))
_SEARCH_WINDOW: Dict[int, Deque[float]] = {}


def _check_search_rate(user: User) -> None:
    uid = _uid(user)
    quota = SEARCH_DOCS_PER_MINUTE * (ratelimit.STAFF_MULTIPLIER if _is_staff(user) else 1)
    now = time.monotonic()
    window = _SEARCH_WINDOW.setdefault(uid, deque())
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= quota:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="ค้นหาเอกสารถี่เกินไป รอสักครู่แล้วลองใหม่",
            headers={"Retry-After": str(int(61 - (now - window[0])))},
        )
    window.append(now)


@router.get("/search")
async def search(
    q: str = Query(..., min_length=1, max_length=200),
    kind: Literal["all", "posts", "courses", "documents", "users"] = "all",
    course_id: Optional[int] = Query(default=None, ge=1),
    category_id: Optional[int] = Query(default=None, ge=1),
    type: Optional[str] = Query(default=None, pattern="^(summary|quiz|roadmap|question|material)$"),
    author: Optional[str] = Query(default=None, max_length=32),
    tag: Optional[str] = Query(default=None, max_length=40),
    since: Optional[date] = None,
    until: Optional[date] = None,
    order: Literal["newest", "popular"] = "newest",
    before_id: Optional[int] = None,
    limit: int = Query(default=20, ge=1, le=50),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    One search box, four kinds of result.

    * posts   - the feed query with every filter (room, category, type, author,
                tag, date range, order); paged with ``before_id`` like the feed
    * courses - active rooms by code / name / category
    * documents - meaning-based search over the libraries the caller may read
                (same vectors the RAG uses), plus title matches
    * users   - by name; staff may also match e-mail / student code

    ``kind=all`` returns a short list of each; a single kind returns a full
    page. Everything respects post visibility and room privacy.
    """
    uid = _uid(user)
    admin = user.role == USER_ROLE_ADMIN
    wants = lambda k: kind in ("all", k)  # noqa: E731
    preview = 5
    out: Dict[str, Any] = {
        "query": q,
        "kind": kind,
        "posts": [],
        "next_before_id": None,
        "courses": [],
        "documents": [],
        "users": [],
        "filters": {
            "course_id": course_id, "category_id": category_id, "type": type, "author": author,
            "tag": tag, "since": since.isoformat() if since else None,
            "until": until.isoformat() if until else None, "order": order,
        },
    }
    if wants("posts"):
        page = limit if kind == "posts" else preview
        posts = await repo.list_posts(
            uid,
            viewer_is_admin=admin,
            query=q,
            course_id=course_id,
            category_id=category_id,
            post_type=type,
            author_username=author,
            tag=tag,
            since=datetime.combine(since, datetime.min.time()) if since else None,
            until=datetime.combine(until + timedelta(days=1), datetime.min.time()) if until else None,
            order=order,
            before_id=before_id,
            limit=page,
        )
        out["posts"] = posts
        out["next_before_id"] = posts[-1]["id"] if kind == "posts" and len(posts) >= page else None
    if wants("courses"):
        out["courses"] = await repo.search_courses(
            q, limit=limit if kind == "courses" else preview, category_id=category_id, viewer_id=uid
        )
    if wants("users"):
        out["users"] = await repo.search_users(
            q, limit=limit if kind == "users" else preview, include_contact=_is_staff(user)
        )
    if wants("documents"):
        _check_search_rate(user)
        managed = await library.managed_room_ids(user)
        docs = await library.search_documents(
            user, q, course_id=course_id, category_id=category_id,
            limit=limit if kind == "documents" else preview,
        )
        out["documents"] = [
            {
                **_doc_public(d, user, managed),
                "snippet": d.get("snippet"),
                "similarity": d.get("similarity"),
                "match": d.get("match"),
            }
            for d in docs
        ]
    return out


@router.get("/materials")
async def materials(
    course_id: Optional[int] = None,
    limit: int = Query(default=30, ge=1, le=100),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    items = await repo.list_posts(_uid(user), post_type="material", course_id=course_id, limit=limit)
    return {"items": items}


# ---------------------------------------------------------------------------
# Knowledge library
#
#   * teachers/admins publish course material  -> scope="course"  (everyone reads)
#   * students push their own PDFs/links/text  -> scope="personal" (private)
#
# Both end up as embedded sources, so KMITL RAG AI, AI Quiz and
# AI Roadmap can ground their answers in them.
# ---------------------------------------------------------------------------


def _doc_public(
    doc: Dict[str, Any], user: User, managed_rooms: Optional[set[int]] = None
) -> Dict[str, Any]:
    ext = os.path.splitext(doc.get("filename") or "")[1].lower()
    is_file = doc.get("kind") == "file"
    return {
        "id": doc["id"],
        "title": doc["title"],
        "scope": doc["scope"],
        "kind": doc["kind"],
        "is_media": is_file and library.is_media_ext(ext),
        "download_url": f"/api/community/library/{doc['id']}/download" if is_file else None,
        "status": doc["status"],
        "error": doc.get("error"),
        "chunks": int(doc.get("chunks") or 0),
        "chars": int(doc.get("chars") or 0),
        "filename": doc.get("filename"),
        "mime": doc.get("mime"),
        "size": doc.get("size"),
        "created_at": doc.get("created_at"),
        "course": (
            {
                "id": doc.get("course_id"),
                "code": doc.get("course_code"),
                "name": doc.get("course_name"),
            }
            if doc.get("course_id")
            else None
        ),
        "owner": {
            "id": doc.get("owner_id"),
            "username": doc.get("owner_username"),
            "display_name": doc.get("owner_display_name"),
            "role": doc.get("owner_role"),
        },
        "is_owner": int(doc.get("owner_id") or 0) == int(user.id or 0),
        "can_manage": library.can_manage_document(user, doc, managed_rooms),
    }


@router.get("/library")
async def list_library(
    scope: Optional[Literal["course", "personal"]] = None,
    course_id: Optional[int] = None,
    limit: int = Query(default=100, ge=1, le=200),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """Documents the caller may read: every course library + their own uploads."""
    docs = await library.list_documents(user, scope=scope, course_id=course_id, limit=limit)
    managed = await library.managed_room_ids(user)
    return {
        "items": [_doc_public(d, user, managed) for d in docs],
        "stats": await library.library_stats(user),
        "can_publish_course": _is_staff(user),
    }


@router.get("/knowledge/preview")
async def preview_knowledge(
    doc_id: Optional[int] = None, source_id: Optional[str] = None, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """The start of one file's text (library document or notebook source), to check it before ticking it."""
    if (doc_id is None) == (source_id is None):
        raise HTTPException(status_code=400, detail="ระบุไฟล์ที่ต้องการดู 1 ไฟล์")
    if doc_id is not None:
        doc = await library.get_document(doc_id)
        if not doc or not await library.can_read_document(user, doc):
            raise HTTPException(status_code=404, detail="ไม่พบเอกสารนี้")
        download = f"/api/community/library/{doc['id']}/download" if doc.get("kind") == "file" else None
        if not doc.get("source_id"):
            return {"title": doc["title"], "text": "", "chars": 0, "truncated": False, "download_url": download}
        preview = await library.source_text_preview(str(doc["source_id"]))
        return {**preview, "title": doc["title"], "download_url": download}
    try:
        await library.resolve_knowledge_pick(user, source_ids=[source_id])
        preview = await library.source_text_preview(str(source_id))
    except library.LibraryError:
        raise HTTPException(status_code=404, detail="ไม่พบเอกสารนี้ หรือคุณไม่มีสิทธิ์อ่าน")
    return {**preview, "download_url": None}


@router.get("/knowledge/auto")
async def knowledge_auto(user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """Every library the "อัตโนมัติ" scope searches for this user, by name."""
    try:
        ids = await library.notebook_ids_for_scope(user, scope="auto", course_id=None)
    except library.LibraryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    items = await library.describe_notebooks(user, ids)
    return {"items": items[:200], "total": len(items)}


@router.get("/library/{doc_id}")
async def get_library_document(
    doc_id: int, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    doc = await library.get_document(doc_id)
    if not doc or not await library.can_read_document(user, doc):
        raise HTTPException(status_code=404, detail="ไม่พบเอกสารนี้")
    return _doc_public(doc, user, await library.managed_room_ids(user))


@router.get("/library/{doc_id}/download")
async def download_library_document(doc_id: int, user: User = Depends(get_current_user)):
    """
    The uploaded file itself. Readable by whoever may read the document (so a
    private room's files stay inside the room); PDFs, images and video open
    inline, everything else downloads.
    """
    doc = await library.get_document(doc_id)
    if not doc or not await library.can_read_document(user, doc):
        raise HTTPException(status_code=404, detail="ไม่พบเอกสารนี้")
    path = doc.get("file_path")
    if doc.get("kind") != "file" or not path or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="เอกสารนี้ไม่มีไฟล์ให้ดาวน์โหลด")
    mime = doc.get("mime") or "application/octet-stream"
    return FileResponse(
        path,
        media_type=mime,
        filename=doc.get("filename") or os.path.basename(path),
        content_disposition_type="inline" if mime in library.INLINE_MIMES else "attachment",
    )


@router.post("/library", status_code=201)
async def upload_library_document(
    background: BackgroundTasks,
    scope: Literal["course", "personal"] = Form(default="personal"),
    course_id: Optional[int] = Form(default=None),
    title: Optional[str] = Form(default=None),
    url: Optional[str] = Form(default=None),
    content: Optional[str] = Form(default=None),
    share_to_feed: bool = Form(default=False),
    file: Optional[UploadFile] = File(default=None),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Add one document to the knowledge library.

    Teachers/admins may publish into a course library (``scope="course"`` with a
    ``course_id``); everyone else is confined to their own private library.
    Extraction + embedding run in the background – poll ``GET /library/{id}``.
    """
    uid = _uid(user)
    await _guard_spam(user, "library")
    if course_id is not None and course_id <= 0:
        course_id = None
    if share_to_feed and course_id and scope != library.SCOPE_COURSE:
        # Sharing a personal upload into a room is posting into it: same rule
        # as POST /posts (course scope is already limited to the room's staff).
        await _require_room_post_access(course_id, user)

    # --- resolve scope + destination notebook -----------------------------
    if scope == library.SCOPE_COURSE:
        if not course_id:
            raise HTTPException(status_code=400, detail="กรุณาเลือกรายวิชา")
        course = await repo.get_course(course_id)
        if not course:
            raise HTTPException(status_code=404, detail="ไม่พบรายวิชานี้")
        if not await _can_manage_room(course, user):
            raise HTTPException(
                status_code=403,
                detail="เพิ่มเนื้อหาได้เฉพาะวิชาที่คุณเป็นผู้สอนหรือผู้ช่วยสอน",
            )
        if (course.get("status") or repo.STATUS_ACTIVE) == repo.STATUS_ARCHIVED:
            raise HTTPException(status_code=400, detail="ห้องนี้ถูกเก็บถาวรแล้ว")
        if course.get("kind") == repo.KIND_CLUB:
            # Discussion rooms have no shared library on purpose, so nothing a
            # student opens can end up grounding the RAG.
            raise HTTPException(
                status_code=400,
                detail="ห้องพูดคุยไม่มีคลังความรู้ กรุณาเลือกห้องวิชา",
            )
        notebook_id = await library.ensure_course_notebook(course)
    else:
        scope = library.SCOPE_PERSONAL
        notebook_id = await library.ensure_personal_notebook(user)

    # --- payload ----------------------------------------------------------
    kind: str
    file_path: Optional[str] = None
    filename: Optional[str] = None
    mime: Optional[str] = None
    size: Optional[int] = None
    raw_text: Optional[str] = None
    content_hash: str = ""

    if file is not None and file.filename:
        kind = "file"
        filename = library.safe_filename(file.filename)
        try:
            library.validate_extension(filename)
        except library.LibraryError as exc:
            raise _library_error(exc)
        ext = os.path.splitext(filename)[1].lower()
        file_path = library.storage_path(filename)
        try:
            size, content_hash = await library.save_upload(
                file, file_path, library.upload_limit_bytes(ext)
            )
        except library.LibraryError as exc:
            raise HTTPException(status_code=413, detail=str(exc))
        # The extension is a claim; the first bytes are the evidence.
        try:
            detected = library.check_signature(file_path, ext)
        except library.LibraryError as exc:
            if os.path.isfile(file_path):
                os.remove(file_path)
            raise _library_error(exc)
        mime = detected or file.content_type
    elif url and url.strip():
        kind = "url"
        cleaned = url.strip()
        if not cleaned.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="ลิงก์ต้องขึ้นต้นด้วย http:// หรือ https://")
        file_path = cleaned[:512]
        content_hash = ratelimit.fingerprint(cleaned)
    elif content and content.strip():
        kind = "text"
        raw_text = content
        if len(content.strip()) < MIN_DOCUMENT_CHARS:
            raise HTTPException(
                status_code=400,
                detail=f"ข้อความต้องยาวอย่างน้อย {MIN_DOCUMENT_CHARS} ตัวอักษรจึงจะใช้เป็นแหล่งอ้างอิงได้",
            )
        content_hash = ratelimit.fingerprint(content)
    else:
        raise HTTPException(status_code=400, detail="กรุณาแนบไฟล์ ใส่ลิงก์ หรือวางข้อความ")

    # Re-uploading the same document would burn embedding budget for nothing.
    try:
        await ratelimit.check_duplicate_document(uid, content_hash)
    except ratelimit.DuplicateContent as exc:
        if kind == "file" and file_path and os.path.isfile(file_path):
            os.remove(file_path)
        raise _duplicate(exc)

    resolved_title = (title or "").strip() or filename or (file_path if kind == "url" else None) or "เอกสารไม่มีชื่อ"

    doc_id = await library.create_document(
        owner_id=uid,
        scope=scope,
        course_id=course_id,
        notebook_id=notebook_id,
        title=resolved_title,
        kind=kind,
        filename=filename,
        file_path=file_path,
        mime=mime,
        size=size,
        content_hash=content_hash,
    )

    # --- optionally announce it in the feed --------------------------------
    post_id: Optional[int] = None
    if share_to_feed:
        post_type = "material" if scope == library.SCOPE_COURSE else "summary"
        if post_type == "material" and not _is_staff(user):
            post_type = "summary"
        # The post owns a copy: deleting the library document later must not
        # turn the feed's attachment into a 404.
        attachment_path = None
        if kind == "file" and file_path:
            os.makedirs(UPLOAD_DIR, exist_ok=True)
            attachment_path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}_{filename}")
            await asyncio.to_thread(shutil.copyfile, file_path, attachment_path)
        post_id = await repo.create_post(
            author_id=uid,
            post_type=post_type,
            title=resolved_title,
            content=(
                "เพิ่มเข้าคลังความรู้ของรายวิชาแล้ว ถาม KMITL RAG AI หรือสร้างควิซจากเอกสารนี้ได้เลย"
                if scope == library.SCOPE_COURSE
                else None
            ),
            course_id=course_id,
            tags=[],
            attachment=(
                {"name": filename, "path": attachment_path, "size": size, "mime": mime}
                if kind == "file"
                else None
            ),
            visibility=repo.VISIBILITY_PUBLIC,
        )
        await library.update_document(doc_id, post_id=post_id)

    background.add_task(library.ingest_document, doc_id, raw_text)

    doc = await library.get_document(doc_id)
    return {
        "document": _doc_public(doc or {}, user, await library.managed_room_ids(user)),
        "post_id": post_id,
        "message": "กำลังประมวลผลเอกสาร ระบบจะพร้อมใช้ภายในไม่กี่วินาที",
    }


@router.post("/library/{doc_id}/retry")
async def retry_library_document(
    doc_id: int, background: BackgroundTasks, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    doc = await library.get_document(doc_id)
    if not doc or not await library.can_read_document(user, doc):
        raise HTTPException(status_code=404, detail="ไม่พบเอกสารนี้")
    if not library.can_manage_document(user, doc, await library.managed_room_ids(user)):
        raise HTTPException(status_code=403, detail="คุณไม่มีสิทธิ์จัดการเอกสารนี้")
    if doc["kind"] == "text":
        raise HTTPException(status_code=400, detail="เอกสารแบบข้อความต้องอัปโหลดใหม่")
    await library.update_document(doc_id, status="processing", error=None)
    background.add_task(library.ingest_document, doc_id, None)
    return {"ok": True}


@router.delete("/library/{doc_id}")
async def delete_library_document(
    doc_id: int, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    doc = await library.get_document(doc_id)
    if not doc or not await library.can_read_document(user, doc):
        raise HTTPException(status_code=404, detail="ไม่พบเอกสารนี้")
    if not library.can_manage_document(user, doc, await library.managed_room_ids(user)):
        raise HTTPException(status_code=403, detail="คุณไม่มีสิทธิ์ลบเอกสารนี้")
    await library.delete_document(doc)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Study tools scoped to the library (quiz / roadmap from course material)
# ---------------------------------------------------------------------------


@router.post("/study/quiz")
async def study_quiz(
    body: StudyQuizBody, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """Generate a quiz grounded in the selected course material / own documents."""
    from siet_quiz import service as feature_service

    uid = _uid(user)
    notebook_ids, source_ids, label = await _study_scope(user, body)
    try:
        charge = await points.charge(user, "quiz_generate", ref_type="quiz_generate")
    except points.InsufficientPoints as exc:
        raise _insufficient(exc)

    report: Dict[str, Any] = {}
    try:
        session = await feature_service.generate_quiz(
            owner_id=_owner(user),
            topic=body.topic,
            question_count=body.question_count,
            language=body.language,
            model_id=None,
            report=report,
            notebook_ids=notebook_ids,
            source_ids=source_ids,
            # The scope is resolved: no notebooks means no library, never the
            # whole workspace.
            scoped=True,
            difficulty=body.difficulty,
            question_type=body.question_type,
        )
    except (InvalidInputError, ConfigurationError) as exc:
        await points.refund(charge, "quiz generation failed")
        raise HTTPException(status_code=400, detail=str(exc))
    except ExternalServiceError as exc:
        await points.refund(charge, "quiz generation failed")
        raise HTTPException(status_code=502, detail=str(exc))
    except (throttle.ProviderBusy, RateLimitError):
        await points.refund(charge, "quiz generation failed")
        raise
    except Exception as exc:
        await points.refund(charge, "quiz generation failed")
        raise _internal_error(exc, "study quiz failed")

    if report.get("cached"):
        await points.refund(charge, "cached quiz – no compute cost")
    else:
        await points.set_charge_ref(charge, "quiz_session", session.id or "")

    return {
        "session_id": session.id,
        "topic": session.topic,
        "difficulty": body.difficulty,
        "question_type": body.question_type,
        "questions": session.questions,
        "scope_label": label,
        "grounded": bool(notebook_ids),
        "cached": bool(report.get("cached")),
        "charged": 0 if report.get("cached") else charge.amount,
        "balance": await points.get_balance(uid),
    }


async def _study_scope(
    user: User, body: Union[StudyQuizBody, StudyRoadmapBody]
) -> tuple[List[str], Optional[List[str]], str]:
    """The knowledge a quiz or roadmap request may read: ``(notebook_ids, source_ids, label)``."""
    if body.scope == "none":
        return [], None, "ไม่ใช้คลังความรู้"
    course_ids = list(dict.fromkeys(getattr(body, "course_ids", None) or []))
    personal = bool(getattr(body, "include_personal", False))
    if body.scope in ("document", "notebook") and not (
        body.document_ids or body.notebook_ids or body.source_ids or course_ids or personal
    ):
        raise HTTPException(status_code=400, detail="เลือก notebook หรือเอกสารก่อน")
    # Roadmap requests only (the quiz form picks one kind of source at a time).
    mixed = hasattr(body, "course_ids") and bool(body.notebook_ids and (body.document_ids or body.source_ids))
    if course_ids or personal or mixed:
        return await _combined_scope(user, body, course_ids, personal)
    pick = await _resolve_pick(user, body.document_ids, body.notebook_ids, body.source_ids)
    if pick is not None:
        return pick
    notebook_ids, label, _fallback = await _resolve_scope(
        user, body.scope, body.course_id, body.document_ids
    )
    return notebook_ids, None, label


def _files_only(picks: Any) -> bool:
    """
    True when the learner picked single files only (no whole course, notebook
    or "all my files"): those files are read as they are, without the
    similarity floor that keeps off-topic passages of a whole library out.
    """
    get = picks.get if isinstance(picks, dict) else (lambda key: getattr(picks, key, None))
    whole = get("course_ids") or get("include_personal") or get("notebook_ids")
    return bool((get("document_ids") or get("source_ids")) and not whole)


async def _combined_scope(
    user: User, body: Any, course_ids: List[int], personal: bool
) -> tuple[List[str], Optional[List[str]], str]:
    """
    Whole libraries (courses, staff notebooks, all my files) together with single files.

    Whole libraries are searched whole. When single files were picked as well,
    the search is narrowed to those files plus every source of the whole
    libraries, so a picked file never opens up the rest of its own notebook.
    An old library row without a source can only be read with its notebook.
    """
    whole: List[str] = []
    singles: List[str] = []
    single_notebooks: List[str] = []
    parts = 0
    try:
        for course_id in course_ids:
            whole += await library.notebook_ids_for_scope(user, scope="course", course_id=course_id)
            parts += 1
        if personal:
            whole += await library.notebook_ids_for_scope(user, scope="personal", course_id=None)
            parts += 1
        if body.notebook_ids:
            picked = await library.resolve_knowledge_pick(user, notebook_ids=body.notebook_ids)
            whole += picked["notebook_ids"]
            parts += len(picked["notebook_ids"])
        if body.source_ids:
            picked = await library.resolve_knowledge_pick(user, source_ids=body.source_ids)
            singles += picked["source_ids"] or []
            single_notebooks += picked["notebook_ids"]
            parts += len(picked["source_ids"] or [])
        if body.document_ids:
            docs = await library.scope_for_documents(user, body.document_ids)
            if docs["source_ids"] is None:
                whole += docs["notebook_ids"]
            else:
                singles += docs["source_ids"]
                single_notebooks += docs["notebook_ids"]
            parts += len(docs["source_ids"] or docs["notebook_ids"])
    except library.LibraryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    whole = list(dict.fromkeys(whole))
    if not whole and not singles:
        raise HTTPException(status_code=400, detail="แหล่งความรู้ที่เลือกยังไม่มีเอกสาร เลือกแหล่งอื่นหรือแนบไฟล์ก่อน")
    notebooks = list(dict.fromkeys(whole + single_notebooks))
    sources: Optional[List[str]] = None
    if singles and not set(single_notebooks) <= set(whole):
        sources = list(dict.fromkeys(singles + await library.source_ids_of_notebooks(whole)))
    elif singles:
        sources = None  # every picked file sits inside a library that is read whole anyway
    return notebooks, sources, f"แหล่งความรู้ที่เลือก {parts} แหล่ง"


@router.post("/study/roadmap")
async def study_roadmap(
    body: StudyRoadmapBody, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """
    Generate a learning plan from the chosen knowledge, with web support for
    what the library does not cover (see ``community/roadmap_plan.py``).
    """
    from siet_community import roadmap_plan

    uid = _uid(user)
    notebook_ids, source_ids, label = await _study_scope(user, body)
    try:
        charge = await points.charge(user, "roadmap_generate", ref_type="roadmap_generate")
    except points.InsufficientPoints as exc:
        raise _insufficient(exc)

    report: Dict[str, Any] = {}
    try:
        with usage.track_request() as req_usage:
            session = await roadmap_plan.generate_plan(
                owner_id=_owner(user),
                description=body.description,
                title=body.title,
                language=body.language,
                node_count=body.node_count,
                notebook_ids=notebook_ids,
                source_ids=source_ids,
                web_mode=body.web,
                scope_label=label,
                preferences=body.preferences(),
                files_only=_files_only(body),
                # Kept with the roadmap so "expand" can reuse the same sources.
                settings={
                    "scope": body.scope,
                    "course_id": body.course_id,
                    "document_ids": body.document_ids,
                    "notebook_ids": body.notebook_ids,
                    "source_ids": body.source_ids,
                    "course_ids": body.course_ids,
                    "include_personal": body.include_personal,
                    "web": body.web,
                    "preferences": body.preferences(),
                },
                report=report,
            )
    except (InvalidInputError, ConfigurationError) as exc:
        await points.refund(charge, "roadmap generation failed")
        raise HTTPException(status_code=400, detail=str(exc))
    except ExternalServiceError as exc:
        await points.refund(charge, "roadmap generation failed")
        raise HTTPException(status_code=502, detail=str(exc))
    except (throttle.ProviderBusy, RateLimitError):
        await points.refund(charge, "roadmap generation failed")
        raise
    except Exception as exc:
        await points.refund(charge, "roadmap generation failed")
        raise _internal_error(exc, "study roadmap failed")

    is_cached = bool(report.get("cached"))
    if is_cached:
        await points.refund(charge, "cached roadmap – no compute cost")
        charged_amount = 0
    else:
        await points.set_charge_ref(charge, "roadmap_session", session.id or "")
        charged_amount = charge.amount if charge and charge.charged else 0

    await usage.record_user_question_tokens(
        user_id=uid,
        feature="roadmap",
        question=body.description,
        req_usage=req_usage,
        session_id=str(session.id or ""),
        points_charged=charged_amount,
        cached=is_cached,
        cache_match=report.get("cache_match"),
    )
    grounding_info = session.grounding or {}
    return {
        "session_id": session.id,
        "title": session.title,
        "nodes": session.nodes,
        "edges": session.edges,
        "scope_label": label,
        "grounded": bool(grounding_info.get("library")),
        "grounding": grounding_info,
        "cached": is_cached,
        "charged": charged_amount,
        "balance": await points.get_balance(uid),
        "usage": req_usage,
    }
