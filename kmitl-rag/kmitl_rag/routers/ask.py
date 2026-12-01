"""
KMITL RAG AI routes under /api/community: the knowledge picker, the paid
quick-ask (1 pt / question, 4 pt / 5-message session) and each user's own
chat history.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from loguru import logger
from pydantic import BaseModel, Field

from kmitl_rag import answer_reuse
from kmitl_rag import history as repo
from kmitl_rag.ask import ANSWER_CACHE_TTL, _HEADINGS, answer_cache_key, quick_ask, web_step
from siet_core.exceptions import (
    ConfigurationError,
    ExternalServiceError,
    InvalidInputError,
    RateLimitError,
)
from siet_platform import knowledge_memory, library, points, throttle, usage
from siet_platform.auth_jwt import get_current_user
from siet_platform.http import (
    _guard_spam,
    _insufficient,
    _internal_error,
    _owner,
    _resolve_pick,
    _resolve_scope,
    _uid,
)
from siet_platform.users import User

router = APIRouter(prefix="/community", tags=["community"])


class AskBody(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    session_id: Optional[str] = None
    mode: Literal["single", "session"] = "single"
    language: str = "th"
    model_id: Optional[str] = None
    # Knowledge scope: auto = my courses + my uploads + shared staff notebooks
    scope: Literal["auto", "course", "personal", "document", "notebook"] = "auto"
    course_id: Optional[int] = None
    document_ids: List[int] = Field(default_factory=list)
    # Picks from GET /community/knowledge (validated server-side, never trusted):
    # whole shared notebooks, or single sources inside a readable notebook.
    notebook_ids: List[str] = Field(default_factory=list, max_length=20)
    source_ids: List[str] = Field(default_factory=list, max_length=20)
    # Google Search grounding: "auto" = only when the library does not cover the
    # question, "always" = also to support the answer, "off" = library only.
    web: Literal["auto", "always", "off"] = "auto"
    # Answer depth: "deep" (NotebookLM-style full-document reading & comprehensive
    # synthesis) or "standard" (concise quick-ask).
    detail: Literal["standard", "deep"] = "deep"
    # Stored chat history: append to this conversation (must be the caller's);
    # omitted = a new conversation titled after the question.
    conversation_id: Optional[str] = Field(default=None, max_length=64)


class AskWebBody(BaseModel):
    """"ค้นเว็บเพิ่ม" under one stored answer."""

    conversation_id: str = Field(..., max_length=64)
    message_id: int = Field(..., ge=1)


class RememberKnowledgeBody(BaseModel):
    """Feed additional information for the agent to read, structure, and store in memory."""

    content: str = Field(..., min_length=20, max_length=50000)
    title: Optional[str] = Field(default=None, max_length=200)
    question: Optional[str] = Field(default=None, max_length=500)
    language: str = "th"
    summarize: bool = True
    scope: Literal["auto", "course", "personal", "document", "notebook"] = "auto"
    course_id: Optional[int] = None
    document_ids: List[int] = Field(default_factory=list)
    notebook_ids: List[str] = Field(default_factory=list, max_length=20)
    source_ids: List[str] = Field(default_factory=list, max_length=20)


class RenameConversationBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)


# ---------------------------------------------------------------------------
# Shared knowledge: staff notebooks every role can ask about
# ---------------------------------------------------------------------------


@router.get("/knowledge")
async def list_knowledge(user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """
    Everything the "เจาะจงเอกสาร" dropdown offers besides the caller's own
    library documents: research notebooks built by admins/teachers and live
    course libraries, each with its sources. Read-only and the same for every
    role — students cannot open /notebooks, but they can ask about its content.
    """
    notebooks = await library.list_shared_notebooks(with_sources=True, viewer=user)
    return {
        "notebooks": notebooks,
        # Admins also receive every private notebook (visibility="private").
        "sees_everything": library.is_admin(user),
        "stats": {
            "notebooks": len(notebooks),
            "sources": sum(nb["source_count"] for nb in notebooks),
        },
    }


# ---------------------------------------------------------------------------
# KMITL RAG AI quick-ask (1 pt / question, 4 pt / 5-message session)
# ---------------------------------------------------------------------------


# Identical questions that arrive at the same moment (a whole class asking
# "สรุปสไลด์วันนี้" right after the lecture) all miss the cache, because the first
# answer is not written yet when the others look. The first request becomes the
# leader; the others wait for its result instead of each calling the provider.
_INFLIGHT: Dict[str, "asyncio.Future[Optional[Dict[str, Any]]]"] = {}


async def _store_exchange(
    uid: int,
    body: AskBody,
    result: Dict[str, Any],
    scope_label: str,
    grounded: bool,
    charged: int,
    session_id: Optional[str],
    credits_left: Optional[int],
    cached: bool = False,
    cache_match: Optional[str] = None,
    notebook_ids: Optional[List[str]] = None,
    source_ids: Optional[List[str]] = None,
    req_usage: Optional[Dict[str, Any]] = None,
) -> tuple[Optional[str], Optional[int]]:
    """
    Append the question and answer to the caller's chat history.

    History is a convenience on top of an answer that was already produced and
    paid for, so a storage problem is logged and the answer still goes out.
    """
    try:
        conversation_id = body.conversation_id
        if conversation_id and not await repo.get_conversation(conversation_id, uid):
            conversation_id = None  # not theirs or gone: start a fresh one
        if not conversation_id:
            conversation_id = await repo.create_conversation(uid, body.question, scope_label)
        ids = await repo.append_messages(
            conversation_id,
            [
                {
                    "role": "user",
                    "content": body.question,
                    "meta": {"scope": body.scope, "web": body.web},
                },
                {
                    "role": "assistant",
                    "content": result["answer"],
                    "meta": {
                        "citations": result.get("citations", []),
                        "web_sources": result.get("web_sources", []),
                        "web_used": bool(result.get("web_used")),
                        "coverage": result.get("coverage"),
                        "scope_label": scope_label,
                        "grounded": grounded,
                        "charged": charged,
                        "cached": cached,
                        "cache_match": cache_match,
                        "session_id": session_id,
                        "credits_left": credits_left,
                        # "ค้นเว็บเพิ่ม": what the library did not cover, offered once
                        "web_offer": bool(result.get("web_offer")),
                        "missing": result.get("missing") or "",
                        "language": body.language,
                        **({"notebook_ids": list(notebook_ids)} if notebook_ids else {}),
                        **({"source_ids": list(source_ids)} if source_ids else {}),
                        **({"usage": req_usage} if req_usage else {}),
                    },
                },
            ],
        )
        return conversation_id, (ids[-1] if ids else None)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(f"rag history: could not store exchange for user {uid}: {exc}")
        return None, None


def _conversation_public(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "title": row.get("title") or "บทสนทนาใหม่",
        "scope_label": row.get("scope_label"),
        "message_count": int(row.get("message_count") or 0),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


@router.get("/ask/history")
async def list_ask_history(
    limit: int = Query(default=50, ge=1, le=100),
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    """The caller's own KMITL RAG AI conversations, newest first (every role)."""
    rows = await repo.list_conversations(_uid(user), limit=limit)
    return {"items": [_conversation_public(r) for r in rows]}


@router.get("/ask/history/{conversation_id}")
async def get_ask_conversation(
    conversation_id: str, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    row = await repo.get_conversation(conversation_id, _uid(user))
    if not row:
        raise HTTPException(status_code=404, detail="ไม่พบบทสนทนานี้")
    messages = await repo.list_messages(conversation_id)
    return {
        **_conversation_public(row),
        "messages": [
            {
                "id": m["id"],
                "role": m["role"],
                "content": m["content"],
                "meta": m.get("meta") or {},
                "created_at": m.get("created_at"),
            }
            for m in messages
        ],
    }


@router.patch("/ask/history/{conversation_id}")
async def rename_ask_conversation(
    conversation_id: str,
    body: RenameConversationBody,
    user: User = Depends(get_current_user),
) -> Dict[str, Any]:
    if not await repo.rename_conversation(conversation_id, _uid(user), body.title):
        raise HTTPException(status_code=404, detail="ไม่พบบทสนทนานี้")
    return {"ok": True}


@router.delete("/ask/history/{conversation_id}")
async def delete_ask_conversation(
    conversation_id: str, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    if not await repo.delete_conversation(conversation_id, _uid(user)):
        raise HTTPException(status_code=404, detail="ไม่พบบทสนทนานี้")
    return {"ok": True}


@router.post("/ask")
async def ask(body: AskBody, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    uid = _uid(user)
    # Burst guard per user (3 s cooldown, 8/min, 60/h, 300/day; staff x4). Checked
    # first so a blocked request costs neither points nor a provider call.
    await _guard_spam(user, "ask")
    source_ids: Optional[List[str]] = None
    if body.scope in ("document", "notebook") and not (
        body.document_ids or body.notebook_ids or body.source_ids
    ):
        raise HTTPException(status_code=400, detail="เลือก notebook หรือเอกสารก่อนถาม")
    pick = await _resolve_pick(user, body.document_ids, body.notebook_ids, body.source_ids)
    if pick is not None:
        notebook_ids, source_ids, scope_label = pick
        allow_fallback = False
    else:
        notebook_ids, scope_label, allow_fallback = await _resolve_scope(
            user, body.scope, body.course_id, body.document_ids
        )
    charge: Optional[points.Charge] = None
    session: Optional[Dict[str, Any]] = None
    session_id: Optional[str] = body.session_id
    # A session message credit is *reserved* up front with one atomic UPDATE
    # (credits_left > 0), so two questions fired at once cannot both pass a
    # read-then-write check; the credit is given back if the answer fails.
    credits_after: Optional[int] = None

    if session_id:
        session = await repo.get_rag_session(session_id, uid)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        credits_after = await repo.reserve_rag_credit(session_id, uid)
        if credits_after is None:
            raise HTTPException(
                status_code=status.HTTP_402_PAYMENT_REQUIRED,
                detail=f"เซสชันนี้ใช้ครบ {points.RAG_SESSION_MESSAGES} ข้อความแล้ว เริ่มเซสชันใหม่ ({points.COSTS['rag_session']} แต้ม) หรือถามแบบคำถามเดี่ยว ({points.COSTS['rag_question']} แต้ม)",
                headers={"X-Points-Kind": "rag_session_exhausted"},
            )
    elif body.mode == "session":
        try:
            charge = await points.charge(user, "rag_session", ref_type="rag_session")
        except points.InsufficientPoints as exc:
            raise _insufficient(exc)
        session_id = await repo.create_rag_session(uid, points.RAG_SESSION_MESSAGES)
        await points.set_charge_ref(charge, "rag_session", session_id)
        session = {"id": session_id, "messages": [], "credits_left": points.RAG_SESSION_MESSAGES}
        credits_after = await repo.reserve_rag_credit(session_id, uid)
    else:
        try:
            charge = await points.charge(user, "rag_question", ref_type="rag_question")
        except points.InsufficientPoints as exc:
            raise _insufficient(exc)

    history = list(session["messages"]) if session else []

    # Single questions (no conversation context) reuse the answer to the same or a
    # similar question asked in the same scope with the same content (answer_reuse);
    # a reused answer avoids full RAG search while still charging the ask point.
    cache_key: Optional[str] = None
    cached_result: Optional[Dict[str, Any]] = None
    cache_match: Optional[str] = None
    reuse_key: Optional[str] = None
    shared_reuse_key: Optional[str] = None
    nb_category_keys: List[tuple[str, str]] = []
    personal_nb = str(getattr(user, "library_notebook_id", "") or "") or None
    shared_only_nbs = [
        nb for nb in (notebook_ids or []) if nb and (not personal_nb or nb != personal_nb)
    ]
    validator_model = ""
    if not session:
        cache_key = answer_cache_key(
            question=body.question,
            notebook_ids=notebook_ids,
            source_ids=source_ids,
            allow_global_fallback=allow_fallback,
            web=body.web,
            language=body.language,
            model_id=body.model_id,
            detail=body.detail,
        )
        reuse_key = await answer_reuse.scope_key(
            notebook_ids=notebook_ids,
            source_ids=source_ids,
            allow_global_fallback=allow_fallback,
            web=body.web,
            language=body.language,
            model_id=body.model_id,
            detail=body.detail,
        )
        # Build two cross-user sharing tiers for shared sources:
        # 1) shared_reuse_key: all readable shared notebooks combined (excluding personal_nb)
        # 2) nb_category_keys: one category bucket per individual shared notebook so
        #    questions asked from "auto", "notebook", or "document" reuse verified answers
        #    within each shared notebook without leaking other notebooks or private files.
        seen_keys = {reuse_key}
        if shared_only_nbs and (
            (body.scope == "auto" and personal_nb and personal_nb in (notebook_ids or []))
            or source_ids is not None
        ):
            cand_shared = await answer_reuse.scope_key(
                notebook_ids=shared_only_nbs,
                source_ids=None,
                allow_global_fallback=allow_fallback,
                web=body.web,
                language=body.language,
                model_id=body.model_id,
                detail=body.detail,
            )
            if cand_shared not in seen_keys:
                shared_reuse_key = cand_shared
                seen_keys.add(cand_shared)
        if shared_only_nbs and (len(shared_only_nbs) > 1 or source_ids is not None):
            for nb in shared_only_nbs[:10]:
                cat_key = await answer_reuse.notebook_category_key(
                    notebook_id=nb,
                    web=body.web,
                    language=body.language,
                    model_id=body.model_id,
                    detail=body.detail,
                )
                if cat_key not in seen_keys:
                    nb_category_keys.append((nb, cat_key))
                    seen_keys.add(cat_key)
        validator_model = body.model_id or await answer_reuse.default_model_id() or ""

    req_usage: Optional[Dict[str, Any]] = None
    with usage.track_request() as req_usage:
        with answer_reuse.cross_user_context(requester_id=_owner(user), verify_cross_user=True):
            if not session and reuse_key:
                hit = await answer_reuse.lookup(body.question, reuse_key, body.language, validator_model)
                if not hit and shared_reuse_key:
                    with answer_reuse.cross_user_context(
                        requester_id=_owner(user),
                        verify_cross_user=True,
                        allowed_source_ids=source_ids,
                        force_verify=bool(source_ids),
                    ):
                        hit = await answer_reuse.lookup(
                            body.question, shared_reuse_key, body.language, validator_model
                        )
                if not hit and nb_category_keys:
                    with answer_reuse.cross_user_context(
                        requester_id=_owner(user),
                        verify_cross_user=True,
                        allowed_source_ids=source_ids,
                        force_verify=bool(source_ids or len(shared_only_nbs) > 1),
                    ):
                        for _nb, cat_key in nb_category_keys:
                            hit = await answer_reuse.lookup(
                                body.question, cat_key, body.language, validator_model
                            )
                            if hit:
                                break
                if hit:
                    cached_result, cache_match = hit

            leader: Optional["asyncio.Future[Optional[Dict[str, Any]]]"] = None
            if cache_key and cached_result is None:
                pending = _INFLIGHT.get(cache_key)
                if pending is not None:
                    # shield: a follower that disconnects must not cancel the leader's call
                    followed = await asyncio.shield(pending)
                    if isinstance(followed, dict) and "answer" in followed:
                        cached_result, cache_match = followed, "exact"
                if cached_result is None:
                    leader = asyncio.get_running_loop().create_future()
                    _INFLIGHT[cache_key] = leader

            try:
                if cached_result is not None:
                    result = cached_result
                else:
                    result = await quick_ask(
                        owner_id=_owner(user),
                        question=body.question,
                        history=history,
                        language=body.language,
                        model_id=body.model_id,
                        notebook_ids=notebook_ids or None,
                        scope_label=scope_label,
                        allow_global_fallback=allow_fallback,
                        source_ids=source_ids,
                        web=body.web,
                        detail=body.detail,
                    )
            except (ConfigurationError, InvalidInputError) as exc:
                await points.refund(charge, "ask failed")
                if credits_after is not None:
                    await repo.release_rag_credit(session_id or "")
                raise HTTPException(status_code=400, detail=str(exc))
            except ExternalServiceError as exc:
                await points.refund(charge, "ask failed")
                if credits_after is not None:
                    await repo.release_rag_credit(session_id or "")
                raise HTTPException(status_code=502, detail=str(exc))
            except (throttle.ProviderBusy, RateLimitError):
                # Queue full / provider rate limit: the global handlers answer 503 / 429
                # with Retry-After; the student keeps the point.
                await points.refund(charge, "ask throttled")
                if credits_after is not None:
                    await repo.release_rag_credit(session_id or "")
                raise
            except Exception as exc:
                await points.refund(charge, "ask failed")
                if credits_after is not None:
                    await repo.release_rag_credit(session_id or "")
                raise _internal_error(exc, "quick ask failed")
            finally:
                if leader is not None:
                    _INFLIGHT.pop(cache_key or "", None)
                    if not leader.done():
                        # None = "ask on your own": the leader failed or was cancelled
                        leader.set_result(result if "result" in locals() else None)

    if (
        cached_result is None
        and reuse_key
        and not result.get("fell_back")
        # a web search that found no live KMITL page may succeed on the next try
        and not (result.get("web_searched") and not result.get("web_used"))
    ):
        # an answer built from the whole workspace is outside the scope's content key
        cited_ids = [
            str(c.get("id") or "")
            for c in (result.get("citations") or [])
            if isinstance(c, dict) and c.get("cited") and str(c.get("id") or "").startswith("source:")
        ]
        stored_keys = {reuse_key}
        with answer_reuse.cross_user_context(
            requester_id=_owner(user),
            verify_cross_user=True,
            cited_source_ids=cited_ids or None,
        ):
            await answer_reuse.store(
                body.question, reuse_key, body.language, result, validator_model, ttl=ANSWER_CACHE_TTL
            )
            # Only mirror to the shared/notebook pools if NO cited source came from
            # the caller's private/personal library.
            if shared_reuse_key or nb_category_keys:
                is_private_answer = False
                if cited_ids:
                    try:
                        meta = await library.source_metadata(cited_ids)
                        is_private_answer = any(
                            isinstance(v, dict) and v.get("scope") == "personal"
                            for v in (meta or {}).values()
                        )
                    except Exception:
                        is_private_answer = True  # fail closed on metadata error
                elif result.get("citations"):
                    # Citations came from personal notes/untyped items without source: id
                    is_private_answer = True
                if not is_private_answer:
                    if shared_reuse_key and shared_reuse_key not in stored_keys:
                        stored_keys.add(shared_reuse_key)
                        await answer_reuse.store(
                            body.question,
                            shared_reuse_key,
                            body.language,
                            result,
                            validator_model,
                            ttl=ANSWER_CACHE_TTL,
                        )
                    # Categorize into the specific shared notebook when all cited sources
                    # belong to a single shared notebook in the caller's scope.
                    if nb_category_keys and cited_ids:
                        try:
                            nb_map = await library.notebooks_of_sources(
                                cited_ids, allowed_notebooks=shared_only_nbs
                            )
                        except Exception:
                            nb_map = {}
                        cited_nbs = sorted(
                            {nb for sid in cited_ids for nb in nb_map.get(sid, [])}
                        )
                        if len(cited_nbs) == 1:
                            nb_cat_lookup = dict(nb_category_keys)
                            cat_key = nb_cat_lookup.get(cited_nbs[0])
                            if cat_key and cat_key not in stored_keys:
                                stored_keys.add(cat_key)
                                with answer_reuse.cross_user_context(
                                    requester_id=_owner(user),
                                    verify_cross_user=True,
                                    category_notebook_id=cited_nbs[0],
                                    cited_source_ids=cited_ids,
                                ):
                                    await answer_reuse.store(
                                        body.question,
                                        cat_key,
                                        body.language,
                                        result,
                                        validator_model,
                                        ttl=ANSWER_CACHE_TTL,
                                    )
        # Persist verified KMITL web research into shared notebook knowledge memory
        # so future users asking related questions retrieve it even without searching again.
        if notebook_ids and result.get("web_used") and result.get("web_sources"):
            web_snippet = str(result.get("web_text") or result.get("answer") or "").strip()
            urls = "\n".join(
                f"- {s.get('title') or s.get('url')}: {s.get('url')}"
                for s in (result.get("web_sources") or [])[:5]
                if isinstance(s, dict) and s.get("url")
            )
            memory_body = f"คำถาม: {body.question}\n\n{web_snippet}" + (
                f"\n\nแหล่งอ้างอิงที่ตรวจสอบแล้ว:\n{urls}" if urls else ""
            )
            await knowledge_memory.remember_knowledge(
                title=body.question[:120],
                content=memory_body,
                notebook_ids=notebook_ids,
                source_ids=source_ids,
                kind="rag_web_memory",
                allow_personal=False,
                personal_notebook_id=str(getattr(user, "library_notebook_id", "") or "") or None,
            )

    credits_left: Optional[int] = None
    if session:
        history.append({"role": "user", "content": body.question})
        history.append({"role": "assistant", "content": result["answer"]})
        credits_left = credits_after if credits_after is not None else int(session.get("credits_left") or 0) - 1
        await repo.save_rag_messages(session_id or "", history)

    charged_amount = charge.amount if charge and charge.charged else 0
    conversation_id, message_id = await _store_exchange(
        uid, body, result, scope_label, bool(notebook_ids), charged_amount,
        session_id if session else None, credits_left,
        cached=cached_result is not None,
        cache_match=cache_match,
        notebook_ids=notebook_ids or None,
        source_ids=source_ids,
        req_usage=req_usage,
    )
    await usage.record_user_question_tokens(
        user_id=uid,
        feature="ask_session" if session else "ask",
        question=body.question,
        req_usage=req_usage,
        session_id=conversation_id or body.conversation_id or session_id,
        points_charged=charged_amount,
        cached=cached_result is not None,
        cache_match=cache_match,
    )

    return {
        "conversation_id": conversation_id,
        "message_id": message_id,
        "cached": cached_result is not None,
        "cache_match": cache_match,
        "web_offer": bool(result.get("web_offer")),
        "answer": result["answer"],
        "citations": result["citations"],
        "web_sources": result.get("web_sources", []),
        "web_used": bool(result.get("web_used")),
        "web_queries": result.get("web_queries", []),
        "web_mode": result.get("web_mode", "off"),
        "coverage": result.get("coverage", "full"),
        "scope_label": scope_label,
        "grounded": bool(notebook_ids),
        "session_id": session_id if session else None,
        "credits_left": credits_left,
        "charged": charge.amount if charge and charge.charged else 0,
        "usage": req_usage,
        "balance": await points.get_balance(uid),
    }


# Messages whose web step is running right now (one press per answer).
_WEB_RUNNING: set[int] = set()


@router.post("/ask/web")
async def ask_web(body: AskWebBody, user: User = Depends(get_current_user)) -> Dict[str, Any]:
    """
    "ค้นเว็บเพิ่ม": add information from KMITL websites under one stored answer
    the library covered only partly. Free, once per answer (the answer itself
    was already paid for), so it is not counted by the ask spam guard - a
    3-second cooldown there would refuse the button right after an answer.
    """
    uid = _uid(user)
    if not await repo.get_conversation(body.conversation_id, uid):
        raise HTTPException(status_code=404, detail="ไม่พบบทสนทนานี้")
    message = await repo.get_message(body.conversation_id, body.message_id)
    if not message or message.get("role") != "assistant":
        raise HTTPException(status_code=404, detail="ไม่พบคำตอบนี้")
    meta = dict(message.get("meta") or {})
    if not meta.get("web_offer") or meta.get("web_added") or body.message_id in _WEB_RUNNING:
        raise HTTPException(status_code=409, detail="คำตอบนี้ค้นเว็บเพิ่มไปแล้ว หรือไม่ต้องค้นเว็บเพิ่ม")

    _WEB_RUNNING.add(body.message_id)
    try:
        question = ""
        for m in await repo.list_messages(body.conversation_id):
            if m.get("role") == "user" and int(m.get("id") or 0) < body.message_id:
                question = str(m.get("content") or "")
        language = str(meta.get("language") or "th")
        try:
            web = await web_step(
                topic=str(meta.get("missing") or "") or question,
                language=language,
                owner_id=_owner(user),
                model_id=None,
            )
        except (throttle.ProviderBusy, RateLimitError):
            raise
        except Exception as exc:
            raise _internal_error(exc, "ask web step failed")
        heading = _HEADINGS.get(language[:2].lower(), _HEADINGS["en"])[1]
        content = f"{message.get('content') or ''}\n\n**{heading}**\n\n{web['text']}".strip()
        meta.update(
            web_added=True,
            web_sources=web["sources"],
            web_used=bool(web["sources"]),
            web_queries=web["queries"],
        )
        await repo.update_message(body.message_id, content, meta)
        # Also remember verified KMITL web research from "ค้นเว็บเพิ่ม" into shared memory
        saved_nbs = meta.get("notebook_ids") or []
        if saved_nbs and web.get("sources") and web.get("text"):
            urls = "\n".join(
                f"- {s.get('title') or s.get('url')}: {s.get('url')}"
                for s in (web.get("sources") or [])[:5]
                if isinstance(s, dict) and s.get("url")
            )
            memory_body = f"คำถาม: {question}\n\n{web['text']}" + (
                f"\n\nแหล่งอ้างอิงที่ตรวจสอบแล้ว:\n{urls}" if urls else ""
            )
            await knowledge_memory.remember_knowledge(
                title=(str(meta.get("missing") or "") or question)[:120],
                content=memory_body,
                notebook_ids=saved_nbs,
                source_ids=meta.get("source_ids"),
                kind="rag_web_memory",
                allow_personal=False,
                personal_notebook_id=str(getattr(user, "library_notebook_id", "") or "") or None,
            )
    finally:
        _WEB_RUNNING.discard(body.message_id)
    return {"message_id": body.message_id, "answer": content, "web_sources": web["sources"]}


@router.post("/knowledge/remember")
async def remember_additional_knowledge(
    body: RememberKnowledgeBody, user: User = Depends(get_current_user)
) -> Dict[str, Any]:
    """
    Let the agent read additional information, structure it cleanly while
    preserving concrete details, and store it into the chosen notebook's
    persistent knowledge memory (with embeddings) so both KMITL RAG AI and
    AI Roadmap can use it for future answers.
    """
    source_ids: Optional[List[str]] = None
    if body.scope in ("document", "notebook") and not (
        body.document_ids or body.notebook_ids or body.source_ids
    ):
        raise HTTPException(status_code=400, detail="เลือก notebook หรือเอกสารปลายทางก่อนบันทึก")
    pick = await _resolve_pick(user, body.document_ids, body.notebook_ids, body.source_ids)
    if pick is not None:
        notebook_ids, source_ids, scope_label = pick
    else:
        notebook_ids, scope_label, _fallback = await _resolve_scope(
            user, body.scope, body.course_id, body.document_ids
        )
    if not notebook_ids:
        raise HTTPException(status_code=400, detail="ไม่พบคลังความรู้ปลายทางสำหรับบันทึกข้อมูล")

    personal_nb = str(getattr(user, "library_notebook_id", "") or "") or None
    allow_personal = body.scope == "personal" or (
        personal_nb is not None and notebook_ids == [personal_nb]
    )
    saved = await knowledge_memory.ingest_additional_knowledge(
        content=body.content,
        title=body.title,
        question=body.question,
        notebook_ids=notebook_ids,
        source_ids=source_ids,
        owner_id=_owner(user),
        language=body.language,
        summarize=body.summarize,
        allow_personal=allow_personal,
        personal_notebook_id=personal_nb,
    )
    if not saved.get("stored"):
        raise HTTPException(
            status_code=400,
            detail="ไม่สามารถบันทึกข้อมูลลงคลังความรู้ที่เลือกได้ (ตรวจสอบสิทธิ์หรือเลือกคลังวิชา/คลังส่วนตัว)",
        )
    return {
        "stored": True,
        "title": saved.get("title"),
        "note_ids": saved.get("note_ids", []),
        "insight_attached": bool(saved.get("insight_attached")),
        "structured_content": saved.get("structured_content", ""),
        "scope_label": scope_label,
    }
