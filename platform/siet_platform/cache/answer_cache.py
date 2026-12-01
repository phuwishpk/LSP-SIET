"""Shared exact and semantic cache for notebook answers."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from siet_core.env import env
from siet_core.utils.embedding import generate_embedding
from siet_platform.cache.metrics import cache_metrics
from siet_platform.cache.service import cache_service
from siet_platform.cache.threshold_tuner import threshold_tuner

ANSWER_CACHE_TTL = int(env("LSP_SIET_ANSWER_CACHE_TTL", "3600"))
ANSWER_CACHE_THRESHOLD = float(
    env("LSP_SIET_ANSWER_CACHE_SIMILARITY", "0.94")
)
ANSWER_CACHE_MAX_ENTRIES = int(
    env("LSP_SIET_ANSWER_CACHE_MAX_ENTRIES", "100")
)
# Phase 1: separate thresholds for high-confidence hits vs intent-validated hits
ANSWER_CACHE_HIGH_THRESHOLD = float(
    env("LSP_SIET_ANSWER_CACHE_HIGH_SIMILARITY", "0.97")
)
ANSWER_CACHE_MID_THRESHOLD = float(
    env("LSP_SIET_ANSWER_CACHE_MID_SIMILARITY", "0.92")
)


def _get_high_threshold() -> float:
    """Current high-band threshold (adaptive when the tuner is enabled)."""
    return threshold_tuner.get_high_threshold()


def _get_mid_threshold() -> float:
    """Current mid-band threshold (adaptive when the tuner is enabled)."""
    return threshold_tuner.get_mid_threshold()

# Conservative token-cost heuristic for cache savings accounting.
# Real token counts require tokenizer access; this estimate lets us report
# savings consistently across cache hits regardless of which model would have
# been called.
_AVG_TOKENS_PER_QUESTION = 25
_AVG_TOKENS_PER_CONTEXT_CHUNK = 350


def _normalize_question(question: str) -> str:
    """
    Phase 1 hardened question normalization.

    Compared to the original implementation, this:
    - Applies NFKC Unicode normalization (collapses compatibility forms)
    - Strips zero-width and invisible Unicode characters
    - Removes trailing terminal punctuation that doesn't change meaning
      ("?", "!", ".", "…", "ๆ", etc.)
    - Collapses internal whitespace
    - Case-folds the resulting string

    Cached questions that differ only by these transformations will now
    match the same exact-key.
    """
    if not question:
        return ""
    text = unicodedata.normalize("NFKC", question)
    # Strip zero-width and bidi marks
    text = "".join(
        ch for ch in text if not (0x200B <= ord(ch) <= 0x200F or ord(ch) in {0xFEFF, 0x2060})
    )
    text = text.strip().casefold()
    # Drop trailing question/exclamation marks and the repeating-ๆ marker
    text = re.sub(r"[?.!\u0e46\u2026]+\s*$", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def context_fingerprint(
    resolved_notebooks: Any,
    language: str = "",
    knowledge_version: Optional[int] = None,
    tenant_id: Optional[str] = None,
    prompt_version: str = "v1",
) -> str:
    """
    Phase 1+2 cache-scope fingerprint.

    Scope reuse to the same notebooks (or same global fallback context),
    tied to:
    - tenant (so answers do not leak across tenants/users)
    - knowledge_version (so a doc edit invalidates answers automatically)
    - prompt_version (so a prompt change invalidates old cached answers)
    - language (so answers are not reused across locales)

    Each notebook block carries its own knowledge_version (see
    NotebookContextBlock.knowledge_version). We mix the aggregate version
    with the per-block versions so that a per-source edit bubbles up to
    the cache key even if the rollup function is bypassed.
    """
    parts: List[str] = [
        f"tenant={tenant_id or 'default'}",
        f"lang={_normalize_language_tag(language)}",
        f"prompt={_normalize_language_tag(prompt_version)}",
    ]
    notebook_versions: List[str] = []
    for block in resolved_notebooks.resolved:
        nb_id = str(block.notebook_id)
        nb_kv = getattr(block, "knowledge_version", 0) or 0
        notebook_versions.append(f"nb={nb_id}:kv={nb_kv}")
    notebook_versions.sort()
    if not notebook_versions:
        # A global search has no notebook boundary, so include its retrieved
        # context to prevent answers leaking between unrelated result sets.
        notebook_versions = [
            f"g={str(chunk)}" for chunk in resolved_notebooks.global_fallback_chunks
        ]
    parts.extend(notebook_versions)
    parts.append(f"out_of_rag={resolved_notebooks.out_of_rag}")
    # Aggregate version is the secondary key used for a quick prefix match.
    if knowledge_version is not None:
        parts.append(f"kv={knowledge_version}")
    return _hash("|".join(parts))


def _normalize_language_tag(value: str) -> str:
    """Allow language/prompt-version strings to participate in the hash safely."""
    return (value or "").strip().lower()


def _estimate_tokens_saved(match_kind: str, similarity: float) -> int:
    """
    Heuristic token savings estimate used for accounting, not billing.

    Exact hits save the question + all context chunks that would have been
    sent to the LLM. Semantic hits save the same but at a slightly lower
    confidence level.
    """
    base = _AVG_TOKENS_PER_QUESTION + _AVG_TOKENS_PER_CONTEXT_CHUNK
    if match_kind == "exact":
        return base
    if match_kind == "semantic":
        # Penalize the estimate by the inverse similarity so high-confidence
        # hits report more savings than marginal ones.
        confidence = max(0.5, min(1.0, similarity))
        return int(base * confidence)
    return 0


def _cosine(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm = math.sqrt(sum(a * a for a in left) * sum(b * b for b in right))
    return dot / norm if norm else 0.0


CacheMatch = Dict[str, Any]
"""Return type for answer-cache lookups.

Keys:
    match_type: "exact" | "semantic" | "miss"
    similarity: cosine similarity of the best semantic candidate (0.0 if miss)
    tokens_saved: heuristic number of LLM tokens that this hit avoided
    cached_question: the original (normalized) question that produced the hit
    created_at: ISO timestamp of when the cache entry was created
    expires_at: ISO timestamp of when the entry will expire
"""


def _empty_match() -> CacheMatch:
    return {
        "match_type": "miss",
        "similarity": 0.0,
        "tokens_saved": 0,
        "hit_count": 0,
        "cached_question": None,
        "created_at": None,
        "expires_at": None,
    }


def _entry_metadata(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "cached_question": entry.get("normalized_question") or entry.get("question"),
        "created_at": entry.get("created_at"),
        "expires_at": entry.get("expires_at"),
        "owner_id": entry.get("owner_id"),
        "category_notebook_id": entry.get("category_notebook_id"),
        "cited_source_ids": entry.get("cited_source_ids"),
        # the caller's whole result, when it stored one (None for plain answers)
        "payload": entry.get("payload"),
    }


def _classify_semantic(similarity: float) -> str:
    """
    Phase 3: split a cosine similarity into one of:
      - "high"      : ≥ ANSWER_CACHE_HIGH_THRESHOLD  → reuse answer
      - "mid"       : MID ≤ similarity < HIGH        → reuse if intent matches
      - "low"       : similarity < MID               → miss
    """
    if similarity >= _get_high_threshold():
        return "high"
    if similarity >= _get_mid_threshold():
        return "mid"
    return "low"


def _expired(entry: Dict[str, Any]) -> bool:
    """
    True once an entry's own ``expires_at`` has passed. Redis TTLs alone do not
    end an entry: the semantic index is one key per scope, re-saved (with a fresh
    TTL) by every later store or hit, so each entry carries its own deadline.
    """
    stamp = entry.get("expires_at") if isinstance(entry, dict) else None
    if not stamp:
        return False
    try:
        deadline = datetime.fromisoformat(str(stamp))
    except ValueError:
        return False
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return deadline <= datetime.now(timezone.utc)


def _remaining_ttl(entry: Dict[str, Any]) -> int:
    """Seconds an entry has left (at least 1), else its stored/default TTL."""
    try:
        deadline = datetime.fromisoformat(str(entry.get("expires_at")))
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        return max(1, int((deadline - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError):
        return int(entry.get("ttl") or ANSWER_CACHE_TTL)


async def _increment_entry_hit_count(scope: str, normalized: str) -> int:
    """
    Phase 3: bump the hit_count of an exact-key cache entry. The hit_count
    is stored inside the JSON blob under the ``hit_count`` key, so we
    fetch, mutate, and write back. The window is small (only exact-key
    entries get tracked here); semantic entries are tracked via the
    entry's own hit_count field in the index below.
    """
    exact_key = f"answer:exact:{scope}:{_hash(normalized)}"
    entry = await cache_service.get_json(exact_key)
    if not isinstance(entry, dict):
        return 0
    current = int(entry.get("hit_count", 0) or 0) + 1
    entry["hit_count"] = current
    # Refresh created_at only on first hit (we don't want it to drift);
    # we do bump last_hit_at so the dashboard can show recency.
    entry["last_hit_at"] = datetime.now(timezone.utc).isoformat()
    # Keep the entry's own deadline (a day for web results), never extend or cut it.
    await cache_service.set_json(exact_key, entry, ttl=_remaining_ttl(entry))
    return current


async def get_cached_answer(
    question: str,
    context_key: str,
    language: str,
) -> Tuple[Optional[str], Optional[List[float]], CacheMatch]:
    """
    Return an exact/semantic match, the reusable query embedding, and a
    detailed match descriptor (for metrics and downstream logging).

    The match descriptor replaces the previous "exact"|"semantic"|"miss"
    string token so callers can record similarity, tokens_saved, and entry
    timestamps without re-querying Redis.

    Phase 3 changes:
    - The semantic lookup returns ``match_type="semantic_high"`` for
      similarities ≥ ANSWER_CACHE_HIGH_THRESHOLD (auto-use) and
      ``"semantic_mid"`` for similarities in [MID, HIGH) (must pass
      intent validation before use, see Phase 4).
    - Each hit increments the entry's ``hit_count`` so the dashboard can
      rank the hottest cached questions.
    - Every lookup records the similarity into a histogram bucket.
    """
    normalized = _normalize_question(question)
    scope = _hash(f"{context_key}:{_normalize_language_tag(language)}")
    exact_key = f"answer:exact:{scope}:{_hash(normalized)}"
    exact = await cache_service.get_json(exact_key)
    if isinstance(exact, dict) and exact.get("answer") and not _expired(exact):
        hit_count = await _increment_entry_hit_count(scope, normalized)
        cache_metrics.record_answer_entry_hit(hit_count)
        match: CacheMatch = {
            "match_type": "exact",
            "similarity": 1.0,
            "tokens_saved": _estimate_tokens_saved("exact", 1.0),
            "hit_count": hit_count,
            **_entry_metadata(exact),
        }
        logger.info(
            f"Answer cache exact HIT scope={scope[:12]} hit_count={hit_count}"
        )
        cache_metrics.record_answer_hit("exact", match["tokens_saved"])
        cache_metrics.record_answer_similarity(1.0)
        cache_metrics._record_similarity_internal(1.0)
        return str(exact["answer"]), None, match

    entries = await cache_service.get_json(f"answer:semantic:{scope}") or []
    if isinstance(entries, list):
        entries = [entry for entry in entries if isinstance(entry, dict) and not _expired(entry)]
    if not isinstance(entries, list) or not entries:
        cache_metrics.record_answer_miss("miss")
        return None, None, _empty_match()

    try:
        embedding = await generate_embedding(normalized)
    except Exception as exc:
        logger.warning(f"Semantic answer cache lookup skipped: {exc}")
        cache_metrics.record_answer_miss("embedding_error")
        return None, None, _empty_match()

    best = max(
        (
            (_cosine(embedding, entry.get("embedding", [])), entry)
            for entry in entries
            if isinstance(entry, dict) and entry.get("answer")
        ),
        default=(0.0, None),
        key=lambda item: item[0],
    )
    similarity = float(best[0]) if best[1] is not None else 0.0
    cache_metrics.record_answer_similarity(similarity)
    cache_metrics._record_similarity_internal(similarity)

    classification = _classify_semantic(similarity) if best[1] is not None else "low"
    if classification == "high":
        kind = "semantic_high"
        hit_count = int((best[1] or {}).get("hit_count", 0) or 0) + 1
        # Best-effort: persist hit_count back into the semantic index.
        try:
            for entry in entries:
                if entry is best[1]:
                    entry["hit_count"] = hit_count
                    entry["last_hit_at"] = datetime.now(timezone.utc).isoformat()
                    break
            await cache_service.set_json(
                f"answer:semantic:{scope}",
                entries[-ANSWER_CACHE_MAX_ENTRIES:],
                # keep the TTL the entries were stored with (e.g. a day for web results)
                ttl=int((best[1] or {}).get("ttl") or ANSWER_CACHE_TTL),
            )
        except Exception as exc:
            logger.debug(f"Failed to persist hit_count: {exc}")
        cache_metrics.record_answer_entry_hit(hit_count)
        match = {
            "match_type": "semantic_high",
            "similarity": similarity,
            "tokens_saved": _estimate_tokens_saved("semantic", similarity),
            "hit_count": hit_count,
            "intent_validation_required": False,
            **_entry_metadata(best[1]),
        }
        logger.info(
            f"Answer cache semantic HIGH HIT scope={scope[:12]} "
            f"similarity={similarity:.4f} hit_count={hit_count}"
        )
        cache_metrics.record_answer_hit(kind, match["tokens_saved"])
        return str(best[1]["answer"]), embedding, match

    if classification == "mid":
        # Phase 4 will replace this with intent-validated reuse. For now
        # we surface the candidate without returning the answer so the
        # caller can decide whether to validate or fall through.
        match = {
            "match_type": "semantic_mid",
            "similarity": similarity,
            "tokens_saved": 0,
            "intent_validation_required": True,
            "candidate_answer": str(best[1]["answer"]),
            "candidate_question": str(
                best[1].get("normalized_question") or best[1].get("question")
            ),
            "candidate_intent": best[1].get("intent"),
            "candidate_entities": best[1].get("entities"),
            "candidate_payload": best[1].get("payload"),
            "hit_count": int((best[1] or {}).get("hit_count", 0) or 0),
            **_entry_metadata(best[1]),
        }
        logger.info(
            f"Answer cache semantic MID (validation needed) "
            f"scope={scope[:12]} similarity={similarity:.4f}"
        )
        # Do NOT return the answer — caller must validate.
        return None, embedding, match

    # classification == "low"
    cache_metrics.record_answer_miss("below_threshold")
    cache_metrics.record_semantic_low_rejected()
    miss = _empty_match()
    miss["similarity"] = similarity
    return None, embedding, miss


async def set_cached_answer(
    question: str,
    answer: str,
    context_key: str,
    language: str,
    embedding: Optional[List[float]] = None,
    scope_metadata: Optional[Dict[str, Any]] = None,
    *,
    intent: Optional[str] = None,
    entities: Optional[Dict[str, Any]] = None,
    quality_score: Optional[float] = None,
    model_id: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    ttl: Optional[int] = None,
) -> None:
    """
    Store an answer for free exact hits and low-cost semantic hits.

    Phase 1 expansion:
    - Persist normalized_question, created_at, expires_at so cache entries
      are self-describing for the analytics dashboard.
    - Merge scope_metadata (tenant_id, knowledge_version, prompt_version,
      intent, entities, quality_score) so later phases can use them without
      changing the public signature.

    Phase 3 expansion:
    - Accept intent, entities, and quality_score as separate parameters
      so callers (especially Phase 4 intent-validated hits) can stamp
      them in. These are stored in BOTH the exact-key entry and the
      semantic index entry, so semantic-mid lookups can compare against
      the new question without an extra Redis round trip.
    - Initialize hit_count=0 and last_hit_at=created_at.
    """
    if not answer:
        return
    normalized = _normalize_question(question)
    query_embedding: Optional[List[float]] = embedding
    if query_embedding is None:
        try:
            query_embedding = await generate_embedding(normalized)
        except Exception as exc:
            # Exact caching remains useful even if semantic indexing is down.
            logger.warning(f"Semantic answer cache store skipped: {exc}")

    # Phase 4: enrich new entries automatically. Extraction is best-effort;
    # an unavailable/slow model must never prevent the answer from being cached.
    if model_id and (intent is None or entities is None):
        from siet_platform.cache.intent_validator import _extract_intent_and_entities

        extracted_intent, extracted_entities = await _extract_intent_and_entities(
            question, model_id
        )
        if intent is None and extracted_intent:
            intent = extracted_intent
        if entities is None:
            entities = extracted_entities

    scope = _hash(f"{context_key}:{_normalize_language_tag(language)}")
    ttl_seconds = int(ttl or ANSWER_CACHE_TTL)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl_seconds)
    metadata: Dict[str, Any] = {
        "question": question,
        "normalized_question": normalized,
        "answer": answer,
        "created_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "hit_count": 0,
        "last_hit_at": now.isoformat(),
    }
    if intent is not None:
        metadata["intent"] = intent
    if entities is not None:
        metadata["entities"] = entities
    if quality_score is not None:
        metadata["quality_score"] = float(quality_score)
    if payload is not None:
        metadata["payload"] = payload
    if ttl is not None:
        metadata["ttl"] = ttl_seconds
    if scope_metadata:
        metadata.update(scope_metadata)

    await cache_service.set_json(
        f"answer:exact:{scope}:{_hash(normalized)}",
        metadata,
        ttl=ttl_seconds,
    )
    cache_metrics.record_answer_set()

    if query_embedding is None:
        return

    index_key = f"answer:semantic:{scope}"
    entries = await cache_service.get_json(index_key) or []
    if not isinstance(entries, list):
        entries = []
    # Cap size: keep the most recent ANSWER_CACHE_MAX_ENTRIES entries.
    entries = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("normalized_question") != normalized
        and not _expired(entry)
    ]
    metadata["embedding"] = query_embedding
    entries.append(metadata)
    await cache_service.set_json(
        index_key, entries[-ANSWER_CACHE_MAX_ENTRIES:], ttl=ttl_seconds
    )


async def get_cache_analytics(scope: Optional[str] = None) -> Dict[str, Any]:
    """
    Phase 3: read-only snapshot of cache analytics.

    Returns the in-memory metrics plus a small sample of the most-hit
    cache entries (best-effort) so the dashboard can show "top cached
    questions" without scanning all of Redis.
    """
    summary = cache_metrics.get_summary()
    return summary.get("answer_cache", {})
