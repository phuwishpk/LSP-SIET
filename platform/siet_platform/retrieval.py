"""
Notebook-scoped retrieval for the SIET Space knowledge library.

The core ships ``fn::vector_search_in_notebook``, but that SurrealQL
function is not present in every deployment (and silently 404s at call time),
which would make a "search only this course" request fall back to searching the
whole workspace — leaking one student's private uploads into another scope.

So scoping is done here with plain queries instead:

1. resolve the notebooks to their linked source ids (``reference``) and note ids
   (``artifact``);
2. run the cosine search restricted to exactly those records.

If a scope resolves to no documents at all we return an empty list, and the
caller decides whether a global fallback is acceptable (it is for "auto", it is
NOT for an explicit course/personal/document scope).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence

from loguru import logger

from siet_core.database.repository import ensure_record_id, repo_query
from siet_core.exceptions import DatabaseOperationError, InvalidInputError

DEFAULT_MIN_SIMILARITY = 0.1

# A source that was embedded more than once leaves identical rows behind (the
# curriculum PDF had every chunk three times). Without over-fetching, "top 3"
# was the same paragraph three times and the model saw a single chunk.
OVERFETCH_FACTOR = 6
MIN_CANDIDATES = 24

_WS_RE = re.compile(r"\s+")


def content_key(text: Any) -> str:
    """Whitespace-insensitive fingerprint of a whole chunk (not just its first line:
    PDF pages share a running header, so a prefix would merge different pages)."""
    return hashlib.sha1(_WS_RE.sub(" ", str(text or "")).strip().encode("utf-8")).hexdigest()


def dedupe_hits(hits: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep the best-scoring copy of each distinct chunk, best first."""
    best: Dict[str, Dict[str, Any]] = {}
    for hit in hits:
        key = content_key(hit.get("content"))
        if key not in best or hit["similarity"] > best[key]["similarity"]:
            best[key] = hit
    return sorted(best.values(), key=lambda h: h["similarity"], reverse=True)


async def notebook_record_ids(notebook_ids: Sequence[str]) -> Dict[str, List[Any]]:
    """Return ``{"sources": [...], "notes": [...]}`` linked to these notebooks."""
    refs = [ensure_record_id(n) for n in notebook_ids if n]
    if not refs:
        return {"sources": [], "notes": []}
    try:
        sources = await repo_query(
            "SELECT VALUE in FROM reference WHERE out IN $nbs", {"nbs": refs}
        )
    except Exception as exc:
        logger.warning(f"scoped retrieval: source lookup failed: {exc}")
        sources = []
    try:
        notes = await repo_query(
            "SELECT VALUE in FROM artifact WHERE out IN $nbs", {"nbs": refs}
        )
    except Exception as exc:
        logger.debug(f"scoped retrieval: note lookup failed: {exc}")
        notes = []
    # SurrealDB returns these as plain strings; comparisons against a
    # record-typed column only match when they are real RecordIDs.
    return {
        "sources": [ensure_record_id(s) for s in (sources or []) if s],
        "notes": [ensure_record_id(n) for n in (notes or []) if n],
    }


QUESTION_EMBEDDING_TTL = 3600


async def question_embedding(query: str) -> List[float]:
    """
    Embed a question, reusing a recent vector for the same text.

    The embedding call is the first thing every question spends on the
    provider; the same question asked twice in an hour (or by two students in
    the same class) should cost it once.
    """
    from siet_platform.cache.service import cache_service
    from siet_core.utils.embedding import generate_embedding

    key = "rag:qemb:v1:" + hashlib.sha1(" ".join(query.split()).lower().encode("utf-8")).hexdigest()
    try:
        cached = await cache_service.get_json(key)
        if isinstance(cached, list) and cached:
            return cached
    except Exception as exc:  # cache is a convenience, never a dependency
        logger.debug(f"question embedding cache read skipped: {exc}")
    vector = await generate_embedding(query)
    try:
        await cache_service.set_json(key, vector, ttl=QUESTION_EMBEDDING_TTL)
    except Exception as exc:
        logger.debug(f"question embedding cache write skipped: {exc}")
    return vector


async def search_in_notebooks(
    query: str,
    notebook_ids: Sequence[str],
    *,
    results: int = 8,
    minimum_score: float = DEFAULT_MIN_SIMILARITY,
    include_notes: bool = True,
    source_ids: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Cosine search restricted to the documents inside ``notebook_ids``.

    ``source_ids`` narrows it further to exactly those sources (they must still
    belong to ``notebook_ids`` — the notebooks are the permission boundary, the
    sources only a filter inside it). Notebook notes are skipped in that mode:
    "answer from this one document" must not quote something else.

    Returns dicts shaped like the rest of the search helpers
    (``id``, ``title``, ``matches``, ``similarity``) so callers can treat the
    result exactly like ``text_search`` / ``vector_search`` output.
    """
    if not query or not notebook_ids:
        return []

    linked = await notebook_record_ids(notebook_ids)
    source_rids, note_ids = linked["sources"], linked["notes"]
    if source_ids is not None:
        wanted = {str(s) for s in source_ids}
        source_rids = [s for s in source_rids if str(s) in wanted]
        note_ids = []
    if not source_rids and not note_ids:
        return []

    embedding = await question_embedding(query)
    hits: List[Dict[str, Any]] = []
    candidates = max(int(results) * OVERFETCH_FACTOR, MIN_CANDIDATES)

    if source_rids:
        params = {
            "ids": source_rids,
            "q": embedding,
            "min": minimum_score,
            "k": candidates,
        }
        try:
            rows = await repo_query(
                """
                SELECT source.id AS id,
                       source.title AS title,
                       content,
                       vector::similarity::cosine(embedding, $q) AS similarity
                  FROM source_embedding
                 WHERE embedding != NONE
                   AND array::len(embedding) = array::len($q)
                   AND source IN $ids
                   AND vector::similarity::cosine(embedding, $q) >= $min
                 ORDER BY similarity DESC
                 LIMIT $k
                """,
                params,
            )
            hits.extend({**r, "kind": "chunk"} for r in rows or [] if isinstance(r, dict))
        except Exception as exc:
            logger.warning(f"scoped retrieval: source_embedding search failed: {exc}")

        try:
            rows = await repo_query(
                """
                SELECT id,
                       insight_type AS title,
                       content,
                       vector::similarity::cosine(embedding, $q) AS similarity
                  FROM source_insight
                 WHERE embedding != NONE
                   AND array::len(embedding) = array::len($q)
                   AND source IN $ids
                   AND vector::similarity::cosine(embedding, $q) >= $min
                 ORDER BY similarity DESC
                 LIMIT $k
                """,
                params,
            )
            hits.extend({**r, "kind": "insight"} for r in rows or [] if isinstance(r, dict))
        except Exception as exc:
            logger.debug(f"scoped retrieval: source_insight search skipped: {exc}")

    if include_notes and note_ids:
        try:
            rows = await repo_query(
                """
                SELECT id, title, content,
                       vector::similarity::cosine(embedding, $q) AS similarity
                  FROM note
                 WHERE embedding != NONE
                   AND array::len(embedding) = array::len($q)
                   AND id IN $ids
                   AND vector::similarity::cosine(embedding, $q) >= $min
                 ORDER BY similarity DESC
                 LIMIT $k
                """,
                {"ids": note_ids, "q": embedding, "min": minimum_score, "k": candidates},
            )
            hits.extend({**r, "kind": "note"} for r in rows or [] if isinstance(r, dict))
        except Exception as exc:
            logger.debug(f"scoped retrieval: note search skipped: {exc}")

    normalised: List[Dict[str, Any]] = []
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        content = hit.get("content")
        normalised.append(
            {
                "id": str(hit.get("id") or ""),
                "title": str(hit.get("title") or "เอกสารในคลังความรู้"),
                "matches": [content] if content else [],
                "content": content,
                "similarity": float(hit.get("similarity") or 0.0),
                "kind": str(hit.get("kind") or "chunk"),
            }
        )
    return dedupe_hits(normalised)[:results]


async def source_summaries(source_ids: Sequence[str], *, limit: int = 2) -> List[Dict[str, Any]]:
    """
    Stored insights (e.g. "Dense Summary") of the given sources, newest first.

    A broad question ("what does this programme teach?") is closest, by cosine,
    to the introduction, not to the pages that answer it. The summary gives the
    model the whole document's outline so it can answer and cite sensibly.
    """
    ids = [ensure_record_id(s) for s in source_ids if s]
    if not ids:
        return []
    try:
        rows = await repo_query(
            # SurrealDB only orders by fields that are part of the selection.
            "SELECT id, insight_type, content, created, source.title AS source_title "
            "FROM source_insight WHERE source IN $ids ORDER BY created DESC LIMIT $k",
            {"ids": ids, "k": int(limit)},
        )
    except Exception as exc:
        logger.warning(f"scoped retrieval: summary lookup failed: {exc}")
        return []
    out: List[Dict[str, Any]] = []
    for row in rows or []:
        content = row.get("content") if isinstance(row, dict) else None
        if not content:
            continue
        label = str(row.get("insight_type") or "สรุปเอกสาร")
        title = str(row.get("source_title") or "").strip()
        out.append(
            {
                "id": str(row.get("id") or ""),
                "title": f"{label} · {title}" if title else label,
                "matches": [content],
                "content": content,
                "similarity": 0.0,
                "kind": "insight",
            }
        )
    return out


_STRUCTURE_MARKERS: tuple[str, ...] = (
    "แผนการศึกษา",
    "ภาคการศึกษา",
    "โครงสร้างหลักสูตร",
    "ชั้นปีที่",
    "ปีที่ 1",
    "ปีที่ 2",
    "ปีที่ 3",
    "ปีที่ 4",
    "ภาคฤดูร้อน",
    "หน่วยกิต",
    "อาชีพ",
    "ชื่อปริญญา",
    "สารบัญ",
    "study plan",
    "curriculum",
    "semester",
    "credit",
    "chapter",
    "บทที่",
)


def _score_bucket(text: str, query_terms: Sequence[str]) -> int:
    low = text.lower()
    score = 0
    for marker in _STRUCTURE_MARKERS:
        if marker in low:
            score += 3
    for term in query_terms:
        if term in low:
            score += 2
    return score


def chunk_full_text(
    source_id: str,
    title: str,
    text: str,
    *,
    chunk_chars: int = 12_000,
    max_chunks: int = 12,
    query: str = "",
) -> List[Dict[str, Any]]:
    """
    Split a source's ``full_text`` into large, section-preserving passages.

    Long structured documents (such as a 260-page curriculum PDF) lose entire
    years/semesters when reduced to top-6 vector chunks. When the document has
    more buckets than ``max_chunks``, prioritises the intro bucket + buckets
    matching structural markers (e.g. แผนการศึกษา, ปีที่ 1–4, ภาคการศึกษา,
    หน่วยกิต) and query keywords, then fills remaining slots evenly across the
    document in original reading order.
    """
    cleaned = str(text or "").strip()
    if not cleaned:
        return []
    chunk_chars = max(1000, int(chunk_chars))
    max_chunks = max(1, int(max_chunks))

    paragraphs = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
    buckets: List[str] = []
    current: List[str] = []
    current_len = 0

    for para in paragraphs:
        # Handle a single huge unbroken block (e.g. PDF extracted without blank lines)
        if len(para) > chunk_chars:
            if current:
                buckets.append("\n\n".join(current))
                current, current_len = [], 0
            for start in range(0, len(para), chunk_chars):
                piece = para[start : start + chunk_chars].strip()
                if piece:
                    buckets.append(piece)
            continue

        added = len(para) + (2 if current else 0)
        if current and current_len + added > chunk_chars:
            buckets.append("\n\n".join(current))
            current, current_len = [para], len(para)
        else:
            current.append(para)
            current_len += added

    if current:
        buckets.append("\n\n".join(current))

    if len(buckets) > max_chunks:
        query_terms = [t for t in re.findall(r"[a-zA-Z0-9\u0e00-\u0e7f]{2,}", str(query or "").lower())][:20]
        picked: set[int] = {0}  # Always keep document intro / overview
        # Reserve up to ~70% of slots for high-signal structural / query-relevant buckets
        # (so e.g. Years 1-4 study plans in a 260-page curriculum are never skipped).
        signal_budget = max(1, int(max_chunks * 0.7))
        scored = [
            (_score_bucket(b, query_terms), idx)
            for idx, b in enumerate(buckets)
            if idx != 0
        ]
        for score, idx in sorted(scored, key=lambda x: (-x[0], x[1])):
            if len(picked) >= signal_budget or score <= 0:
                break
            picked.add(idx)

        # Fill remaining slots evenly across the whole document for global coverage
        remaining_slots = max_chunks - len(picked)
        if remaining_slots > 0:
            step = (len(buckets) - 1) / max(1, max_chunks - 1)
            for i in range(max_chunks):
                if len(picked) >= max_chunks:
                    break
                picked.add(round(i * step))
            for idx in range(len(buckets)):
                if len(picked) >= max_chunks:
                    break
                picked.add(idx)

        buckets = [buckets[i] for i in sorted(picked)]

    total = len(buckets)
    base_title = str(title or "เอกสารในคลังความรู้").strip()
    out: List[Dict[str, Any]] = []
    for idx, content in enumerate(buckets, start=1):
        label = f"{base_title} (ส่วนที่ {idx}/{total})" if total > 1 else base_title
        out.append(
            {
                "id": str(source_id),
                "title": label,
                "matches": [content],
                "content": content,
                "similarity": None,
                "kind": "full_text",
            }
        )
    return out


async def source_full_texts(
    source_ids: Sequence[str],
    *,
    chunk_chars: int = 12_000,
    max_chunks_per_source: int = 12,
    max_total_chars: int = 160_000,
    query: str = "",
) -> List[Dict[str, Any]]:
    """
    Fetch ``full_text`` for the given sources from SurrealDB as structured passages.

    Returns an empty list on missing/empty text or database failure so callers
    can always fall back gracefully to standard chunk retrieval.
    """
    ids = [ensure_record_id(s) for s in dict.fromkeys(source_ids or []) if s]
    if not ids:
        return []
    try:
        rows = await repo_query(
            "SELECT id, title, full_text FROM source WHERE id IN $ids",
            {"ids": ids},
        )
    except Exception as exc:
        logger.warning(f"scoped retrieval: full_text lookup failed: {exc}")
        return []

    by_id: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
        if isinstance(row, dict) and row.get("id"):
            by_id[str(row["id"])] = row

    out: List[Dict[str, Any]] = []
    used_chars = 0
    for raw_id in dict.fromkeys(str(s) for s in (source_ids or []) if s):
        row = by_id.get(raw_id)
        if not row:
            continue
        full_text = str(row.get("full_text") or "").strip()
        if not full_text:
            continue
        remaining = max_total_chars - used_chars
        if remaining < 1000:
            break
        per_source_limit = max(1, min(max_chunks_per_source, remaining // max(1000, chunk_chars) + 1))
        chunks = chunk_full_text(
            raw_id,
            str(row.get("title") or "เอกสารในคลังความรู้"),
            full_text,
            chunk_chars=chunk_chars,
            max_chunks=per_source_limit,
            query=query,
        )
        for chunk in chunks:
            text_len = len(chunk["content"])
            if used_chars + text_len > max_total_chars and out:
                break
            out.append(chunk)
            used_chars += text_len
    return out


async def notebook_source_ids(notebook_ids: Sequence[str], *, limit: int = 5) -> List[str]:
    """Return up to ``limit`` source IDs linked to ``notebook_ids``."""
    linked = await notebook_record_ids(notebook_ids)
    return [str(s) for s in linked.get("sources") or []][: max(0, int(limit))]


async def vector_search_in_notebook(
    keyword: str,
    notebook_id: str,
    results: int = 8,
    source: bool = True,
    note: bool = True,
    minimum_score: float = 0.2,
) -> List[Dict[str, Any]]:
    """
    Perform vector search scoped to a single notebook.

    Resolves the notebook's sources via the reference table and notes via the
    artifact table so that only content belonging to that notebook is searched.

    Args:
        keyword:      The search query text (will be embedded on the fly).
        notebook_id:  SurrealDB record ID string for the notebook.
        results:      Maximum number of results per notebook.
        source:       Include source chunks.
        note:         Include note content.
        minimum_score: Minimum cosine similarity threshold (0-1).

    Returns:
        List of result dicts with keys: id, title, parent_id, similarity, matches.
    """
    if not keyword:
        raise InvalidInputError("Search keyword cannot be empty")
    if not notebook_id:
        raise InvalidInputError("Notebook ID cannot be empty")
    try:
        from siet_core.utils.embedding import generate_embedding

        embed = await generate_embedding(keyword)
        search_results = await repo_query(
            """
            SELECT * FROM fn::vector_search_in_notebook(
                $embed,
                $results,
                $sources,
                $show_notes,
                $min_similarity,
                $notebook_id
            );
            """,
            {
                "embed": embed,
                "results": results,
                "sources": source,
                "show_notes": note,
                "min_similarity": minimum_score,
                "notebook_id": ensure_record_id(notebook_id),
            },
        )
        return search_results or []
    except Exception as e:
        logger.error(
            f"Error performing notebook-scoped vector search for {notebook_id}: {str(e)}"
        )
        logger.exception(e)
        raise DatabaseOperationError(e)
