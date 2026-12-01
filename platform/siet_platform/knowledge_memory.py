"""
Persistent Knowledge Memory for SIET Space agents (AI Roadmap & KMITL RAG AI).

Allows agents to:
1. Remember verified research findings, deep document blueprints (e.g., full
   curriculum structure extracted from a 260-page PDF), and verified web facts
   into shared/course notebooks as embedded ``Note`` (and ``SourceInsight``)
   records so future users asking in a similar context retrieve them directly.
2. Read, structure, and ingest additional information supplied by a user/staff
   or discovered by an agent so both KMITL RAG AI and AI Roadmap can draw on it.

Privacy invariant:
Personal/private notebooks and personal uploads are NEVER treated as shared
memory targets unless the caller explicitly requests ``allow_personal=True``
for the owner's own notebook.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Dict, List, Optional, Sequence

from loguru import logger

from siet_core.database.repository import ensure_record_id, repo_query
from siet_core.domain.notebook import Note, Source

MEMORY_TITLE_PREFIX = "[AI Memory]"
MAX_MEMORY_CHARS = int(os.getenv("AI_MEMORY_MAX_CHARS", "24000") or 24000)
MEMORY_ENABLED = os.getenv("AI_MEMORY_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")

_STRUCTURER_SYSTEM_PROMPT = (
    "You are a precise knowledge curator for KMITL (SIET Space). "
    "Read the provided supplementary information and organize it into a clear, "
    "comprehensive Markdown knowledge note so future AI queries can retrieve exact facts. "
    "Preserve EVERY factual detail: course codes, course titles, credit numbers, "
    "academic years, semesters, requirements, dates, links, and definitions. "
    "Never invent facts that are not in the input. Start directly with the structured note."
)


def _clean_text(text: Any, limit: int = MAX_MEMORY_CHARS) -> str:
    value = str(text or "").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def memory_fingerprint(title: str, content: str) -> str:
    """Stable short hash used to avoid saving duplicate AI memory notes."""
    norm = re.sub(r"\s+", " ", f"{title}\n{content}".strip().lower())
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def _personal_prefix() -> str:
    try:
        from siet_platform import library

        return str(getattr(library, "PERSONAL_NOTEBOOK_PREFIX", "คลังส่วนตัว"))
    except Exception:
        return "คลังส่วนตัว"


async def _personal_notebook_ids(notebook_ids: Sequence[str]) -> set[str]:
    """Identify which of ``notebook_ids`` are private/personal libraries."""
    ids = [str(n) for n in dict.fromkeys(notebook_ids or []) if n]
    if not ids:
        return set()
    personal: set[str] = set()
    prefix = _personal_prefix()

    # 1. Check SurrealDB notebook names / visibility
    try:
        rows = await repo_query(
            "SELECT id, name, visibility FROM notebook WHERE id IN $ids",
            {"ids": [ensure_record_id(n) for n in ids]},
        )
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            nb_id = str(row.get("id") or "")
            name = str(row.get("name") or "")
            visibility = str(row.get("visibility") or "").lower()
            if name.startswith(prefix) or visibility == "private":
                personal.add(nb_id)
    except Exception as exc:
        logger.debug(f"knowledge_memory: notebook visibility check skipped: {exc}")

    # 2. Check MariaDB users.library_notebook_id (authoritative personal notebooks)
    try:
        from sqlalchemy import text
        from siet_platform.library import _mariadb_session

        placeholders = ", ".join(f":n{i}" for i in range(len(ids)))
        async with _mariadb_session() as session:
            rows = (
                await session.execute(
                    text(
                        f"SELECT library_notebook_id FROM users "
                        f"WHERE library_notebook_id IN ({placeholders})"
                    ),
                    {f"n{i}": v for i, v in enumerate(ids)},
                )
            ).all()
        for r in rows or []:
            if r and r[0]:
                personal.add(str(r[0]))
    except Exception as exc:
        logger.debug(f"knowledge_memory: mariadb personal check skipped: {exc}")

    return personal


async def filter_shared_notebooks(
    notebook_ids: Sequence[str],
    *,
    personal_notebook_id: Optional[str] = None,
) -> List[str]:
    """Return only non-personal (course / staff shared) notebook IDs."""
    ids = [str(n) for n in dict.fromkeys(notebook_ids or []) if n]
    if not ids:
        return []
    personal = await _personal_notebook_ids(ids)
    if personal_notebook_id:
        personal.add(str(personal_notebook_id))
    return [n for n in ids if n not in personal]


async def is_shared_scope(
    notebook_ids: Sequence[str],
    *,
    source_ids: Optional[Sequence[str]] = None,
    personal_notebook_id: Optional[str] = None,
    include_personal: bool = False,
) -> bool:
    """
    True only when the entire scope consists of shared/course knowledge
    (no personal library notebooks and no personal documents).
    """
    if include_personal:
        return False
    ids = [str(n) for n in dict.fromkeys(notebook_ids or []) if n]
    if not ids:
        return False
    shared = await filter_shared_notebooks(ids, personal_notebook_id=personal_notebook_id)
    if len(shared) != len(ids):
        return False

    if source_ids:
        try:
            from siet_platform import library

            meta = await library.source_metadata(list(source_ids))
            for info in (meta or {}).values():
                if isinstance(info, dict) and info.get("scope") == "personal":
                    return False
        except Exception as exc:
            logger.debug(f"knowledge_memory: source_metadata check skipped: {exc}")
    return True


async def _find_existing_memory_note(notebook_id: str, marker: str, title: str) -> Optional[str]:
    """Check if an AI memory note with the same marker or title already exists in the notebook."""
    try:
        rows = await repo_query(
            """
            SELECT id, title, content FROM note
             WHERE id IN (SELECT VALUE in FROM artifact WHERE out = $nb)
               AND note_type = 'ai'
             LIMIT 100
            """,
            {"nb": ensure_record_id(notebook_id)},
        )
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            if marker in str(row.get("content") or "") or str(row.get("title") or "").strip() == title:
                return str(row.get("id") or "")
    except Exception as exc:
        logger.debug(f"knowledge_memory: dedupe check skipped: {exc}")
    return None


async def _embed_note_inline(note_id: str, content: str) -> bool:
    """Best-effort inline embedding so a newly saved memory note is searchable immediately."""
    try:
        from siet_core.utils.embedding import generate_embedding

        vector = await generate_embedding(content[:8000])
        if isinstance(vector, list) and vector:
            await repo_query(
                "UPDATE $id SET embedding = $emb",
                {"id": ensure_record_id(note_id), "emb": vector},
            )
            return True
    except Exception as exc:
        logger.debug(f"knowledge_memory: inline note embedding skipped: {exc}")
    return False


async def _attach_source_insight(source_id: str, insight_type: str, content: str) -> bool:
    """Attach an embedded insight directly to a source so single-file picks also retrieve it."""
    try:
        src = await Source.get(source_id)
        if src:
            await src.add_insight(insight_type, content)
            return True
    except Exception as exc:
        logger.debug(f"knowledge_memory: source.add_insight command unavailable ({exc}); writing directly")

    # Direct SurrealDB fallback (e.g. when surreal-commands worker is not registered in-process)
    try:
        vector: Optional[List[float]] = None
        try:
            from siet_core.utils.embedding import generate_embedding

            vector = await generate_embedding(content[:8000])
        except Exception:
            vector = None
        await repo_query(
            """
            CREATE source_insight SET
                source = $src,
                insight_type = $itype,
                content = $content,
                embedding = $emb
            """,
            {
                "src": ensure_record_id(source_id),
                "itype": insight_type,
                "content": content,
                "emb": vector,
            },
        )
        return True
    except Exception as exc:
        logger.debug(f"knowledge_memory: direct source_insight write failed: {exc}")
    return False


async def remember_knowledge(
    *,
    title: str,
    content: str,
    notebook_ids: Optional[Sequence[str]] = None,
    source_ids: Optional[Sequence[str]] = None,
    kind: str = "agent_memory",
    allow_personal: bool = False,
    personal_notebook_id: Optional[str] = None,
    attach_insight: bool = False,
) -> Dict[str, Any]:
    """
    Persist verified/structured knowledge into SurrealDB so future RAG & Roadmap
    requests in the same scope can retrieve and reuse it.

    Returns ``{"stored": bool, "note_ids": [...], "insight_attached": bool, "skipped_reason": str|None}``.
    Never raises — memory persistence must not break a user-facing response.
    """
    if not MEMORY_ENABLED:
        return {"stored": False, "note_ids": [], "insight_attached": False, "skipped_reason": "disabled"}

    clean_content = _clean_text(content)
    if len(clean_content) < 40:
        return {"stored": False, "note_ids": [], "insight_attached": False, "skipped_reason": "too_short"}

    raw_title = re.sub(r"\s+", " ", str(title or "ข้อมูลสรุปโดย AI")).strip()[:160]
    note_title = raw_title if raw_title.startswith(MEMORY_TITLE_PREFIX) else f"{MEMORY_TITLE_PREFIX} {raw_title}"
    fp = memory_fingerprint(note_title, clean_content)
    marker = f"<!-- ai-memory:{kind}:{fp} -->"
    stored_content = f"{clean_content}\n\n{marker}"

    target_notebooks = list(dict.fromkeys(str(n) for n in (notebook_ids or []) if n))
    if not allow_personal:
        target_notebooks = await filter_shared_notebooks(
            target_notebooks, personal_notebook_id=personal_notebook_id
        )

    saved_note_ids: List[str] = []
    for nb_id in target_notebooks[:3]:  # cap to avoid fan-out across huge scopes
        try:
            existing = await _find_existing_memory_note(nb_id, marker, note_title)
            if existing:
                saved_note_ids.append(existing)
                continue
            note = Note(title=note_title, note_type="ai", content=stored_content)
            await note.save()
            if note.id:
                await note.add_to_notebook(nb_id)
                await _embed_note_inline(str(note.id), clean_content)
                saved_note_ids.append(str(note.id))
        except Exception as exc:
            logger.warning(f"knowledge_memory: failed to save note into {nb_id}: {exc}")

    insight_attached = False
    if attach_insight and source_ids and len(source_ids) == 1:
        insight_label = f"AI Structured Memory · {raw_title[:60]}"
        insight_attached = await _attach_source_insight(str(source_ids[0]), insight_label, clean_content)

    stored = bool(saved_note_ids or insight_attached)
    if stored:
        logger.info(
            f"knowledge_memory: remembered '{raw_title}' (kind={kind}, notes={len(saved_note_ids)}, insight={insight_attached})"
        )
    return {
        "stored": stored,
        "note_ids": saved_note_ids,
        "insight_attached": insight_attached,
        "skipped_reason": None if stored else "no_writable_target",
    }


async def ingest_additional_knowledge(
    *,
    content: str,
    title: Optional[str] = None,
    question: Optional[str] = None,
    notebook_ids: Sequence[str],
    source_ids: Optional[Sequence[str]] = None,
    owner_id: str = "default",
    language: str = "th",
    summarize: bool = True,
    allow_personal: bool = False,
    personal_notebook_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Have an agent read additional information, structure it cleanly while
    preserving every concrete detail, and persist it into knowledge memory so
    both KMITL RAG AI and AI Roadmap can answer from it in the future.
    """
    raw = _clean_text(content)
    if len(raw) < 20:
        return {"stored": False, "structured_content": raw, "note_ids": [], "insight_attached": False, "skipped_reason": "too_short"}

    structured = raw
    if summarize:
        try:
            from siet_platform.ai_helpers import _invoke_chat

            topic_line = f"Topic / Context: {question or title or 'Supplementary Knowledge'}\n"
            prompt = (
                f"{topic_line}"
                f"Output language code: {language}\n\n"
                "Raw additional information to read and structure for long-term retrieval:\n\n"
                f"{raw}"
            )
            reply = await _invoke_chat(
                prompt=prompt,
                system=_STRUCTURER_SYSTEM_PROMPT,
                owner_id=owner_id,
            )
            if isinstance(reply, str) and len(reply.strip()) >= 30:
                structured = _clean_text(reply.strip())
        except Exception as exc:
            logger.warning(f"knowledge_memory: agent structuring skipped, storing raw content: {exc}")

    resolved_title = (title or question or "ข้อมูลเพิ่มเติม").strip()[:140]
    result = await remember_knowledge(
        title=resolved_title,
        content=structured,
        notebook_ids=notebook_ids,
        source_ids=source_ids,
        kind="additional_info",
        allow_personal=allow_personal,
        personal_notebook_id=personal_notebook_id,
        attach_insight=bool(source_ids and len(source_ids) == 1),
    )
    return {
        **result,
        "title": resolved_title,
        "structured_content": structured,
    }


__all__ = [
    "MEMORY_TITLE_PREFIX",
    "memory_fingerprint",
    "filter_shared_notebooks",
    "is_shared_scope",
    "remember_knowledge",
    "ingest_additional_knowledge",
]

