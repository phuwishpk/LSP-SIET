"""
Token accounting for every provider call (chat, embedding, web search).

Each call that goes through the throttle gate also leaves one row in
``llm_usage`` with the tokens the provider reported (or an estimate for
embeddings, which report nothing), the feature that caused it, the user it was
for, and the estimated cost. The admin page aggregates those rows.

Who the call is for is usually known by the caller (``owner_id``); where it is
not (the embedding batch deep inside ingestion), the request sets a
:func:`set_context` once and every call underneath inherits it.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence

from loguru import logger
from sqlalchemy import text

from siet_platform import pricing

_ctx: contextvars.ContextVar[Dict[str, Any]] = contextvars.ContextVar("llm_usage_ctx", default={})
_tracker: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar("llm_usage_tracker", default=None)

KIND_CHAT = "chat"
KIND_EMBEDDING = "embedding"


@contextlib.contextmanager
def track_request() -> Iterator[Dict[str, Any]]:
    """
    Collect token and USD/THB cost totals for all provider calls executed
    inside this ``with`` block (used to surface real per-question cost).
    """
    bucket: Dict[str, Any] = {
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_tokens": 0,
        "thinking_tokens": 0,
        "total_tokens": 0,
        "search_queries": 0,
        "cost_usd": 0.0,
        "cost_thb": 0.0,
        "models": [],
    }
    token = _tracker.set(bucket)
    try:
        yield bucket
    finally:
        _tracker.reset(token)


def set_context(feature: Optional[str] = None, user_id: Optional[int] = None) -> None:
    """Tag every provider call made while handling this request / task."""
    current = dict(_ctx.get())
    if feature:
        current["feature"] = feature
    if user_id is not None:
        current["user_id"] = int(user_id)
    _ctx.set(current)


def context() -> Dict[str, Any]:
    return dict(_ctx.get())


def chat_usage_from_message(message: Any) -> Dict[str, int]:
    """
    Tokens from a LangChain ``AIMessage``.

    ``usage_metadata`` is the normalised form every provider fills
    (``input_tokens`` includes the cached part, reported separately under
    ``input_token_details.cache_read``; reasoning tokens under
    ``output_token_details.reasoning``). Gemini's raw ``usage_metadata`` in
    ``response_metadata`` is the fallback.
    """
    usage = getattr(message, "usage_metadata", None) or {}
    if not isinstance(usage, dict):
        usage = {}
    details_in = usage.get("input_token_details") or {}
    details_out = usage.get("output_token_details") or {}
    out = {
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "cached_tokens": int((details_in or {}).get("cache_read") or 0),
        "thinking_tokens": int((details_out or {}).get("reasoning") or 0),
    }
    if out["input_tokens"] or out["output_tokens"]:
        return out
    raw = (getattr(message, "response_metadata", None) or {}).get("usage_metadata") or {}
    if isinstance(raw, dict):
        out["input_tokens"] = int(raw.get("prompt_token_count") or 0)
        out["output_tokens"] = int(raw.get("candidates_token_count") or 0)
        out["cached_tokens"] = int(raw.get("cached_content_token_count") or 0)
        out["thinking_tokens"] = int(raw.get("thoughts_token_count") or 0)
    return out


def search_queries_from_metadata(metadata: Optional[Dict[str, Any]]) -> int:
    if not isinstance(metadata, dict):
        return 0
    queries = metadata.get("web_search_queries") or []
    return len([q for q in queries if q]) if isinstance(queries, list) else 0


def estimate_tokens(texts: Sequence[str]) -> int:
    """Embedding calls report no usage; count what we sent instead."""
    try:
        from siet_core.utils.token_utils import token_count

        return sum(token_count(t or "") for t in texts)
    except Exception:  # pragma: no cover - tokenizer missing
        return sum(max(1, len(t or "") // 4) for t in texts)


async def record(
    *,
    kind: str,
    model: Optional[str],
    provider: Optional[str] = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    thinking_tokens: int = 0,
    search_queries: int = 0,
    latency_ms: Optional[int] = None,
    feature: Optional[str] = None,
    user_id: Optional[Any] = None,
    estimated: bool = False,
) -> None:
    """Write one usage row. Never raises: accounting must not break an answer."""
    ctx = context()
    feature = feature or ctx.get("feature") or ("embedding" if kind == KIND_EMBEDDING else "chat")
    uid: Optional[int] = None
    for candidate in (user_id, ctx.get("user_id")):
        if candidate is None:
            continue
        try:
            uid = int(str(candidate))
            break
        except (TypeError, ValueError):
            continue
    cost = pricing.estimate_cost_usd(
        model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        thinking_tokens=thinking_tokens,
    )
    bucket = _tracker.get()
    if bucket is not None:
        bucket["calls"] += 1
        bucket["input_tokens"] += int(input_tokens)
        bucket["output_tokens"] += int(output_tokens)
        bucket["cached_tokens"] += int(cached_tokens)
        bucket["thinking_tokens"] += int(thinking_tokens)
        bucket["total_tokens"] += int(input_tokens) + int(output_tokens) + int(thinking_tokens)
        bucket["search_queries"] += int(search_queries)
        bucket["cost_usd"] = round(float(bucket["cost_usd"]) + float(cost or 0.0), 8)
        bucket["cost_thb"] = round(float(bucket["cost_usd"]) * pricing.USD_THB_RATE, 4)
        if model and model not in bucket["models"]:
            bucket["models"].append(str(model))
    try:
        from siet_platform.users import _mariadb_session

        async with _mariadb_session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO llm_usage
                      (user_id, feature, kind, provider, model, input_tokens, output_tokens,
                       cached_tokens, thinking_tokens, search_queries, cost_usd, latency_ms, estimated)
                    VALUES
                      (:uid, :feature, :kind, :provider, :model, :inp, :out,
                       :cached, :thinking, :queries, :cost, :latency, :estimated)
                    """
                ),
                {
                    "uid": uid,
                    "feature": str(feature)[:32],
                    "kind": kind[:16],
                    "provider": (provider or None) and str(provider)[:32],
                    "model": (model or None) and str(model)[:96],
                    "inp": int(input_tokens),
                    "out": int(output_tokens),
                    "cached": int(cached_tokens),
                    "thinking": int(thinking_tokens),
                    "queries": int(search_queries),
                    "cost": cost,
                    "latency": latency_ms,
                    "estimated": 1 if estimated else 0,
                },
            )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(f"llm usage: could not record {kind}/{feature}: {exc}")


async def record_user_question_tokens(
    *,
    user_id: Optional[Any],
    feature: str,
    question: str,
    req_usage: Optional[Dict[str, Any]] = None,
    session_id: Optional[str] = None,
    node_id: Optional[str] = None,
    points_charged: int = 0,
    cached: bool = False,
    cache_match: Optional[str] = None,
) -> None:
    """
    Record one row in ``user_question_tokens`` for EVERY user question/action,
    including cache hits (where tokens=0 and cache_hit=1). Never raises.
    """
    try:
        uid = int(str(user_id))
    except (TypeError, ValueError):
        return
    u = req_usage or {}
    preview = " ".join(str(question or "").split())[:240]
    try:
        from siet_platform.users import _mariadb_session

        async with _mariadb_session() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO user_question_tokens
                      (user_id, feature, session_id, node_id, question_preview,
                       input_tokens, output_tokens, cached_tokens, thinking_tokens,
                       total_tokens, cost_usd, cost_thb, points_charged,
                       cache_hit, cache_match)
                    VALUES
                      (:uid, :feature, :sid, :nid, :preview,
                       :inp, :out, :cached_tok, :thinking,
                       :total, :usd, :thb, :pts,
                       :hit, :match)
                    """
                ),
                {
                    "uid": uid,
                    "feature": str(feature or "ask")[:32],
                    "sid": (str(session_id)[:96] if session_id else None),
                    "nid": (str(node_id)[:64] if node_id else None),
                    "preview": preview,
                    "inp": int(u.get("input_tokens") or 0),
                    "out": int(u.get("output_tokens") or 0),
                    "cached_tok": int(u.get("cached_tokens") or 0),
                    "thinking": int(u.get("thinking_tokens") or 0),
                    "total": int(u.get("total_tokens") or 0),
                    "usd": round(float(u.get("cost_usd") or 0.0), 6),
                    "thb": round(float(u.get("cost_thb") or 0.0), 4),
                    "pts": int(points_charged or 0),
                    "hit": 1 if cached else 0,
                    "match": (str(cache_match)[:16] if cache_match else None),
                },
            )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(f"user token ledger: could not record for user {uid}/{feature}: {exc}")


async def get_user_token_summary(user_id: int, *, days: int = 30, limit: int = 30) -> Dict[str, Any]:
    """Return per-user token, cost, cache-hit, and recent question ledger."""
    try:
        from siet_platform.users import _mariadb_session

        async with _mariadb_session() as session:
            totals_row = (
                await session.execute(
                    text(
                        """
                        SELECT COUNT(*) AS questions,
                               COALESCE(SUM(total_tokens), 0) AS total_tokens,
                               COALESCE(SUM(input_tokens), 0) AS input_tokens,
                               COALESCE(SUM(output_tokens), 0) AS output_tokens,
                               COALESCE(SUM(cost_usd), 0) AS cost_usd,
                               COALESCE(SUM(cost_thb), 0) AS cost_thb,
                               COALESCE(SUM(points_charged), 0) AS points_charged,
                               COALESCE(SUM(cache_hit), 0) AS cache_hits
                          FROM user_question_tokens
                         WHERE user_id = :uid
                           AND created_at >= DATE_SUB(NOW(), INTERVAL :days DAY)
                        """
                    ),
                    {"uid": int(user_id), "days": max(1, int(days))},
                )
            ).first()

            recent_rows = (
                await session.execute(
                    text(
                        """
                        SELECT id, feature, session_id, node_id, question_preview,
                               total_tokens, cost_usd, cost_thb, points_charged,
                               cache_hit, cache_match, created_at
                          FROM user_question_tokens
                         WHERE user_id = :uid
                         ORDER BY id DESC
                         LIMIT :lim
                        """
                    ),
                    {"uid": int(user_id), "lim": max(1, min(100, int(limit)))},
                )
            ).all()

        return {
            "days": int(days),
            "questions": int(totals_row[0] or 0) if totals_row else 0,
            "total_tokens": int(totals_row[1] or 0) if totals_row else 0,
            "input_tokens": int(totals_row[2] or 0) if totals_row else 0,
            "output_tokens": int(totals_row[3] or 0) if totals_row else 0,
            "cost_usd": float(totals_row[4] or 0.0) if totals_row else 0.0,
            "cost_thb": float(totals_row[5] or 0.0) if totals_row else 0.0,
            "points_charged": int(totals_row[6] or 0) if totals_row else 0,
            "cache_hits": int(totals_row[7] or 0) if totals_row else 0,
            "recent": [
                {
                    "id": int(r[0]),
                    "feature": r[1],
                    "session_id": r[2],
                    "node_id": r[3],
                    "question": r[4],
                    "total_tokens": int(r[5] or 0),
                    "cost_usd": float(r[6] or 0.0),
                    "cost_thb": float(r[7] or 0.0),
                    "points_charged": int(r[8] or 0),
                    "cache_hit": bool(r[9]),
                    "cache_match": r[10],
                    "created_at": str(r[11]) if r[11] is not None else None,
                }
                for r in (recent_rows or [])
            ],
        }
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(f"user token summary failed for {user_id}: {exc}")
        return {
            "days": int(days),
            "questions": 0,
            "total_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "cost_thb": 0.0,
            "points_charged": 0,
            "cache_hits": 0,
            "recent": [],
        }


class Timer:
    """``with Timer() as t: ...; t.ms``"""

    def __enter__(self) -> "Timer":
        self._start = time.monotonic()
        self.ms = 0
        return self

    def __exit__(self, *exc: Any) -> None:
        self.ms = int((time.monotonic() - self._start) * 1000)
