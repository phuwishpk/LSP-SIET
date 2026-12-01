"""
Knowledge library for SIET Space.

Two kinds of knowledge feed the AI features:

* **Course library** (``scope="course"``) – teachers/admins publish syllabi,
  slides and hand-outs into the notebook that backs a course. Every student in
  the workspace can ask questions against it and generate quizzes/roadmaps from
  it, but only staff can add or remove documents.
* **Personal library** (``scope="personal"``) – any student can push their own
  PDF/URL/text into a private notebook and ask questions about just that.

Both are ordinary ``Notebook`` + ``Source`` records, so the
existing vector search works unchanged; MariaDB only keeps the bookkeeping
(owner, scope, status) needed for permissions and listings.

Ingestion runs **in-process** (FastAPI background task) rather than through
surreal-commands, so it also works in the dev stack where no worker runs.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from loguru import logger
from sqlalchemy import text

from siet_platform import usage
from siet_core.config import DATA_FOLDER
from siet_core.database.repository import ensure_record_id, repo_insert, repo_query
from siet_core.domain.notebook import Asset, Notebook, Source
from siet_platform.users import User, _mariadb_session

UPLOAD_DIR = os.path.join(DATA_FOLDER, "library")
MAX_UPLOAD_MB = int(os.getenv("LIBRARY_MAX_UPLOAD_MB", "100"))
# Teaching media (slides recorded as video, figure packs, zipped source code)
# is stored and served but never read by the RAG; it gets its own, larger cap.
MAX_MEDIA_UPLOAD_MB = int(os.getenv("LIBRARY_MAX_MEDIA_MB", "200"))
# Extensions whose text is extracted, chunked and embedded.
DOCUMENT_EXT = {
    ".pdf", ".txt", ".md", ".markdown", ".docx", ".pptx", ".xlsx", ".csv",
    ".html", ".htm", ".epub", ".rtf", ".odt",
}
# Extensions kept as files only (status becomes "ready" with 0 chunks).
MEDIA_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".webm", ".zip"}
ALLOWED_EXT = DOCUMENT_EXT | MEDIA_EXT
MAX_TEXT_CHARS = 400_000
# A document still "processing" after this long was lost with a restart (the
# ingest is a FastAPI background task); the reaper marks it failed + retryable.
PROCESSING_TIMEOUT_MINUTES = int(os.getenv("LIBRARY_PROCESSING_TIMEOUT_MINUTES", "30"))
# Browsers may render these in a tab; everything else downloads as a file.
INLINE_MIMES = {
    "application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp",
    "video/mp4", "video/webm", "text/plain", "text/markdown", "text/csv", "text/html",
}
# What a correctly named file must start with (magic bytes, via ``filetype``).
# Office/EPUB/ODT are zip containers; text formats have no signature and are
# checked for being decodable text instead.
_EXPECTED_FAMILY = {
    ".pdf": {"application/pdf"},
    ".png": {"image/png"}, ".jpg": {"image/jpeg"}, ".jpeg": {"image/jpeg"},
    ".gif": {"image/gif"}, ".webp": {"image/webp"},
    ".mp4": {"video/mp4", "video/quicktime"}, ".webm": {"video/webm", "video/x-matroska"},
    ".zip": {"application/zip"}, ".docx": {"application/zip"}, ".pptx": {"application/zip"},
    ".xlsx": {"application/zip"}, ".epub": {"application/zip", "application/epub+zip"},
    ".odt": {"application/zip"},
}
_TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".html", ".htm", ".rtf"}

SCOPE_COURSE = "course"
SCOPE_PERSONAL = "personal"


class LibraryError(Exception):
    """Raised for user-fixable problems (bad file type, missing course, …)."""


# ---------------------------------------------------------------------------
# Notebook provisioning
# ---------------------------------------------------------------------------


async def _notebook_exists(notebook_id: Optional[str]) -> bool:
    if not notebook_id:
        return False
    try:
        return await Notebook.get(notebook_id) is not None
    except Exception:
        return False


async def ensure_course_notebook(course: Dict[str, Any]) -> str:
    """Return (creating if needed) the notebook id backing a course library."""
    notebook_id = course.get("notebook_id")
    if await _notebook_exists(notebook_id):
        return str(notebook_id)

    notebook = Notebook(
        name=f"[วิชา] {course['code']} {course['name']}",
        description=(
            f"คลังความรู้ของรายวิชา {course['code']} – เอกสารที่อาจารย์อัปโหลด "
            "จะถูกใช้เป็นแหล่งอ้างอิงของ KMITL RAG AI, AI Quiz และ AI Roadmap"
        ),
        owner_id=f"course:{course['id']}",
    )
    await notebook.save()
    async with _mariadb_session() as session:
        await session.execute(
            text("UPDATE rooms SET library_notebook_id = :nb WHERE id = :cid"),
            {"nb": str(notebook.id), "cid": course["id"]},
        )
    logger.info(f"Created course notebook {notebook.id} for course {course['code']}")
    return str(notebook.id)


async def ensure_personal_notebook(user: User) -> str:
    """Return (creating if needed) the notebook id of a user's private library."""
    if await _notebook_exists(user.library_notebook_id):
        return str(user.library_notebook_id)

    notebook = Notebook(
        name=f"[ส่วนตัว] {user.display_name or user.username}",
        description="เอกสารส่วนตัวที่อัปโหลดเข้ามาเพื่อถาม AI (เห็นเฉพาะเจ้าของ)",
        owner_id=str(user.id),
    )
    await notebook.save()
    async with _mariadb_session() as session:
        await session.execute(
            text("UPDATE users SET library_notebook_id = :nb WHERE id = :uid"),
            {"nb": str(notebook.id), "uid": user.id},
        )
    logger.info(f"Created personal notebook {notebook.id} for user {user.username}")
    return str(notebook.id)


async def get_course(course_id: int) -> Optional[Dict[str, Any]]:
    async with _mariadb_session() as session:
        row = (
            await session.execute(
                text(
                    "SELECT id, code, name, kind, library_notebook_id AS notebook_id, "
                    "created_by, is_private, status "
                    "FROM rooms WHERE id = :cid"
                ),
                {"cid": course_id},
            )
        ).first()
    return dict(row._mapping) if row else None


async def room_ids_readable_by(user: User) -> Optional[set[int]]:
    """
    Course rooms whose posts and library this user may read: every public room
    plus the private rooms they belong to or run. ``None`` means "all" (admin).
    """
    if is_admin(user):
        return None
    uid = int(user.id or 0)
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT c.id FROM rooms c
                     WHERE c.is_private = 0
                        OR c.created_by = :uid
                        OR EXISTS(SELECT 1 FROM room_members m
                                   WHERE m.room_id = c.id AND m.user_id = :uid)
                    """
                ),
                {"uid": uid},
            )
        ).all()
    return {int(r[0]) for r in rows}


async def can_read_room(user: User, room: Dict[str, Any]) -> bool:
    """Public room: anyone signed in. Private room: members, the owner, admins."""
    if not room.get("is_private") or is_admin(user):
        return True
    uid = int(user.id or 0)
    if int(room.get("created_by") or 0) == uid:
        return True
    async with _mariadb_session() as session:
        row = (
            await session.execute(
                text("SELECT 1 FROM room_members WHERE room_id = :cid AND user_id = :uid"),
                {"cid": room["id"], "uid": uid},
            )
        ).first()
    return row is not None


async def notebook_ids_for_scope(
    user: User,
    *,
    scope: str = "auto",
    course_id: Optional[int] = None,
    document_ids: Optional[Sequence[int]] = None,
) -> List[str]:
    """
    Resolve a retrieval scope into the notebook ids the RAG should search.

    * ``document`` – the notebooks holding the given (readable) documents
    * ``course``   – one course library (public room: anyone; private room: members)
    * ``personal`` – only the caller's own uploads
    * ``auto``     – personal library + every course the caller belongs to
                     (staff see every course library) + every shared staff
                     notebook (see :func:`list_shared_notebooks`)
    """
    uid = int(user.id or 0)
    ids: List[str] = []

    if document_ids:
        docs = await list_documents_by_ids(user, list(document_ids))
        ids = [d["notebook_id"] for d in docs if d.get("notebook_id")]
        return list(dict.fromkeys(ids))

    if scope == SCOPE_COURSE:
        if not course_id:
            raise LibraryError("ต้องระบุวิชาเมื่อเลือกขอบเขตเป็นรายวิชา")
        course = await get_course(course_id)
        if not course:
            raise LibraryError("ไม่พบรายวิชานี้")
        if not await can_read_room(user, course):
            raise LibraryError("ห้องนี้เป็นห้องส่วนตัว ต้องเป็นสมาชิกจึงจะถามจากคลังของห้องได้")
        if course.get("notebook_id"):
            ids.append(str(course["notebook_id"]))
        return ids

    if scope == SCOPE_PERSONAL:
        if user.library_notebook_id:
            ids.append(str(user.library_notebook_id))
        return ids

    # auto
    if user.library_notebook_id:
        ids.append(str(user.library_notebook_id))
    async with _mariadb_session() as session:
        if is_admin(user):  # the operator sees every course library
            rows = (
                await session.execute(
                    text(
                        "SELECT library_notebook_id FROM rooms "
                        "WHERE library_notebook_id IS NOT NULL"
                    )
                )
            ).all()
        elif user.is_points_exempt:  # teachers: every public library + their own private rooms
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT c.library_notebook_id
                          FROM rooms c
                         WHERE c.library_notebook_id IS NOT NULL
                           AND (c.is_private = 0 OR c.created_by = :uid
                                OR EXISTS(SELECT 1 FROM room_members m
                                           WHERE m.room_id = c.id AND m.user_id = :uid))
                        """
                    ),
                    {"uid": uid},
                )
            ).all()
        else:
            rows = (
                await session.execute(
                    text(
                        """
                        SELECT c.library_notebook_id
                          FROM rooms c
                          JOIN room_members m ON m.room_id = c.id
                         WHERE m.user_id = :uid AND c.library_notebook_id IS NOT NULL
                        """
                    ),
                    {"uid": uid},
                )
            ).all()
    ids.extend(str(r[0]) for r in rows if r[0])
    # Research notebooks prepared by admins/teachers are part of everybody's
    # knowledge, not only of the person who built them.
    ids.extend(await visible_notebook_ids(user))
    return list(dict.fromkeys(ids))


# ---------------------------------------------------------------------------
# Document bookkeeping (MariaDB)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Shared notebooks: staff research notebooks surfaced to every role
# ---------------------------------------------------------------------------
#
# Admins and teachers prepare material in the research surface
# (/notebooks), which students cannot open. Those notebooks are nevertheless the
# richest knowledge in the workspace, so the community RAG exposes them
# read-only: every signed-in user can pick one (or one of its sources) in the
# "เจาะจงเอกสาร" dropdown and the "auto" scope searches them too.
#
# What is NEVER shared: a notebook owned by a student, anybody's personal
# library notebook, archived notebooks, and notebooks of deleted courses.

PERSONAL_NOTEBOOK_PREFIX = "[ส่วนตัว]"
MAX_SHARED_NOTEBOOKS = 100
MAX_SOURCES_PER_NOTEBOOK = 200
_RECORD_ID_RE = re.compile(r"^(notebook|source):[A-Za-z0-9_\-]{1,64}$")

ROLE_LABEL = {"admin": "ผู้ดูแลระบบ", "teacher": "อาจารย์"}


def classify_notebook_owner(
    owner_id: Any, *, staff_ids: set[int], course_ids: set[int]
) -> Optional[str]:
    """
    Decide whether a notebook owner makes the notebook shareable.

    Returns ``"staff"`` (built by an admin/teacher, or a legacy notebook from
    before per-user ownership existed), ``"course"`` (a live course library) or
    ``None`` when the notebook must stay private.
    """
    owner = str(owner_id or "").strip()
    if owner in ("", "default", "None"):
        return "staff"
    if owner.startswith("course:"):
        try:
            return "course" if int(owner.split(":", 1)[1]) in course_ids else None
        except ValueError:
            return None
    if owner.isdigit() and int(owner) in staff_ids:
        return "staff"
    return None


def classify_private_notebook(name: Any, notebook_id: str, personal_ids: set[str]) -> str:
    """For the admin-only view: what kind of private notebook is this?"""
    if notebook_id in personal_ids or str(name or "").startswith(PERSONAL_NOTEBOOK_PREFIX):
        return "personal"  # somebody's private upload library
    return "student"  # a notebook a student created in the research surface


def is_admin(user: Optional[User]) -> bool:
    return bool(user) and (user.role or "") == "admin"


def is_valid_record_id(value: Any, table: str) -> bool:
    return (
        isinstance(value, str)
        and bool(_RECORD_ID_RE.match(value))
        and value.startswith(f"{table}:")
    )


async def _sharing_context() -> Dict[str, Any]:
    """Who is staff, which courses are live, which notebooks are private libraries."""
    async with _mariadb_session() as session:
        staff_rows = (
            await session.execute(
                text(
                    "SELECT id, username, display_name, role FROM users "
                    "WHERE role IN ('admin', 'teacher') AND IFNULL(disabled, 0) = 0"
                )
            )
        ).all()
        course_rows = (
            await session.execute(
                text(
                    "SELECT id, code, name, library_notebook_id AS notebook_id, "
                    "created_by, is_private "
                    "FROM rooms WHERE kind = 'course'"
                )
            )
        ).all()
        personal_rows = (
            await session.execute(
                text("SELECT library_notebook_id FROM users WHERE library_notebook_id IS NOT NULL")
            )
        ).all()
    staff = {int(r._mapping["id"]): dict(r._mapping) for r in staff_rows}
    courses = {int(r._mapping["id"]): dict(r._mapping) for r in course_rows}
    return {
        "staff": staff,
        "courses": courses,
        "personal_notebooks": {str(r[0]) for r in personal_rows if r[0]},
        "course_notebooks": {
            str(c["notebook_id"]) for c in courses.values() if c.get("notebook_id")
        },
    }


async def _course_ids_for_viewer(ctx: Dict[str, Any], viewer: Optional[User]) -> set[int]:
    """Course rooms whose library the viewer may read (private rooms need membership)."""
    all_ids = set(ctx["courses"])
    if viewer is None or is_admin(viewer):
        return all_ids
    readable = await room_ids_readable_by(viewer)
    return all_ids if readable is None else all_ids & readable


async def _owner_names(owner_ids: Sequence[str]) -> Dict[int, Dict[str, Any]]:
    ids = sorted({int(o) for o in owner_ids if str(o).isdigit()})
    if not ids:
        return {}
    placeholders = ", ".join(f":u{i}" for i in range(len(ids)))
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(f"SELECT id, username, display_name, role FROM users WHERE id IN ({placeholders})"),
                {f"u{i}": v for i, v in enumerate(ids)},
            )
        ).all()
    return {int(r._mapping["id"]): dict(r._mapping) for r in rows}


async def list_shared_notebooks(
    *, with_sources: bool = True, viewer: Optional[User] = None
) -> List[Dict[str, Any]]:
    """
    Notebooks the viewer may read through the community RAG.

    Everybody gets the *shared* ones (staff research notebooks + live course
    libraries). An **admin** additionally gets every private notebook in the
    workspace, marked ``visibility="private"`` — the operator is accountable for
    all content and must be able to inspect what the AI can be asked about.

    Each item: ``{id, name, description, kind, course_id, visibility, owner_label,
    archived, source_count, sources: [{id, title, chunks}]}``. Only notebooks
    holding at least one source are returned, so empty scratch notebooks never
    show up.
    """
    see_all = is_admin(viewer)
    ctx = await _sharing_context()
    staff_owner_ids = [str(uid) for uid in ctx["staff"]]
    # A private room's library is not "shared": only its members see it here.
    course_owner_ids = [f"course:{cid}" for cid in await _course_ids_for_viewer(ctx, viewer)]
    try:
        if see_all:
            rows = await repo_query(
                """
                SELECT id, name, description, owner_id, archived, updated
                  FROM notebook
                 WHERE count(<-reference) > 0
                 ORDER BY name
                 LIMIT $limit
                """,
                {"limit": MAX_SHARED_NOTEBOOKS * 5},
            )
        else:
            rows = await repo_query(
                """
                SELECT id, name, description, owner_id, archived, updated
                  FROM notebook
                 WHERE (archived = false OR archived = NONE)
                   AND (owner_id = "default" OR owner_id = NONE
                        OR owner_id IN $staff OR owner_id IN $courses)
                   AND count(<-reference) > 0
                 ORDER BY name
                 LIMIT $limit
                """,
                {"staff": staff_owner_ids, "courses": course_owner_ids, "limit": MAX_SHARED_NOTEBOOKS},
            )
    except Exception as exc:
        logger.warning(f"shared notebooks: listing failed: {exc}")
        return []
    people = await _owner_names([str(r.get("owner_id") or "") for r in rows or []]) if see_all else {}

    notebooks: List[Dict[str, Any]] = []
    for row in rows or []:
        nb_id = str(row.get("id") or "")
        name = str(row.get("name") or "")
        if not nb_id:
            continue
        owner = str(row.get("owner_id") or "")
        course_key = owner.split(":", 1)[1] if owner.startswith("course:") else ""
        course_id = int(course_key) if course_key.isdigit() else None
        # Belt and braces: a personal library whose MariaDB link was lost is
        # still private, whoever owns it.
        is_personal = nb_id in ctx["personal_notebooks"] or name.startswith(PERSONAL_NOTEBOOK_PREFIX)
        kind = None if is_personal else classify_notebook_owner(
            row.get("owner_id"),
            staff_ids=set(ctx["staff"]),
            course_ids=set(ctx["courses"]),
        )
        visibility = "shared"
        if kind is None:
            if not see_all:
                continue
            visibility = "private"
            kind = classify_private_notebook(name, nb_id, ctx["personal_notebooks"])
        if visibility == "private":
            if owner.startswith("course:"):
                # library of a course that has since been deleted
                kind = "course"
                owner_label = f"คลังวิชาที่ถูกลบแล้ว ({owner})"
            else:
                person = people.get(int(owner), {}) if owner.isdigit() else {}
                who = person.get("display_name") or person.get("username") or (owner or "ไม่ทราบเจ้าของ")
                owner_label = f"ส่วนตัวของ {who}"
        elif kind == "course":
            course = ctx["courses"].get(course_id, {}) if course_id is not None else {}
            owner_label = f"คลังวิชา {course.get('code') or ''}".strip()
        elif owner.isdigit():
            person = ctx["staff"].get(int(owner), {})
            who = person.get("display_name") or person.get("username") or "staff"
            owner_label = f"{who} · {ROLE_LABEL.get(str(person.get('role')), 'อาจารย์')}"
        else:
            owner_label = "ส่วนกลาง · ผู้ดูแลระบบ"
        notebooks.append(
            {
                "id": nb_id,
                "name": name or "Notebook",
                "description": str(row.get("description") or ""),
                "kind": kind,
                # the course room a course library belongs to (None otherwise)
                "course_id": course_id if kind == "course" else None,
                "visibility": visibility,
                "archived": bool(row.get("archived")),
                "owner_label": owner_label,
                "source_count": 0,
                "sources": [],
            }
        )

    if not notebooks:
        return []

    nb_refs = [ensure_record_id(n["id"]) for n in notebooks]
    try:
        links = await repo_query(
            "SELECT in AS source, out AS notebook FROM reference WHERE out IN $nbs",
            {"nbs": nb_refs},
        )
    except Exception as exc:
        logger.warning(f"shared notebooks: reference lookup failed: {exc}")
        links = []
    by_notebook: Dict[str, List[str]] = {}
    for link in links or []:
        by_notebook.setdefault(str(link.get("notebook")), []).append(str(link.get("source")))

    titles: Dict[str, str] = {}
    chunks: Dict[str, int] = {}
    if with_sources:
        all_sources = [ensure_record_id(s) for ids in by_notebook.values() for s in ids]
        if all_sources:
            try:
                for src in await repo_query(
                    "SELECT id, title FROM source WHERE id IN $ids", {"ids": all_sources}
                ) or []:
                    titles[str(src.get("id"))] = str(src.get("title") or "")
                for agg in await repo_query(
                    "SELECT source, count() AS chunks FROM source_embedding "
                    "WHERE source IN $ids GROUP BY source",
                    {"ids": all_sources},
                ) or []:
                    chunks[str(agg.get("source"))] = int(agg.get("chunks") or 0)
            except Exception as exc:
                logger.warning(f"shared notebooks: source lookup failed: {exc}")

    for nb in notebooks:
        source_ids = list(dict.fromkeys(by_notebook.get(nb["id"], [])))
        nb["source_count"] = len(source_ids)
        if with_sources:
            nb["sources"] = [
                {
                    "id": sid,
                    "title": titles.get(sid) or "เอกสารไม่มีชื่อ",
                    "chunks": chunks.get(sid, 0),
                }
                for sid in source_ids[:MAX_SOURCES_PER_NOTEBOOK]
            ]
            nb["sources"].sort(key=lambda s: s["title"])
    return [nb for nb in notebooks if nb["source_count"] > 0]


async def shared_notebook_ids() -> List[str]:
    return [nb["id"] for nb in await list_shared_notebooks(with_sources=False)]


async def visible_notebook_ids(user: User) -> List[str]:
    """Shared notebooks for everybody; every notebook with content for an admin."""
    return [nb["id"] for nb in await list_shared_notebooks(with_sources=False, viewer=user)]


# How many notebooks / single sources one request may pick (the AI Roadmap form
# lets a learner tick whole courses, notebooks and single files together).
MAX_PICKED_NOTEBOOKS = 20
MAX_PICKED_SOURCES = 50


async def source_ids_of_notebooks(notebook_ids: Sequence[str]) -> List[str]:
    """Every source in these notebooks (already checked as readable by the caller)."""
    ids = [n for n in dict.fromkeys(notebook_ids or []) if is_valid_record_id(n, "notebook")]
    if not ids:
        return []
    rows = await repo_query(
        "SELECT in AS source FROM reference WHERE out IN $nbs",
        {"nbs": [ensure_record_id(n) for n in ids]},
    )
    return list(dict.fromkeys(str(r.get("source")) for r in rows or [] if r.get("source")))


async def notebooks_of_sources(
    source_ids: Sequence[str],
    *,
    allowed_notebooks: Optional[Sequence[str]] = None,
) -> Dict[str, List[str]]:
    """Map ``{source_id: [notebook_id, ...]}`` via SurrealDB ``reference`` edges."""
    srcs = [s for s in dict.fromkeys(source_ids or []) if is_valid_record_id(s, "source")]
    if not srcs:
        return {}
    nbs = (
        [n for n in dict.fromkeys(allowed_notebooks or []) if is_valid_record_id(n, "notebook")]
        if allowed_notebooks is not None
        else None
    )
    if allowed_notebooks is not None and not nbs:
        return {}
    if nbs is not None:
        rows = await repo_query(
            "SELECT in AS source, out AS notebook FROM reference WHERE in IN $srcs AND out IN $nbs",
            {
                "srcs": [ensure_record_id(s) for s in srcs],
                "nbs": [ensure_record_id(n) for n in nbs],
            },
        )
    else:
        rows = await repo_query(
            "SELECT in AS source, out AS notebook FROM reference WHERE in IN $srcs",
            {"srcs": [ensure_record_id(s) for s in srcs]},
        )
    mapping: Dict[str, List[str]] = {}
    for row in rows or []:
        src = str(row.get("source") or "")
        nb = str(row.get("notebook") or "")
        if src and nb and nb.startswith("notebook:"):
            mapping.setdefault(src, [])
            if nb not in mapping[src]:
                mapping[src].append(nb)
    return mapping


PREVIEW_CHARS = 4000


async def source_text_preview(source_id: str, limit: int = PREVIEW_CHARS) -> Dict[str, Any]:
    """
    The start of a source's text, for "ดูเนื้อหา" before a learner ticks it.
    The caller checks that the user may read the source.
    """
    if not is_valid_record_id(source_id, "source"):
        raise LibraryError("ไม่พบเอกสารนี้")
    rows = await repo_query(
        "SELECT title, string::slice(full_text ?? '', 0, $n) AS text, string::len(full_text ?? '') AS chars FROM $id",
        {"id": ensure_record_id(source_id), "n": int(limit)},
    )
    row = (rows or [{}])[0] or {}
    chars = int(row.get("chars") or 0)
    return {"title": str(row.get("title") or ""), "text": str(row.get("text") or ""), "chars": chars, "truncated": chars > limit}


async def describe_notebooks(user: User, notebook_ids: Sequence[str]) -> List[Dict[str, Any]]:
    """
    Name the notebooks a scope resolved to: ``[{id, kind: personal|course|staff, label}]``,
    so "อัตโนมัติ" can show what it will search.
    """
    ids = [str(n) for n in dict.fromkeys(notebook_ids or [])]
    if not ids:
        return []
    personal = str(user.library_notebook_id) if user.library_notebook_id else None
    placeholders = ", ".join(f":n{i}" for i in range(len(ids)))
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(f"SELECT code, name, library_notebook_id FROM rooms WHERE library_notebook_id IN ({placeholders})"),
                {f"n{i}": v for i, v in enumerate(ids)},
            )
        ).all()
    courses = {str(r[2]): f"{r[0] or ''} {r[1] or ''}".strip() for r in rows}
    shared = {str(nb["id"]): nb["name"] for nb in await list_shared_notebooks(with_sources=False, viewer=user)}
    items: List[Dict[str, Any]] = []
    for nb_id in ids:
        if nb_id == personal:
            items.append({"id": nb_id, "kind": "personal", "label": "ไฟล์ของฉัน"})
        elif nb_id in courses:
            items.append({"id": nb_id, "kind": "course", "label": courses[nb_id] or "รายวิชา"})
        elif nb_id in shared:
            items.append({"id": nb_id, "kind": "staff", "label": shared[nb_id]})
    order = {"personal": 0, "course": 1, "staff": 2}
    return sorted(items, key=lambda item: (order[item["kind"]], item["label"]))


async def resolve_knowledge_pick(
    user: User,
    *,
    notebook_ids: Optional[Sequence[str]] = None,
    source_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    Validate a dropdown pick and turn it into a retrieval scope.

    The ids come from the browser, so every one of them is checked against what
    this user may read: shared notebooks, every course library and the user's
    own personal library. Anything else (e.g. another student's private
    notebook) is dropped, and an empty result raises instead of silently
    widening the search.

    Returns ``{"notebook_ids": [...], "source_ids": [...] | None, "label": str}``.
    ``source_ids`` is ``None`` when whole notebooks were picked.
    """
    wanted_nbs = [n for n in (notebook_ids or []) if is_valid_record_id(n, "notebook")][:MAX_PICKED_NOTEBOOKS]
    wanted_srcs = [s for s in (source_ids or []) if is_valid_record_id(s, "source")][:MAX_PICKED_SOURCES]
    if not wanted_nbs and not wanted_srcs:
        raise LibraryError("ยังไม่ได้เลือก notebook หรือเอกสาร")

    shared = await list_shared_notebooks(with_sources=False, viewer=user)
    names = {nb["id"]: nb["name"] for nb in shared}
    ctx = await _sharing_context()
    readable_courses = await _course_ids_for_viewer(ctx, user)
    allowed = set(names) | {
        str(c["notebook_id"])
        for cid, c in ctx["courses"].items()
        if c.get("notebook_id") and cid in readable_courses
    }
    if user.library_notebook_id:
        allowed.add(str(user.library_notebook_id))

    if wanted_srcs:
        links = await repo_query(
            "SELECT in AS source, out AS notebook FROM reference "
            "WHERE in IN $srcs AND out IN $nbs",
            {
                "srcs": [ensure_record_id(s) for s in wanted_srcs],
                "nbs": [ensure_record_id(n) for n in allowed],
            },
        )
        ok_sources = list(dict.fromkeys(str(l.get("source")) for l in links or []))
        ok_notebooks = list(dict.fromkeys(str(l.get("notebook")) for l in links or []))
        if not ok_sources:
            raise LibraryError("ไม่พบเอกสารที่เลือก หรือคุณไม่มีสิทธิ์อ่านเอกสารนี้")
        title_rows = await repo_query(
            "SELECT id, title FROM source WHERE id IN $ids",
            {"ids": [ensure_record_id(s) for s in ok_sources]},
        )
        first = next((str(r.get("title") or "") for r in title_rows or []), "")
        label = f"เอกสาร “{first}”" if len(ok_sources) == 1 and first else f"เอกสารที่เลือก {len(ok_sources)} ฉบับ"
        return {"notebook_ids": ok_notebooks, "source_ids": ok_sources, "label": label}

    ok = [n for n in dict.fromkeys(wanted_nbs) if n in allowed]
    if not ok:
        raise LibraryError("ไม่พบ notebook ที่เลือก หรือคุณไม่มีสิทธิ์อ่าน notebook นี้")
    label = (
        f"Notebook “{names.get(ok[0], 'ที่เลือก')}”" if len(ok) == 1 else f"Notebook ที่เลือก {len(ok)} เล่ม"
    )
    return {"notebook_ids": ok, "source_ids": None, "label": label}


async def scope_for_documents(user: User, document_ids: Sequence[int]) -> Dict[str, Any]:
    """
    Library documents → ``{"notebook_ids", "source_ids"}``.

    A course notebook holds many documents, so "ask about this one document"
    has to narrow the search to that document's source, not the whole notebook.
    ``source_ids`` is ``None`` only for legacy rows that never recorded one.
    """
    docs = await list_documents_by_ids(user, list(document_ids))
    notebooks = list(dict.fromkeys(str(d["notebook_id"]) for d in docs if d.get("notebook_id")))
    sources = [str(d["source_id"]) for d in docs if d.get("source_id")]
    complete = bool(docs) and len(sources) == len(docs)
    return {"notebook_ids": notebooks, "source_ids": sources if complete else None}


def _row(r: Any) -> Dict[str, Any]:
    out = {}
    for k, v in dict(r._mapping).items():
        out[k] = v.isoformat() if isinstance(v, datetime) else v
    return out


# library_documents columns under the keys the rest of the code uses: the
# room_id / chunk_count / char_count columns were renamed (schema.RENAMES).
_DOC_COLUMNS = """
    d.id, d.owner_id, d.scope, d.room_id AS course_id, d.notebook_id, d.source_id,
    d.title, d.kind, d.filename, d.file_path, d.mime, d.size, d.status, d.error,
    d.chunk_count AS chunks, d.char_count AS chars, d.post_id, d.content_hash,
    d.created_at, d.updated_at
"""

# update_document() keys -> library_documents columns.
_DOC_UPDATE_COLUMNS = {
    "status": "status",
    "error": "error",
    "chunks": "chunk_count",
    "chars": "char_count",
    "source_id": "source_id",
    "title": "title",
    "post_id": "post_id",
}


async def create_document(
    *,
    owner_id: int,
    scope: str,
    course_id: Optional[int],
    notebook_id: str,
    title: str,
    kind: str,
    filename: Optional[str] = None,
    file_path: Optional[str] = None,
    mime: Optional[str] = None,
    size: Optional[int] = None,
    content_hash: Optional[str] = None,
) -> int:
    async with _mariadb_session() as session:
        result = await session.execute(
            text(
                """
                INSERT INTO library_documents
                    (owner_id, scope, room_id, notebook_id, title, kind,
                     filename, file_path, mime, size, status, content_hash)
                VALUES
                    (:owner_id, :scope, :course_id, :notebook_id, :title, :kind,
                     :filename, :file_path, :mime, :size, 'processing', :content_hash)
                """
            ),
            {
                "owner_id": owner_id,
                "scope": scope,
                "course_id": course_id,
                "notebook_id": notebook_id,
                "title": title[:200],
                "kind": kind,
                "filename": (filename or None) and filename[:255],
                "file_path": (file_path or None) and file_path[:512],
                "mime": (mime or None) and mime[:128],
                "size": size,
                "content_hash": content_hash,
            },
        )
        doc_id = int(result.lastrowid)
        if owner_id:
            try:
                from siet_platform.audit import log_action

                await log_action(
                    actor_id=int(owner_id),
                    action="document.upload",
                    target_type="document",
                    target_id=doc_id,
                    detail={"title": title[:100], "kind": kind, "filename": filename, "scope": scope},
                )
            except Exception:
                pass
        return doc_id


async def get_document(doc_id: int) -> Optional[Dict[str, Any]]:
    async with _mariadb_session() as session:
        row = (
            await session.execute(
                text(f"SELECT {_DOC_COLUMNS} FROM library_documents d WHERE d.id = :id"),
                {"id": doc_id},
            )
        ).first()
    return _row(row) if row else None


async def update_document(doc_id: int, **fields: Any) -> None:
    if not fields:
        return
    sets = {k: v for k, v in fields.items() if k in _DOC_UPDATE_COLUMNS}
    if not sets:
        return
    assignments = ", ".join(f"{_DOC_UPDATE_COLUMNS[k]} = :{k}" for k in sets)
    async with _mariadb_session() as session:
        await session.execute(
            text(f"UPDATE library_documents SET {assignments} WHERE id = :id"),
            {**sets, "id": doc_id},
        )


async def can_read_document(user: User, doc: Dict[str, Any]) -> bool:
    """
    Personal documents: their owner. Course documents: anyone for a public room,
    members (and the people running it) for a private room, admins always.
    """
    if int(doc.get("owner_id") or 0) == int(user.id or 0) or is_admin(user):
        return True
    if doc.get("scope") != SCOPE_COURSE:
        return False
    if not doc.get("room_id"):
        return True
    room = await get_course(int(doc["room_id"]))
    return bool(room) and await can_read_room(user, room)


# SQL twin of can_read_document for list queries (aliases: library_documents d,
# LEFT JOIN rooms c). Parameters: :uid, :is_admin.
_DOC_READABLE_SQL = """
    (
        :is_admin = 1
        OR d.owner_id = :uid
        OR (d.scope = 'course' AND (
                d.room_id IS NULL OR COALESCE(c.is_private, 0) = 0 OR c.created_by = :uid
                OR EXISTS(SELECT 1 FROM room_members vm
                           WHERE vm.room_id = d.room_id AND vm.user_id = :uid)))
    )
"""


async def managed_room_ids(user: User) -> Optional[set[int]]:
    """Rooms this user runs (owner or TA); ``None`` = every room (admin)."""
    if is_admin(user):
        return None
    uid = int(user.id or 0)
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id FROM rooms WHERE created_by = :uid
                    UNION
                    SELECT room_id FROM room_members WHERE user_id = :uid AND role = 'ta'
                    """
                ),
                {"uid": uid},
            )
        ).all()
    return {int(r[0]) for r in rows}


def can_manage_document(
    user: User, doc: Dict[str, Any], managed_rooms: Optional[set[int]] = None
) -> bool:
    """
    The uploader and admins always; the teacher/TA of the room for course
    documents, so a course owner can clean up material a colleague left behind.
    ``managed_rooms`` comes from :func:`managed_room_ids` (``None`` = admin).
    """
    if int(doc.get("owner_id") or 0) == int(user.id or 0) or is_admin(user):
        return True
    if doc.get("scope") != SCOPE_COURSE or not doc.get("course_id"):
        return False
    if managed_rooms is None:
        return False
    return int(doc["course_id"]) in managed_rooms


async def list_documents_by_ids(user: User, ids: Sequence[int]) -> List[Dict[str, Any]]:
    clean = [int(i) for i in ids][:MAX_PICKED_SOURCES]
    if not clean:
        return []
    placeholders = ", ".join(f":id{i}" for i in range(len(clean)))
    params: Dict[str, Any] = {f"id{i}": v for i, v in enumerate(clean)}
    params.update({"uid": int(user.id or 0), "is_admin": 1 if is_admin(user) else 0})
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT {_DOC_COLUMNS} FROM library_documents d
                      LEFT JOIN rooms c ON c.id = d.room_id
                     WHERE d.id IN ({placeholders}) AND d.status = 'ready'
                       AND {_DOC_READABLE_SQL}
                    """
                ),
                params,
            )
        ).all()
    return [_row(r) for r in rows]


async def list_documents(
    user: User,
    *,
    scope: Optional[str] = None,
    course_id: Optional[int] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """List documents the caller may read, newest first (private rooms: members only)."""
    uid = int(user.id or 0)
    where = [_DOC_READABLE_SQL]
    params: Dict[str, Any] = {"uid": uid, "is_admin": 1 if is_admin(user) else 0, "limit": int(limit)}
    if scope in (SCOPE_COURSE, SCOPE_PERSONAL):
        where.append("d.scope = :scope")
        params["scope"] = scope
    if course_id:
        where.append("d.room_id = :course_id")
        params["course_id"] = course_id

    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT {_DOC_COLUMNS}, c.code AS course_code, c.name AS course_name,
                           u.username AS owner_username, u.display_name AS owner_display_name,
                           u.role AS owner_role
                      FROM library_documents d
                      LEFT JOIN rooms c ON c.id = d.room_id
                      LEFT JOIN users u ON u.id = d.owner_id
                     WHERE {" AND ".join(where)}
                     ORDER BY d.id DESC
                     LIMIT :limit
                    """
                ),
                params,
            )
        ).all()
    return [_row(r) for r in rows]


DOCUMENT_STATUSES = ("processing", "ready", "failed")


async def admin_list_documents(
    *,
    query: Optional[str] = None,
    status: Optional[str] = None,
    scope: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    """
    Every library document in the workspace, personal ones included, for the
    admin console: what it is, whose it is and whether it was indexed. Never its
    content, and not where the file sits on disk.
    """
    where: List[str] = []
    params: Dict[str, Any] = {"limit": int(limit), "offset": int(offset)}
    if query and query.strip():
        where.append("(d.title LIKE :q OR d.filename LIKE :q OR u.username LIKE :q OR c.code LIKE :q)")
        params["q"] = f"%{query.strip()}%"
    if status in DOCUMENT_STATUSES:
        where.append("d.status = :status")
        params["status"] = status
    if scope in (SCOPE_COURSE, SCOPE_PERSONAL):
        where.append("d.scope = :scope")
        params["scope"] = scope
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    joins = """
          FROM library_documents d
          LEFT JOIN rooms c ON c.id = d.room_id
          LEFT JOIN users u ON u.id = d.owner_id
    """
    async with _mariadb_session() as session:
        total = (await session.execute(text(f"SELECT COUNT(*) {joins} {clause}"), params)).scalar()
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT d.id, d.title, d.kind, d.filename, d.mime, d.size, d.scope, d.status, d.error,
                           d.chunk_count AS chunks, d.char_count AS chars, d.created_at, d.updated_at,
                           d.room_id AS course_id, c.code AS course_code, c.name AS course_name,
                           d.owner_id, u.username AS owner_username,
                           u.display_name AS owner_display_name, u.role AS owner_role
                      {joins} {clause}
                     ORDER BY d.id DESC
                     LIMIT :limit OFFSET :offset
                    """
                ),
                params,
            )
        ).all()
        by_status = (
            await session.execute(
                text("SELECT status, COUNT(*) AS n FROM library_documents GROUP BY status")
            )
        ).all()
    counts = {name: 0 for name in DOCUMENT_STATUSES}
    for r in by_status:
        counts[r._mapping["status"]] = int(r._mapping["n"] or 0)
    return {
        "items": [_row(r) for r in rows],
        "total": int(total or 0),
        "offset": int(offset),
        "by_status": counts,
    }


async def source_metadata(source_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    """
    ``{source id: {title, scope, room_code}}`` for the sources that are uploaded
    library documents. Used to say where a cited passage came from (a course
    library or somebody's private file); a source with no row here belongs to a
    notebook shared by staff.
    """
    ids = list(dict.fromkeys(str(s) for s in source_ids if s))
    if not ids:
        return {}
    placeholders = ", ".join(f":s{i}" for i in range(len(ids)))
    params = {f"s{i}": value for i, value in enumerate(ids)}
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT d.source_id, d.title, d.scope, c.code AS room_code
                      FROM library_documents d
                      LEFT JOIN rooms c ON c.id = d.room_id
                     WHERE d.source_id IN ({placeholders})
                    """
                ),
                params,
            )
        ).all()
    return {
        str(r._mapping["source_id"]): {
            "title": r._mapping["title"],
            "scope": r._mapping["scope"],
            "room_code": r._mapping["room_code"],
        }
        for r in rows
    }


async def library_stats(user: User) -> Dict[str, int]:
    uid = int(user.id or 0)
    async with _mariadb_session() as session:
        row = (
            await session.execute(
                text(
                    """
                    SELECT
                      (SELECT COUNT(*) FROM library_documents WHERE scope='course' AND status='ready') AS course_docs,
                      (SELECT COUNT(*) FROM library_documents WHERE owner_id=:uid AND scope='personal') AS my_docs,
                      (SELECT COUNT(*) FROM library_documents WHERE owner_id=:uid AND status='processing') AS processing
                    """
                ),
                {"uid": uid},
            )
        ).first()
    if not row:
        return {"course_docs": 0, "my_docs": 0, "processing": 0}
    return {
        "course_docs": int(row.course_docs or 0),
        "my_docs": int(row.my_docs or 0),
        "processing": int(row.processing or 0),
    }


# ---------------------------------------------------------------------------
# Upload handling
# ---------------------------------------------------------------------------


def safe_filename(name: str) -> str:
    base = os.path.basename(name or "document")
    base = re.sub(r"[^\w.\-]+", "_", base, flags=re.UNICODE).strip("._") or "document"
    return base[:120]


def validate_extension(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_EXT:
        raise LibraryError(
            f"ไม่รองรับไฟล์ชนิด {ext or '(ไม่ทราบชนิด)'} – รองรับเอกสาร (PDF, Word, PowerPoint, Excel, CSV, "
            "Markdown, text) และสื่อ (รูป PNG/JPG/GIF/WebP, วิดีโอ MP4/WebM, ZIP)"
        )
    return ext


def is_media_ext(ext: str) -> bool:
    """Media is stored and served, never extracted or embedded."""
    return (ext or "").lower() in MEDIA_EXT


def upload_limit_bytes(ext: str) -> int:
    mb = MAX_MEDIA_UPLOAD_MB if is_media_ext(ext) else MAX_UPLOAD_MB
    return mb * 1024 * 1024


def check_signature(path: str, ext: str) -> Optional[str]:
    """
    Make sure the bytes match the extension (a .pdf that is really an .exe is
    refused). Returns the detected MIME type when one is known.
    """
    import filetype

    ext = (ext or "").lower()
    with open(path, "rb") as fh:
        head = fh.read(8192)
    kind = filetype.guess(head)
    detected = kind.mime if kind else None
    expected = _EXPECTED_FAMILY.get(ext)
    if expected is not None:
        if detected not in expected:
            raise LibraryError(
                f"เนื้อหาไฟล์ไม่ตรงกับนามสกุล {ext} (ตรวจพบ {detected or 'ชนิดที่ไม่รู้จัก'}) "
                "กรุณาอัปโหลดไฟล์ต้นฉบับ"
            )
        return detected
    if ext in _TEXT_EXT:
        if b"\x00" in head:
            raise LibraryError(f"ไฟล์ {ext} นี้ไม่ใช่ไฟล์ข้อความ")
        try:
            head.decode("utf-8")
        except UnicodeDecodeError:
            try:
                head.decode("cp874")   # Thai Windows text files
            except UnicodeDecodeError:
                raise LibraryError(f"อ่านไฟล์ {ext} นี้เป็นข้อความไม่ได้ (encoding ไม่รองรับ)")
        return None
    return detected


async def save_upload(upload: Any, path: str, limit: int) -> tuple[int, str]:
    """
    Stream an UploadFile to disk without blocking the event loop.
    Returns ``(size, md5)``; removes the partial file and raises when the limit
    is passed.
    """
    import anyio

    size = 0
    digest = hashlib.md5()
    async with await anyio.open_file(path, "wb") as fh:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                await fh.aclose()
                os.remove(path)
                raise LibraryError(f"ไฟล์ใหญ่เกิน {limit // (1024 * 1024)} MB")
            digest.update(chunk)
            await fh.write(chunk)
    return size, digest.hexdigest()


def storage_path(filename: str) -> str:
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    return os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}_{safe_filename(filename)}")


# ---------------------------------------------------------------------------
# Ingestion (extract → Source → chunk → embed)
# ---------------------------------------------------------------------------


async def _extract_text(doc: Dict[str, Any]) -> tuple[str, str]:
    """Return ``(title, text)`` extracted from the document's payload."""
    from content_core import ContentCoreError, extract_content

    kind = doc.get("kind")
    if kind == "text":
        # Pasted text is handed to ingest_document() directly via raw_text.
        raise LibraryError("เนื้อหาว่างเปล่า")

    # content-core 2.x: keyword-only arguments, and failures raise instead of
    # returning a title="Error" result.
    try:
        if kind == "url":
            processed = await extract_content(url=doc["file_path"])
        else:
            processed = await extract_content(file_path=doc["file_path"])
    except ContentCoreError as exc:
        logger.warning(f"library: extraction failed for document {doc.get('id')}: {exc}")
        raise LibraryError(
            "อ่านเนื้อหาจากไฟล์/ลิงก์นี้ไม่ได้ ลองไฟล์อื่นหรือแปลงเป็น PDF ที่มีข้อความ"
        ) from exc
    content = (processed.content or "").strip()
    if not content:
        raise LibraryError(
            "ไม่พบข้อความในเอกสารนี้ (ถ้าเป็น PDF สแกนต้องทำ OCR ก่อน)"
        )
    title = doc["title"] or processed.title or "เอกสาร"
    return title, content[:MAX_TEXT_CHARS]


async def ingest_document(doc_id: int, raw_text: Optional[str] = None) -> None:
    """
    Extract, persist and embed one library document.

    Safe to run as a FastAPI background task: every failure is written back to
    ``library_documents.status='failed'`` with a user-facing message.
    """
    doc = await get_document(doc_id)
    if not doc:
        logger.warning(f"library: document {doc_id} vanished before ingestion")
        return
    usage.set_context(feature="ingest", user_id=doc.get("owner_id"))

    ext = os.path.splitext(doc.get("filename") or "")[1].lower()
    if doc.get("kind") == "file" and is_media_ext(ext):
        # Nothing to read: the file is the content. Served by /download only.
        await update_document(doc_id, status="ready", chunks=0, chars=0, error=None)
        logger.info(f"library: media document {doc_id} stored ({ext})")
        return

    # A retry must not leave the previous Source + embeddings behind.
    if doc.get("source_id"):
        await _discard_source(str(doc["source_id"]))
        await update_document(doc_id, source_id=None, chunks=0)

    try:
        if raw_text is not None:
            title, content = doc["title"], raw_text.strip()[:MAX_TEXT_CHARS]
            if not content:
                raise LibraryError("เนื้อหาว่างเปล่า")
        else:
            title, content = await _extract_text(doc)

        source = Source(
            title=title,
            topics=[],
            asset=Asset(
                url=doc["file_path"] if doc["kind"] == "url" else None,
                file_path=doc["file_path"] if doc["kind"] == "file" else None,
            ),
            full_text=content,
            owner_id=(
                f"course:{doc['course_id']}"
                if doc["scope"] == SCOPE_COURSE
                else str(doc["owner_id"])
            ),
        )
        await source.save()
        await source.add_to_notebook(doc["notebook_id"])
        await update_document(doc_id, source_id=str(source.id), chars=len(content))

        chunks_created = await _embed_source(str(source.id), content, doc["file_path"])
        await update_document(doc_id, status="ready", chunks=chunks_created, error=None)
        logger.info(
            f"library: document {doc_id} ready – source {source.id}, {chunks_created} chunks"
        )
    except LibraryError as exc:
        await update_document(doc_id, status="failed", error=str(exc)[:500])
        logger.warning(f"library: document {doc_id} failed – {exc}")
    except Exception as exc:  # noqa: BLE001 - surface everything to the user
        await update_document(
            doc_id, status="failed", error=f"ประมวลผลไม่สำเร็จ: {exc}"[:500]
        )
        logger.exception(f"library: document {doc_id} failed unexpectedly")


async def _embed_source(source_id: str, content: str, file_path: Optional[str]) -> int:
    """Chunk + embed a source in-process (mirrors the embed_source command)."""
    from siet_core.utils.chunking import chunk_text, detect_content_type
    from siet_core.utils.embedding import generate_embeddings

    await repo_query(
        "DELETE source_embedding WHERE source = $source_id",
        {"source_id": ensure_record_id(source_id)},
    )
    content_type = detect_content_type(content, file_path)
    chunks = chunk_text(content, content_type=content_type)
    if not chunks:
        raise LibraryError("แบ่งเนื้อหาเป็นชิ้นไม่ได้")

    embeddings = await generate_embeddings(chunks)
    if len(embeddings) != len(chunks):
        raise LibraryError("สร้าง embedding ไม่ครบทุกชิ้น ลองใหม่อีกครั้ง")

    await repo_insert(
        "source_embedding",
        [
            {
                "source": ensure_record_id(source_id),
                "order": idx,
                "content": chunk,
                "embedding": embedding,
            }
            for idx, (chunk, embedding) in enumerate(zip(chunks, embeddings))
        ],
    )
    # Touched once the chunks are searchable: KMITL RAG AI's answer cache keys on
    # each notebook's latest source change, so answers given while this source was
    # still being embedded are not reused afterwards.
    await repo_query(
        "UPDATE $source_id SET updated = time::now()",
        {"source_id": ensure_record_id(source_id)},
    )
    return len(chunks)


async def _discard_source(source_id: str) -> None:
    """Delete a Source and its embeddings; tolerant of it already being gone."""
    try:
        await repo_query(
            "DELETE source_embedding WHERE source = $source_id",
            {"source_id": ensure_record_id(source_id)},
        )
        source = await Source.get(source_id)
        if source:
            await source.delete()
    except Exception as exc:
        logger.warning(f"library: could not delete source {source_id}: {exc}")


async def _file_still_referenced(path: str, except_doc_id: int) -> bool:
    """Older uploads shared one file between a document and its feed post."""
    async with _mariadb_session() as session:
        posts = (
            await session.execute(
                text("SELECT 1 FROM posts WHERE attachment_path = :p LIMIT 1"), {"p": path}
            )
        ).first()
        docs = (
            await session.execute(
                text("SELECT 1 FROM library_documents WHERE file_path = :p AND id <> :id LIMIT 1"),
                {"p": path, "id": except_doc_id},
            )
        ).first()
    return bool(posts or docs)


async def reap_stuck_documents(max_age_minutes: int = PROCESSING_TIMEOUT_MINUTES) -> int:
    """
    Startup sweep: ingestion runs as a background task, so an API restart loses
    whatever was mid-flight. Those rows would say "processing" forever; mark
    them failed with a retry hint instead. Returns how many were touched.
    """
    async with _mariadb_session() as session:
        result = await session.execute(
            text(
                """
                UPDATE library_documents
                   SET status = 'failed',
                       error = 'ประมวลผลค้างนานเกินไป (เซิร์ฟเวอร์อาจรีสตาร์ตระหว่างทาง) กดลองใหม่ได้'
                 WHERE status = 'processing'
                   AND COALESCE(updated_at, created_at) < UTC_TIMESTAMP() - INTERVAL :minutes MINUTE
                """
            ),
            {"minutes": int(max_age_minutes)},
        )
    count = int(result.rowcount or 0)
    if count:
        logger.warning(f"library: {count} document(s) stuck in processing marked failed")
    return count


async def delete_document(doc: Dict[str, Any]) -> None:
    """Remove the document, its Source, embeddings and uploaded file."""
    source_id = doc.get("source_id")
    if source_id:
        await _discard_source(str(source_id))

    path = doc.get("file_path")
    if doc.get("kind") == "file" and path and os.path.isfile(path):
        if await _file_still_referenced(path, int(doc.get("id") or 0)):
            logger.info(f"library: keeping {path}, a post or another document still uses it")
        else:
            try:
                os.remove(path)
            except OSError as exc:
                logger.warning(f"library: could not remove file {path}: {exc}")

    async with _mariadb_session() as session:
        await session.execute(
            text("DELETE FROM library_documents WHERE id = :id"), {"id": doc["id"]}
        )


async def purge_course_library(course: Dict[str, Any]) -> Dict[str, int]:
    """
    Admin hard delete of a room: every course document (file, Source and
    embeddings) and the notebook that backed the course library. Owners never
    reach this - they archive - so nothing here needs to be reversible.
    """
    removed = {"documents": 0, "notebooks": 0}
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT {_DOC_COLUMNS}
                      FROM library_documents d
                     WHERE d.room_id = :cid AND d.scope = 'course'
                    """
                ),
                {"cid": course["id"]},
            )
        ).all()
    for r in rows:
        await delete_document(_row(r))
        removed["documents"] += 1

    notebook_id = course.get("notebook_id")
    if notebook_id:
        try:
            notebook = await Notebook.get(str(notebook_id))
            if notebook:
                await notebook.delete(delete_exclusive_sources=True)
                removed["notebooks"] = 1
        except Exception as exc:
            logger.warning(f"library: could not delete course notebook {notebook_id}: {exc}")
    logger.info(f"library: purged course {course.get('code')}: {removed}")
    return removed


# ---------------------------------------------------------------------------
# Document search (4.3.3): meaning-based, inside what the viewer may read
# ---------------------------------------------------------------------------

SEARCH_CACHE_TTL = 300


async def _searchable_notebooks(
    user: User, *, course_id: Optional[int] = None, category_id: Optional[int] = None
) -> List[str]:
    """
    Notebooks whose documents this user may read: the course libraries of
    readable rooms (public, or private ones they belong to), narrowed by room /
    category when asked, plus their own personal library.
    """
    readable = await room_ids_readable_by(user)
    where = ["c.library_notebook_id IS NOT NULL", "c.status = 'active'"]
    params: Dict[str, Any] = {}
    if course_id:
        where.append("c.id = :course_id")
        params["course_id"] = int(course_id)
    if category_id:
        where.append("c.category_id = :category_id")
        params["category_id"] = int(category_id)
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(f"SELECT c.id, c.library_notebook_id FROM rooms c WHERE {' AND '.join(where)}"),
                params,
            )
        ).all()
    ids = [str(r[1]) for r in rows if readable is None or int(r[0]) in readable]
    if not course_id and not category_id and user.library_notebook_id:
        ids.append(str(user.library_notebook_id))
    return list(dict.fromkeys(ids))


async def search_documents(
    user: User,
    query: str,
    *,
    course_id: Optional[int] = None,
    category_id: Optional[int] = None,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """
    Library documents about ``query``: a cosine search over the chunks of every
    notebook the viewer may read (same vectors the RAG uses), folded back to
    one row per document with its best-matching passage, plus plain title
    matches so a document is found even before it is embedded.

    Results are cached for five minutes per (viewer-scope, filters, query).
    """
    from siet_platform.cache.service import cache_service
    from siet_platform.retrieval import search_in_notebooks

    q = " ".join((query or "").split())
    if not q:
        return []
    notebook_ids = await _searchable_notebooks(user, course_id=course_id, category_id=category_id)
    cache_key = "search:docs:v1:" + hashlib.sha1(
        json.dumps([sorted(notebook_ids), int(user.id or 0), q.lower(), int(limit)], ensure_ascii=False).encode()
    ).hexdigest()
    try:
        cached = await cache_service.get_json(cache_key)
        if isinstance(cached, list):
            return cached
    except Exception as exc:  # cache is a convenience, never a dependency
        logger.debug(f"document search cache read skipped: {exc}")

    by_source: Dict[str, Dict[str, Any]] = {}
    if notebook_ids:
        try:
            hits = await search_in_notebooks(q, notebook_ids, results=max(int(limit) * 3, 12), include_notes=False)
        except Exception as exc:
            logger.warning(f"document search: retrieval failed, falling back to titles: {exc}")
            hits = []
        for h in hits:
            sid = str(h.get("id") or "")
            if sid and sid not in by_source:
                by_source[sid] = {"similarity": float(h.get("similarity") or 0.0), "snippet": (h.get("content") or "")[:280]}

    uid, admin = int(user.id or 0), 1 if is_admin(user) else 0
    params: Dict[str, Any] = {"uid": uid, "is_admin": admin, "q": "%" + q.replace("%", "\\%").replace("_", "\\_") + "%", "limit": int(limit) * 2}
    source_clause = ""
    if by_source:
        placeholders = ", ".join(f":s{i}" for i in range(len(by_source)))
        params.update({f"s{i}": sid for i, sid in enumerate(by_source)})
        source_clause = f"OR d.source_id IN ({placeholders})"
    scope_where = []
    if course_id:
        scope_where.append("d.room_id = :course_id")
        params["course_id"] = int(course_id)
    if category_id:
        scope_where.append("c.category_id = :category_id")
        params["category_id"] = int(category_id)
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT {_DOC_COLUMNS}, c.code AS course_code, c.name AS course_name,
                           u.username AS owner_username, u.display_name AS owner_display_name,
                           u.role AS owner_role
                      FROM library_documents d
                      LEFT JOIN rooms c ON c.id = d.room_id
                      LEFT JOIN users u ON u.id = d.owner_id
                     WHERE {_DOC_READABLE_SQL}
                       AND d.status = 'ready'
                       AND (d.title LIKE :q OR d.filename LIKE :q {source_clause})
                       {"AND " + " AND ".join(scope_where) if scope_where else ""}
                     LIMIT :limit
                    """
                ),
                params,
            )
        ).all()
    docs = [_row(r) for r in rows]
    for d in docs:
        hit = by_source.get(str(d.get("source_id") or ""))
        d["similarity"] = hit["similarity"] if hit else None
        d["snippet"] = hit["snippet"] if hit else None
        d["match"] = "semantic" if hit else "title"
    docs.sort(key=lambda d: (d["similarity"] is None, -(d["similarity"] or 0.0), -(d.get("id") or 0)))
    result = docs[: int(limit)]
    try:
        await cache_service.set_json(cache_key, result, ttl=SEARCH_CACHE_TTL)
    except Exception as exc:
        logger.debug(f"document search cache write skipped: {exc}")
    return result



async def purge_user_library(user_id: int) -> Dict[str, int]:
    """
    Before an account is deleted: remove the person's personal documents
    (files, Sources, embeddings) and their personal notebook; hand their
    course documents to the room's owner so course material survives the
    teacher who uploaded it, or delete them when the room has no owner.
    """
    removed = {"personal_documents": 0, "course_documents_reassigned": 0, "course_documents_deleted": 0, "notebooks": 0}
    async with _mariadb_session() as session:
        rows = (
            await session.execute(
                text(
                    f"""
                    SELECT {_DOC_COLUMNS}, c.created_by AS room_owner_id
                      FROM library_documents d
                      LEFT JOIN rooms c ON c.id = d.room_id
                     WHERE d.owner_id = :uid
                    """
                ),
                {"uid": int(user_id)},
            )
        ).all()
        notebook_row = (
            await session.execute(
                text("SELECT library_notebook_id FROM users WHERE id = :uid"), {"uid": int(user_id)}
            )
        ).first()
    docs = [_row(r) for r in rows]
    for d in docs:
        new_owner = d.get("room_owner_id")
        if d.get("scope") == SCOPE_COURSE and new_owner and int(new_owner) != int(user_id):
            async with _mariadb_session() as session:
                await session.execute(
                    text("UPDATE library_documents SET owner_id = :owner WHERE id = :id"),
                    {"owner": int(new_owner), "id": d["id"]},
                )
            removed["course_documents_reassigned"] += 1
            continue
        await delete_document(d)
        removed["personal_documents" if d.get("scope") != SCOPE_COURSE else "course_documents_deleted"] += 1

    notebook_id = notebook_row[0] if notebook_row else None
    if notebook_id:
        try:
            notebook = await Notebook.get(str(notebook_id))
            if notebook:
                await notebook.delete(delete_exclusive_sources=True)
                removed["notebooks"] = 1
        except Exception as exc:
            logger.warning(f"library: could not delete personal notebook {notebook_id}: {exc}")
    logger.info(f"library: purged library of user {user_id}: {removed}")
    return removed
