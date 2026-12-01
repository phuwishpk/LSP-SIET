"""
Answer reuse for KMITL RAG AI single questions (``POST /community/ask``).

Students in one class ask the same thing in different words right after a
lecture; each fresh answer costs a retrieval + an LLM call. This reuses the
shared answer cache (``siet_platform.cache.answer_cache``: exact, semantic-high,
and semantic-mid confirmed by a small intent check) but only **within one
scope**: the same readable notebooks, picked sources, web mode, language and
model - and the same *content*. Each notebook is fingerprinted by its
knowledge version, how many sources it holds and when they last changed, so a
document added to a course or a personal library makes earlier answers in that
scope unusable at once (the SurrealDB ``fn::compute_notebook_knowledge_version``
alone does not change when a new source is added).
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from loguru import logger

from siet_core.database.repository import ensure_record_id, repo_query
from siet_platform.cache.answer_cache import get_cached_answer, set_cached_answer
from siet_platform.cache.intent_validator import validate_cross_user_reuse, validate_intent_match
from siet_platform.config import ANSWER_CACHE_INTENT_MIN_SIMILARITY

_reuse_ctx: contextvars.ContextVar[Dict[str, Any]] = contextvars.ContextVar("answer_reuse_ctx", default={})


@contextlib.contextmanager
def cross_user_context(
    *,
    requester_id: Optional[str],
    verify_cross_user: bool = True,
    allowed_source_ids: Optional[Sequence[str]] = None,
    force_verify: bool = False,
    category_notebook_id: Optional[str] = None,
    cited_source_ids: Optional[Sequence[str]] = None,
) -> Iterator[None]:
    """Attach requester identity, scope guards, and category metadata for cache reuse."""
    token = _reuse_ctx.set(
        {
            "requester_id": str(requester_id) if requester_id else None,
            "verify_cross_user": bool(verify_cross_user),
            "allowed_source_ids": (
                [str(s) for s in allowed_source_ids if s] if allowed_source_ids is not None else None
            ),
            "force_verify": bool(force_verify),
            "category_notebook_id": str(category_notebook_id) if category_notebook_id else None,
            "cited_source_ids": (
                [str(s) for s in cited_source_ids if s] if cited_source_ids is not None else None
            ),
        }
    )
    try:
        yield
    finally:
        _reuse_ctx.reset(token)

PROMPT_VERSION = "rag-ask-v2"

_FINGERPRINT_QUERY = """
SELECT id, knowledge_version,
       count(<-reference) AS n,
       array::max((<-reference<-source).updated) AS last
  FROM $ids
"""


async def notebook_fingerprints(notebook_ids: Sequence[str]) -> Dict[str, str]:
    """``{notebook_id: "<version>:<sources>:<last change>"}`` from ONE query; "0" when unknown."""
    ids = sorted({str(n) for n in notebook_ids if n})
    prints = {nb: "0" for nb in ids}
    if not ids:
        return prints
    try:
        rows = await repo_query(_FINGERPRINT_QUERY, {"ids": [ensure_record_id(n) for n in ids]})
    except Exception as exc:
        logger.warning(f"answer reuse: fingerprint query failed, using 0: {exc}")
        return prints
    for row in rows or []:
        nb = str(row.get("id") or "")
        if nb in prints:
            prints[nb] = f"{row.get('knowledge_version') or 0}:{row.get('n') or 0}:{row.get('last') or ''}"
    return prints


async def scope_key(
    *,
    notebook_ids: Optional[Sequence[str]],
    source_ids: Optional[Sequence[str]],
    allow_global_fallback: bool,
    web: Optional[str],
    language: str,
    model_id: Optional[str],
    detail: str = "standard",
) -> str:
    """Cache scope for one question: everything that changes the answer except the wording."""
    from kmitl_rag.ask import answer_cache_key

    base = answer_cache_key(
        question="",
        notebook_ids=notebook_ids,
        source_ids=source_ids,
        allow_global_fallback=allow_global_fallback,
        web=web,
        language=language,
        model_id=model_id,
        detail=detail,
    )
    prints = await notebook_fingerprints(list(notebook_ids or []))
    content = "|".join(f"{nb}={fp}" for nb, fp in sorted(prints.items()))
    return hashlib.sha1(f"{PROMPT_VERSION}|{base}|{content}".encode("utf-8")).hexdigest()


async def notebook_category_key(
    *,
    notebook_id: str,
    web: Optional[str],
    language: str,
    model_id: Optional[str],
    detail: str = "standard",
) -> str:
    """Cache category key scoped strictly to one shared notebook."""
    return await scope_key(
        notebook_ids=[notebook_id],
        source_ids=None,
        allow_global_fallback=False,
        web=web,
        language=language,
        model_id=model_id,
        detail=detail,
    )


def _cited_sources_allowed(
    payload: Dict[str, Any],
    match: Dict[str, Any],
    allowed_source_ids: Optional[Sequence[str]],
) -> bool:
    """
    When a caller explicitly restricted retrieval to ``allowed_source_ids``, reject
    broader category-cache hits unless every cited ``source:`` is within that set.
    """
    if allowed_source_ids is None:
        return True
    allowed = {str(s) for s in allowed_source_ids if s}
    if not allowed:
        return False
    cited = [str(s) for s in (match.get("cited_source_ids") or []) if s]
    if not cited:
        for item in payload.get("citations") or []:
            if isinstance(item, dict) and item.get("cited"):
                sid = str(item.get("id") or "")
                if not sid.startswith("source:"):
                    return False
                cited.append(sid)
    if not cited:
        return False
    return all(sid in allowed for sid in cited)


def _answer_preview(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    if payload.get("answer"):
        return str(payload["answer"])
    if payload.get("text"):
        return str(payload["text"])
    if payload.get("nodes"):
        title = str(payload.get("title") or "")
        labels = ", ".join(str(n.get("label") or "") for n in (payload.get("nodes") or [])[:15] if isinstance(n, dict))
        return f"{title}\n{labels}".strip()
    return str(payload.get("title") or payload.get("description") or "")


async def lookup(
    question: str,
    key: str,
    language: str,
    model_id: str,
    *,
    requester_id: Optional[str] = None,
    verify_cross_user: Optional[bool] = None,
) -> Optional[Tuple[Dict[str, Any], str]]:
    """
    ``(payload, "exact" | "similar" | "verified")`` for a reusable answer, else None.

    When ``verify_cross_user`` is enabled (explicitly or via :func:`cross_user_context`)
    and the matched cache entry was created by another user, the LLM verifier
    (:func:`validate_cross_user_reuse`) MUST approve the reuse before the cached
    answer is returned. Never raises.
    """
    ctx = _reuse_ctx.get()
    eff_requester = requester_id if requester_id is not None else ctx.get("requester_id")
    eff_verify = verify_cross_user if verify_cross_user is not None else bool(ctx.get("verify_cross_user"))
    eff_allowed_sources = ctx.get("allowed_source_ids")
    eff_force_verify = bool(ctx.get("force_verify"))

    try:
        _answer, _embedding, match = await get_cached_answer(question, key, language)
    except Exception as exc:
        logger.debug(f"answer reuse: lookup skipped: {exc}")
        return None
    if not isinstance(match, dict):
        return None

    kind = match.get("match_type")
    cached_owner = match.get("owner_id")
    is_cross_user = bool(eff_verify and eff_requester and str(cached_owner or "") != str(eff_requester))
    needs_llm_verify = is_cross_user or eff_force_verify

    if kind in ("exact", "semantic_high"):
        payload = match.get("payload")
        if not isinstance(payload, dict):
            return None
        if not _cited_sources_allowed(payload, match, eff_allowed_sources):
            return None
        if needs_llm_verify:
            verdict = await validate_cross_user_reuse(
                new_question=question,
                cached_question=str(match.get("cached_question") or ""),
                cached_answer=_answer_preview(payload),
                model_id=model_id,
            )
            return (payload, "verified") if verdict is True else None
        return (payload, "exact" if kind == "exact" else "similar")

    if (
        kind == "semantic_mid"
        and match.get("intent_validation_required")
        and float(match.get("similarity", 0)) >= ANSWER_CACHE_INTENT_MIN_SIMILARITY
        and isinstance(match.get("candidate_payload"), dict)
    ):
        payload = match["candidate_payload"]
        if not _cited_sources_allowed(payload, match, eff_allowed_sources):
            return None
        if needs_llm_verify:
            verdict = await validate_cross_user_reuse(
                new_question=question,
                cached_question=str(match.get("candidate_question") or ""),
                cached_answer=_answer_preview(payload),
                model_id=model_id,
            )
            return (payload, "verified") if verdict is True else None
        try:
            same = await validate_intent_match(
                new_question=question,
                cached_question=str(match.get("candidate_question") or ""),
                cached_intent=match.get("candidate_intent"),
                cached_entities=match.get("candidate_entities") or {},
                model_id=model_id,
            )
        except Exception as exc:
            logger.debug(f"answer reuse: intent check failed: {exc}")
            same = None
        if same is True:
            return payload, "similar"
    return None


async def store(
    question: str,
    key: str,
    language: str,
    payload: Dict[str, Any],
    model_id: str,
    ttl: Optional[int] = None,
    *,
    owner_id: Optional[str] = None,
) -> None:
    """Remember an answer (best effort: a cache problem never reaches the student)."""
    ctx = _reuse_ctx.get()
    eff_owner = owner_id if owner_id is not None else ctx.get("requester_id")
    metadata: Dict[str, Any] = {}
    if eff_owner:
        metadata["owner_id"] = str(eff_owner)
    if ctx.get("category_notebook_id"):
        metadata["category_notebook_id"] = str(ctx["category_notebook_id"])
    if ctx.get("cited_source_ids"):
        metadata["cited_source_ids"] = list(ctx["cited_source_ids"])
    try:
        answer_text = _answer_preview(payload).strip()
        await set_cached_answer(
            question,
            answer_text,
            key,
            language,
            model_id=model_id or None,
            scope_metadata=metadata or None,
            payload=payload,
            ttl=ttl,
        )
    except Exception as exc:
        logger.debug(f"answer reuse: store skipped: {exc}")


async def default_model_id() -> str:
    """Id of the default chat model (used for the intent check when a request names none)."""
    try:
        from siet_core.ai.models import model_manager

        defaults = await model_manager.get_defaults()
        return str(getattr(defaults, "default_chat_model", "") or "")
    except Exception as exc:
        logger.debug(f"answer reuse: no default model id: {exc}")
        return ""


__all__: List[str] = [
    "cross_user_context",
    "notebook_fingerprints",
    "notebook_category_key",
    "scope_key",
    "lookup",
    "store",
    "default_model_id",
]
