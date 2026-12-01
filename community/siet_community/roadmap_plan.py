"""
Learning-plan roadmaps for SIET Space.

A roadmap is a study plan in five stages (พื้นฐาน → แนวคิดหลัก → ฝึกปฏิบัติ →
ประยุกต์ → ทบทวน/ประเมิน). Main nodes run through the stages in order; sub-nodes
hang off the main node they explain in more detail.

Where the content comes from, in this order:

1. the knowledge library, limited to the scope the user picked;
2. the web (Google Search through Gemini) for what the library does not cover,
   when the web mode allows it;
3. the model's own knowledge - and the plan is labelled as such.

Every node carries ``sources`` so the reader can see which of the three it was.
Unless the web is off, every node also gets up to five web pages to read
further, including the nodes the library already covers.
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from loguru import logger

from siet_platform.cache.service import cache_service
from kmitl_rag import answer_reuse, ask as rag, grounding
from siet_platform.retrieval import (
    content_key,
    notebook_source_ids,
    source_full_texts,
    source_summaries,
)
from siet_platform.config import DEFAULT_CACHE_TTL
from siet_roadmap.domain import RoadmapSession
from siet_core.exceptions import ExternalServiceError, InvalidInputError
from siet_platform import knowledge_memory, usage
from siet_platform.ai_helpers import _extract_json, _hash_prompt, _invoke_chat

STAGES: Tuple[str, ...] = ("พื้นฐาน", "แนวคิดหลัก", "ฝึกปฏิบัติ", "ประยุกต์", "ทบทวน/ประเมิน")
# How big a plan is, and how far a node is broken down, is the model's call.
# This is only a ceiling against a runaway answer being stored and drawn.
MAX_NODES = 300
MIN_MAIN_NODES = 3
MAX_LABEL_CHARS = 100
MAX_DESCRIPTION_CHARS = 1400
# Every node is looked up on the web; this is a guard against a runaway plan.
MAX_WEB_TOPICS = 60
MAX_WEB_LINKS_PER_NODE = 5
PASSAGE_CHARS = 1200
FULL_TEXT_PASSAGE_CHARS = 12000
MAX_CATEGORY_CHARS = 48
SHARED_CACHE_TTL = int(os.getenv("ROADMAP_SHARED_CACHE_TTL", str(86400 * 7)) or (86400 * 7))
ROADMAP_PROMPT_VERSION = "learning-plan-v4"


def _max_full_text_chars() -> int:
    """Total character budget for full-document reading (NotebookLM-style deep context)."""
    return _env_int("ROADMAP_MAX_FULL_TEXT_CHARS", 220000, 12000, 400000)


def _blueprint_min_chars() -> int:
    """Run the Stage-1 reader agent when full-document text exceeds this threshold."""
    return _env_int("ROADMAP_BLUEPRINT_MIN_CHARS", 6000, 1000, 100000)


def _plan_max_tokens() -> int:
    """
    Output budget for a whole plan. The shared default (8192) fits about forty
    Thai nodes; a plan whose size the model chooses must not be cut off mid-JSON.
    """
    try:
        return max(8192, int(os.getenv("ROADMAP_LLM_MAX_TOKENS", "32768")))
    except ValueError:
        return 32768


def _min_similarity() -> float:
    """
    A passage below this cosine similarity is treated as being about something
    else. With the workspace's embedding model unrelated text still scores
    0.5-0.64 and on-topic text 0.7+, so the library would otherwise be "cited"
    for any subject at all.
    """
    try:
        return float(os.getenv("ROADMAP_MIN_SIMILARITY", "0.65"))
    except ValueError:
        return 0.65


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def _web_batch_size() -> int:
    """
    Topics per search call. One call returns a handful of pages in total, so a
    few topics per call is what lets each of them get several pages of its own.
    """
    return _env_int("ROADMAP_WEB_BATCH_SIZE", 3, 1, 12)


def _web_concurrency() -> int:
    """Search calls in flight for one plan; they share the chat lane with everyone."""
    return _env_int("ROADMAP_WEB_CONCURRENCY", 4, 1, 10)

_WEB_MARKER_RE = re.compile(r"\s*\[W(\d{1,2})\]")
_SECTION_RE = re.compile(r"^#{2,4}\s*`?([A-Za-z0-9_-]+)`?[^\n]*$", re.MULTILINE)

SYSTEM_PROMPT = (
    "You design comprehensive, structured learning roadmaps and curriculum mind-maps for "
    "university students. Reply with ONE JSON object and nothing else, shaped as "
    '{"title": str, "description": str, "nodes": [{"id": str, "label": str, '
    '"description": str, "category": str, "parent": str or null, "refs": [int], '
    '"from_library": bool}]}.'
)

BLUEPRINT_SYSTEM_PROMPT = (
    "You are a thorough academic document reader and curriculum analyst. "
    "Scan EVERY passage provided from the source document(s) and extract a complete, "
    "lossless hierarchical outline in Markdown that captures the entire structure relevant "
    "to the user's goal. For a degree curriculum (หลักสูตร), you MUST extract: "
    "(1) general info (degree title, total credits, curriculum structure, career paths), "
    "and (2) EVERY academic year, EVERY semester (ภาคการศึกษาที่ 1, ภาคการศึกษาที่ 2, ภาคฤดูร้อน), "
    "and EVERY individual course with its exact Thai/English name, code, and credits if present. "
    "For textbooks or course documents, extract every chapter, section, and concrete sub-topic. "
    "Do NOT summarize away individual courses or skip later years/chapters. "
    "Only report facts present in the passages."
)

WEB_SYSTEM_PROMPT = (
    "You are a study assistant with Google Search. Search before you write, rely on what "
    "the search returns, and never invent a source."
)


# ---------------------------------------------------------------------------
# Shaping the model's answer
# ---------------------------------------------------------------------------


def stage_of(category: Any) -> Optional[str]:
    """Map whatever the model wrote to one of the five stages (None if it is not one)."""
    text = re.sub(r"\s+", "", str(category or ""))
    if not text:
        return None
    for stage in STAGES:
        if text == stage.replace(" ", ""):
            return stage
    # "ทบทวน", "ประเมินผล", "ทบทวนและประเมิน" and similar all mean the last stage.
    if "ทบทวน" in text or "ประเมิน" in text:
        return STAGES[4]
    for stage in STAGES[:4]:
        if stage in text:
            return stage
    return None


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _one_line(value: Any, limit: int) -> str:
    return _clip(" ".join(str(value or "").split()), limit)


def _int_refs(raw: Any, available: int) -> List[int]:
    out: List[int] = []
    for item in raw if isinstance(raw, list) else []:
        try:
            n = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= available and n not in out:
            out.append(n)
    return out


def _clean_category(raw: Any) -> Optional[str]:
    text = _one_line(raw, MAX_CATEGORY_CHARS)
    return text or None


def normalize_plan(
    payload: Dict[str, Any],
    node_count: Optional[int] = None,
    passages: int = 0,
    *,
    max_depth: int = 1,
    preserve_categories: bool = False,
) -> Dict[str, Any]:
    """
    Turn the model's JSON into the stored shape.

    ``node_count`` is the size the learner asked for; without it the plan keeps
    every node the model wrote (up to ``MAX_NODES``).

    ``max_depth`` controls how deep the initial tree may go (1 = main -> sub,
    2 = main -> sub -> detail, matching the 3-column NotebookLM-style layout).
    ``preserve_categories`` keeps document-native section categories (such as
    "ข้อมูลทั่วไป", "แผนการศึกษาปีที่ 1".."ปีที่ 4") in document order when
    the model did not use the 5 default learning stages.

    Ids are reissued (``n1``, ``n2``…), sub-nodes inherit their parent's
    category, and edges are derived (main → next main, parent → child) rather
    than trusted from the model.
    """
    max_depth = max(1, min(int(max_depth), MAX_DEPTH))
    raw_nodes = [n for n in (payload.get("nodes") or []) if isinstance(n, dict)]
    labelled = []
    for raw in raw_nodes:
        label = _one_line(raw.get("label") or raw.get("title"), MAX_LABEL_CHARS)
        if label:
            labelled.append((str(raw.get("id") or "").strip(), raw, label))
    old_ids = {old for old, _, _ in labelled if old}

    mains: List[Dict[str, Any]] = []
    subs: List[Tuple[str, Dict[str, Any]]] = []
    parent_of: Dict[str, str] = {}
    for position, (old_id, raw, label) in enumerate(labelled):
        parent = str(raw.get("parent") or "").strip()
        from_library = bool(raw.get("from_library")) and passages > 0
        node = {
            "_old": old_id or f"_{position}",
            "label": label,
            "description": _clip(raw.get("description") or raw.get("detail"), MAX_DESCRIPTION_CHARS),
            # Passage numbers count only when the model says they cover the node.
            "refs": _int_refs(raw.get("refs"), passages) if from_library else [],
            "from_library": from_library,
        }
        if parent and parent in old_ids and parent != old_id:
            subs.append((parent, node))
            if old_id:
                parent_of[old_id] = parent
        else:
            node["_stage"] = stage_of(raw.get("category"))
            node["_raw_category"] = _clean_category(raw.get("category"))
            node["_position"] = position
            mains.append(node)

    if len(mains) < MIN_MAIN_NODES:
        raise ExternalServiceError("AI สร้างแผนได้ไม่ครบ ลองใหม่อีกครั้งหรือปรับหัวข้อให้ชัดขึ้น")

    limit = max(MIN_MAIN_NODES, min(int(node_count), MAX_NODES)) if node_count else MAX_NODES
    mains = mains[:limit]

    # Decide whether to keep custom document-structure categories (e.g. curriculum
    # years) or enforce the 5 learning stages.
    has_custom_categories = preserve_categories and any(
        node["_stage"] is None and node["_raw_category"] for node in mains
    )
    if has_custom_categories:
        for index, node in enumerate(mains):
            node["_final_category"] = (
                node["_raw_category"]
                or node["_stage"]
                or f"หมวดที่ {index + 1}"
            )
        mains.sort(key=lambda n: n["_position"])
    else:
        # Stages the model left out or misnamed are filled in by position, then the
        # main nodes are sorted so the plan never steps back to an earlier stage.
        for index, node in enumerate(mains):
            if node["_stage"] is None:
                node["_stage"] = STAGES[min(len(STAGES) - 1, index * len(STAGES) // len(mains))]
            node["_final_category"] = node["_stage"]
        mains.sort(key=lambda n: (STAGES.index(n["_stage"]), n["_position"]))

    new_id: Dict[str, str] = {}
    level_of: Dict[str, int] = {}
    nodes: List[Dict[str, Any]] = []
    for order, node in enumerate(mains, start=1):
        nid = f"n{order}"
        new_id[node["_old"]] = nid
        level_of[nid] = 0
        nodes.append(
            {
                "id": nid,
                "label": node["label"],
                "description": node["description"],
                "category": node["_final_category"],
                "parent": None,
                "level": 0,
                "order": order,
                "refs": node["refs"],
                "from_library": node["from_library"],
            }
        )

    by_id = {n["id"]: n for n in nodes}
    child_count: Dict[str, int] = {}

    def _resolve_ancestor(old_parent: str) -> Optional[str]:
        """Walk up until we find an already-placed parent whose depth < max_depth."""
        cur = old_parent
        seen: Set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            placed = new_id.get(cur)
            if placed and level_of.get(placed, 0) < max_depth:
                return placed
            cur = parent_of.get(cur, "")
        return None

    # Place level-1 children first, then deeper levels (level-2 details), so
    # children work regardless of the order the model listed them in JSON.
    remaining = list(subs)
    for target_level in range(1, max_depth + 1):
        still_pending: List[Tuple[str, Dict[str, Any]]] = []
        for parent_old, node in remaining:
            if len(nodes) >= limit:
                break
            placed_parent = new_id.get(parent_old)
            if placed_parent is not None and level_of.get(placed_parent, 0) == target_level - 1:
                child_count[placed_parent] = child_count.get(placed_parent, 0) + 1
                node_id = f"n{len(nodes) + 1}"
                new_id[node["_old"]] = node_id
                level_of[node_id] = target_level
                entry = {
                    "id": node_id,
                    "label": node["label"],
                    "description": node["description"],
                    "category": by_id[placed_parent]["category"],
                    "parent": placed_parent,
                    "level": target_level,
                    "order": child_count[placed_parent],
                    "refs": node["refs"],
                    "from_library": node["from_library"],
                }
                nodes.append(entry)
                by_id[node_id] = entry
            else:
                still_pending.append((parent_old, node))
        remaining = still_pending

    # Roll up any nodes deeper than max_depth (or out-of-order descendants) onto
    # their closest valid ancestor so nothing useful is dropped silently.
    for parent_old, node in remaining:
        if len(nodes) >= limit:
            break
        parent_id = _resolve_ancestor(parent_old)
        if not parent_id:
            continue  # its main node was trimmed away or cyclic
        child_count[parent_id] = child_count.get(parent_id, 0) + 1
        node_id = f"n{len(nodes) + 1}"
        lvl = level_of[parent_id] + 1
        new_id[node["_old"]] = node_id
        level_of[node_id] = lvl
        entry = {
            "id": node_id,
            "label": node["label"],
            "description": node["description"],
            "category": by_id[parent_id]["category"],
            "parent": parent_id,
            "level": lvl,
            "order": child_count[parent_id],
            "refs": node["refs"],
            "from_library": node["from_library"],
        }
        nodes.append(entry)
        by_id[node_id] = entry

    return {
        "title": _one_line(payload.get("title"), 200) or "แผนการเรียน",
        "description": _clip(payload.get("description"), MAX_DESCRIPTION_CHARS),
        "nodes": nodes,
        "edges": derive_edges(nodes),
    }


def derive_edges(nodes: Sequence[Dict[str, Any]]) -> List[Dict[str, str]]:
    """main → next main, and parent → child."""
    mains = sorted((n for n in nodes if not n.get("parent")), key=lambda n: n.get("order") or 0)
    edges = [{"source": a["id"], "target": b["id"]} for a, b in zip(mains, mains[1:])]
    edges += [{"source": str(n["parent"]), "target": n["id"]} for n in nodes if n.get("parent")]
    return edges


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def _library_source(passage: Dict[str, Any], meta: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    info = meta.get(str(passage.get("id") or ""))
    if info:
        scope = info["scope"]
        origin = f"คลังวิชา {info['room_code']}" if scope == "course" and info.get("room_code") else (
            "ไฟล์ของฉัน" if scope == "personal" else "คลังความรู้"
        )
        return {"kind": "library", "title": info["title"], "scope": scope, "origin": origin}
    # Not an uploaded library document: a notebook an admin/teacher shares.
    return {
        "kind": "library",
        "title": str(passage.get("title") or "เอกสารในคลังความรู้"),
        "scope": "shared",
        "origin": "Notebook ที่อาจารย์แชร์",
    }


def attach_library_sources(
    nodes: List[Dict[str, Any]], passages: Sequence[Dict[str, Any]], meta: Dict[str, Dict[str, Any]]
) -> None:
    """Replace each node's passage numbers with the documents they came from."""
    for node in nodes:
        sources: List[Dict[str, Any]] = []
        for ref in node.pop("refs", []) or []:
            source = _library_source(passages[ref - 1], meta)
            if source not in sources:
                sources.append(source)
        node.pop("from_library", None)
        node["sources"] = sources


def parse_web_sections(text: str) -> Dict[str, Tuple[str, List[int]]]:
    """
    ``### n3`` blocks → ``{"n3": (text without markers, [web source numbers])}``.
    """
    out: Dict[str, Tuple[str, List[int]]] = {}
    matches = list(_SECTION_RE.finditer(text or ""))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[match.end():end].strip()
        refs: List[int] = []
        for raw in _WEB_MARKER_RE.findall(body):
            if int(raw) not in refs:
                refs.append(int(raw))
        clean = _WEB_MARKER_RE.sub("", body).strip()
        if clean:
            out[match.group(1)] = (clean, refs)
    return out


def public_nodes(nodes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    The copy of the nodes that goes into a shared post: a source that is the
    author's private file keeps no title, only the fact that one was used.
    """
    out: List[Dict[str, Any]] = []
    for node in nodes:
        sources: List[Dict[str, Any]] = []
        for source in node.get("sources") or []:
            if source.get("kind") == "library" and source.get("scope") == "personal":
                source = {"kind": "private"}
            elif source.get("kind") == "library":
                # "ไฟล์ของฉัน" is the author's wording; readers get the neutral form.
                source = {k: v for k, v in source.items() if k != "scope"}
            if source not in sources:
                sources.append(source)
        out.append({**node, "sources": sources})
    return out


def grounding_label(library: bool, web: bool) -> str:
    if library and web:
        return "อ้างอิง: คลังความรู้ + เว็บ"
    if library:
        return "อ้างอิง: คลังความรู้"
    if web:
        return "อ้างอิง: เว็บ"
    return "ไม่ได้อ้างอิงคลังความรู้"


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


def _passage_block(passages: Sequence[Dict[str, Any]], *, compact: bool = False) -> str:
    if not passages:
        return (
            "No library passages were found for this goal: set refs to [] and from_library "
            "to false for every node."
        )
    lines = [
        "Library passages, numbered. Build the plan on them wherever they are relevant, and "
        "keep their exact terms, course names, course codes, credits, years/semesters, chapter names and assessment details:"
    ]
    for passage in passages:
        kind = str(passage.get("kind") or "")
        if compact:
            limit = 600 if kind == "full_text" else PASSAGE_CHARS
        else:
            limit = FULL_TEXT_PASSAGE_CHARS if kind in ("full_text", "insight", "note") else PASSAGE_CHARS
        lines.append(f"[{passage['index']}] ({passage['title']})\n{str(passage['snippet'])[:limit]}")
    lines.append(
        "refs = the passage numbers a node's description relies on ([] when none). "
        "from_library = true only when the passages really cover that node. A passage about "
        "a different subject than the learner's goal must be ignored: refs [] and "
        "from_library false."
    )
    return "\n\n".join(lines)


LEVELS = {
    "beginner": "a complete beginner: start from the very basics and explain every new term",
    "intermediate": "knows the basics already: keep the first steps short and go deeper",
    "advanced": "already competent: skip the basics and focus on advanced topics, depth and edge cases",
}
DURATIONS = {
    "1w": "one week",
    "2w": "two weeks",
    "1m": "one month (about 4 weeks)",
    "semester": "one semester (about 16 weeks)",
}
FOCUSES = {
    "theory": "understanding the concepts and the theory behind them",
    "practice": "hands-on practice: exercises and small tasks at every step",
    "project": "building one project step by step, each main node adding to it",
    "exam": "preparing for an exam: key topics, practice questions and review",
}


def _preference_lines(preferences: Optional[Dict[str, str]]) -> str:
    prefs = preferences or {}
    lines = []
    if prefs.get("level") in LEVELS:
        lines.append(f"- Learner's level: {LEVELS[prefs['level']]}.")
    if prefs.get("duration") in DURATIONS:
        lines.append(
            f"- Time available: {DURATIONS[prefs['duration']]}. Size the plan so it fits that time, and start "
            "each main node's description with when to do it (e.g. week 1, or days 1-2)."
        )
    if prefs.get("focus") in FOCUSES:
        lines.append(f"- Emphasis: {FOCUSES[prefs['focus']]}.")
    return ("About the learner:\n" + "\n".join(lines) + "\n") if lines else ""


def _plan_prompt(
    description: str,
    language: str,
    node_count: Optional[int],
    passages: Sequence[Dict[str, Any]],
    preferences: Optional[Dict[str, str]] = None,
    *,
    deep: bool = False,
    blueprint: str = "",
) -> str:
    if node_count:
        mains = max(MIN_MAIN_NODES, min(node_count, round(node_count * 0.6)))
        size = f"Produce exactly {node_count} nodes: about {mains} main nodes and the rest sub-nodes.\n"
    else:
        # Without "be thorough" the model returns a flat list of 6-9 main nodes
        # for almost any goal; with it the plans branch and grow with the subject.
        size = (
            "You decide how many nodes the plan needs; there is no limit (up to 200 nodes). "
            "Be thorough and comprehensive: cover EVERY major section, year/semester, course, "
            "or topic from the source material without skipping steps or collapsing lists into "
            "a single generic node. Let the size follow the subject: a narrow goal stays short, "
            "a full curriculum or broad document is rich and complete. Never repeat a node to "
            "make the plan look bigger.\n"
        )

    if deep:
        structure_rules = (
            "- Build a rich hierarchical tree up to 3 levels deep using `parent`:\n"
            "  * Level 0 (main nodes, `parent: null`): major sections or phases in logical/chronological order.\n"
            "  * Level 1 (sub-nodes, `parent: <main node id>`): sub-sections such as semesters "
            "(e.g. ภาคการศึกษาที่ 1, ภาคการศึกษาที่ 2, ภาคการศึกษาฤดูร้อน), core pillars, or sub-modules.\n"
            "  * Level 2 (detail nodes, `parent: <sub-node id>`): individual courses, concrete topics, "
            "or specific items (e.g. EVERY subject taught in EVERY semester including Year 3, Year 4, "
            "and Summer internship, plus key items under overview such as degree name, credits, and careers — "
            "do NOT leave later years or semesters empty when courses exist in the document).\n"
            "- Category for main nodes: if the source is a structured academic curriculum or document "
            "(e.g. หลักสูตร 4 ปี), use natural section categories matching the document "
            "(such as 'ข้อมูลทั่วไปและโครงสร้างหลักสูตร', 'แผนการศึกษาปีที่ 1', 'แผนการศึกษาปีที่ 2', "
            "'แผนการศึกษาปีที่ 3', 'แผนการศึกษาปีที่ 4') in exact order. Otherwise, use the five learning "
            f"stages: {', '.join(STAGES)}.\n"
            "- label: clear, accurate name from the document (up to 80 characters, keep exact course/section titles). "
            "description: 2-4 detailed sentences including concrete facts (course code, credits, prerequisites, "
            "core topics, or learning outcomes) grounded in the passages.\n\n"
        )
    else:
        structure_rules = (
            "- Main nodes have parent null and are listed in learning order. Each main node's "
            f"category is exactly one of: {', '.join(STAGES)}. Move through those stages in that "
            "order; a stage may hold several main nodes.\n"
            "- A sub-node has parent = the id of the main node it explains in more detail. Give "
            "sub-nodes to the main nodes that need breaking down, as many as each one needs.\n"
            "- label: a short name, at most 40 characters. description: 1-3 sentences on what to "
            "learn and how the learner can tell they have got it.\n\n"
        )

    blueprint_block = (
        "Pre-extracted complete document blueprint (Stage-1 Reader Agent). "
        "Include EVERY section, year, semester, and course listed below in your 3-level tree "
        "unless irrelevant to the learner's goal:\n\n"
        f"{blueprint.strip()}\n\n"
        if blueprint and blueprint.strip()
        else ""
    )

    return (
        f"Learner's goal:\n{description}\n\n"
        + _preference_lines(preferences)
        + f"Write everything in language code {language}.\n"
        + size
        + structure_rules
        + blueprint_block
        + _passage_block(passages, compact=bool(blueprint and blueprint.strip()))
    )


def _web_prompt(title: str, language: str, topics: Sequence[Dict[str, Any]]) -> str:
    listing = "\n".join(f"- {t['id']}: {t['label']} — {t.get('description') or ''}"[:400] for t in topics)
    return (
        f'A student is following the learning plan "{title}". For each topic below, search the '
        f"web and write 3-5 sentences in language code {language}: concrete facts that help "
        "learn it, and good free resources by name. Base the sentences on different pages - "
        f"official documentation, tutorials, courses - so each topic draws on up to "
        f"{MAX_WEB_LINKS_PER_NODE} distinct pages. Use exactly this format, one block per "
        "topic, and no other text:\n### <topic id>\n<your sentences>\n\nTopics:\n" + listing
    )


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


async def resolve_web_links(sources: List[Dict[str, Any]], *, transport: Any = None) -> None:
    """
    Swap the search tool's temporary redirect links for the pages they lead to.

    A roadmap is kept and shared, so it needs the real address; a link that
    cannot be read in time simply stays as it was. Only the redirect itself is
    read: the page is never contacted, since many sites are slow, refuse HEAD
    or refuse servers, and still show the page to a reader.
    """
    import httpx

    async def follow(client: "httpx.AsyncClient", source: Dict[str, Any]) -> None:
        try:
            response = await client.head(source["url"])
            location = response.headers.get("location")
            if response.is_redirect and location:
                final = str(response.url.join(location))
                if final.startswith(("http://", "https://")):
                    source["url"] = final
        except Exception as exc:
            logger.debug(f"roadmap: could not resolve {source.get('title')}: {exc}")

    if not sources:
        return
    async with httpx.AsyncClient(follow_redirects=False, timeout=6, transport=transport) as client:
        await asyncio.gather(*(follow(client, source) for source in sources))


def relevant_passages(passages: Sequence[Dict[str, Any]], *, picked: bool) -> List[Dict[str, Any]]:
    """
    Drop passages that are not about the goal and renumber the rest from 1.

    ``picked`` (the user chose specific documents) keeps everything: reading
    that document is exactly what was asked for.
    """
    if picked:
        kept = list(passages)
    else:
        floor = _min_similarity()
        kept = [p for p in passages if p.get("score") is None or float(p["score"] or 0) >= floor]
    return [{**p, "index": i} for i, p in enumerate(kept, start=1)]


async def _research_batch(
    *, title: str, language: str, topics: Sequence[Dict[str, Any]], owner_id: str
) -> Dict[str, Any]:
    """One search-grounded call for a few topics; same result shape as :func:`research_on_web`."""
    prompt = _web_prompt(title, language, topics)
    reply: Dict[str, Any] = {}
    sources: List[Dict[str, Any]] = []
    chunk_map: Dict[int, int] = {}
    # The model sometimes answers from memory without searching, and does so in
    # streaks when calls come close together; wait a moment and ask once more
    # before giving up on web support for these topics.
    for attempt in (1, 2):
        if attempt > 1:
            await asyncio.sleep(2)
        try:
            reply = await grounding.invoke_chat(
                prompt=prompt if attempt == 1 else prompt + "\n\nYou must run Google Search for every topic.",
                system=WEB_SYSTEM_PROMPT,
                owner_id=owner_id,
                use_search=True,
            )
        except Exception as exc:
            # The plan itself is already made; web support is an extra.
            logger.warning(f"roadmap: web research failed, continuing without it: {exc}")
            return {"available": False, "notes": {}, "sources": []}
        if not reply.get("search_available"):
            return {"available": False, "notes": {}, "sources": []}
        sources, chunk_map = grounding.web_sources(
            reply.get("metadata"), limit=MAX_WEB_LINKS_PER_NODE * len(topics)
        )
        if sources:
            break
        logger.info(f"roadmap: web research attempt {attempt} returned no pages")
    await resolve_web_links(sources)
    by_index = {s["index"]: {"kind": "web", "title": s["title"], "url": s["url"]} for s in sources}
    marked = grounding.insert_web_markers(reply.get("text") or "", reply.get("metadata"), chunk_map)
    notes = {
        node_id: (text, [by_index[i] for i in refs if i in by_index])
        for node_id, (text, refs) in parse_web_sections(marked).items()
    }
    return {"available": True, "notes": notes, "sources": list(by_index.values())}


async def research_on_web(
    *, title: str, language: str, topics: Sequence[Dict[str, Any]], owner_id: str
) -> Dict[str, Any]:
    """
    Search the web for ``topics``, a few per call, several calls at a time.

    Returns ``{"available": bool, "notes": {node id: (text, [source])}, "sources": [...]}``.
    ``available`` is False when the configured model cannot search; that is
    reported to the user, never an error.
    """
    topics = list(topics[:MAX_WEB_TOPICS])
    if not topics:
        return {"available": True, "notes": {}, "sources": []}
    size = _web_batch_size()
    batches = [topics[i : i + size] for i in range(0, len(topics), size)]
    gate = asyncio.Semaphore(_web_concurrency())

    async def run(batch: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        async with gate:
            return await _research_batch(title=title, language=language, topics=batch, owner_id=owner_id)

    results = await asyncio.gather(*(run(batch) for batch in batches))
    notes: Dict[str, Tuple[str, List[Dict[str, Any]]]] = {}
    pages: Dict[str, Dict[str, Any]] = {}
    for result in results:
        notes.update(result["notes"])
        for page in result["sources"]:
            pages.setdefault(page["url"], page)
    logger.info(
        f"roadmap: web research for {len(topics)} topics in {len(batches)} calls: "
        f"{len(notes)} notes, {len(pages)} pages"
    )
    return {
        "available": any(result["available"] for result in results),
        "notes": notes,
        "sources": list(pages.values()),
    }


def _add_web_pages(node: Dict[str, Any], pages: Sequence[Dict[str, Any]]) -> None:
    """Add pages the node does not list yet, up to MAX_WEB_LINKS_PER_NODE web pages."""
    current = list(node.get("sources") or [])
    room = MAX_WEB_LINKS_PER_NODE - sum(1 for s in current if s.get("kind") == "web")
    for page in pages:
        if room <= 0:
            break
        if page not in current:
            current.append(page)
            room -= 1
    node["sources"] = current


def apply_web_notes(
    nodes: List[Dict[str, Any]],
    notes: Dict[str, Tuple[str, List[Dict[str, Any]]]],
    *,
    require_source: bool = True,
    note_ids: Optional[Set[str]] = None,
) -> int:
    """
    Add each web note's pages to its node and return how many nodes were updated.

    The note's text goes into the description only for ``note_ids`` (all nodes
    when None); the other nodes get the pages as further reading. With
    ``require_source`` a note is used only when it can be tied to a page.
    """
    updated = 0
    for node in nodes:
        note = notes.get(node["id"])
        if not note:
            continue
        text, sources = note
        if require_source and not sources:
            continue
        with_text = note_ids is None or node["id"] in note_ids
        if not with_text and not sources:
            continue
        if with_text:
            node["description"] = _clip(f"{node.get('description') or ''}\n\n{text}".strip(), MAX_DESCRIPTION_CHARS)
        _add_web_pages(node, sources)
        updated += 1
    return updated


def merge_research(
    nodes: List[Dict[str, Any]], research: Dict[str, Any], *, note_ids: Optional[Set[str]] = None
) -> bool:
    """
    Fold the web research into the nodes; True when the web was really used.

    Normally each note names its pages. When the search returned pages but
    none could be pinned to a sentence, the notes are still kept and the pages
    are listed for the whole plan instead of per node.
    """
    if apply_web_notes(nodes, research["notes"], note_ids=note_ids) > 0:
        return True
    if research["sources"] and research["notes"]:
        return apply_web_notes(nodes, research["notes"], require_source=False, note_ids=note_ids) > 0
    return False


def web_topics(nodes: Sequence[Dict[str, Any]], mode: str) -> List[Dict[str, Any]]:
    """
    Which nodes to look up: all of them unless the web is off.

    Nodes the library does not cover come first, so they are the ones kept when
    a runaway plan hits MAX_WEB_TOPICS.
    """
    if mode == grounding.WEB_OFF:
        return []
    uncovered = [n for n in nodes if not n.get("sources")]
    covered = [n for n in nodes if n.get("sources")]
    return (uncovered + covered)[:MAX_WEB_TOPICS]


def web_note_ids(nodes: Sequence[Dict[str, Any]], mode: str) -> Set[str]:
    """
    Whose description takes the web's text: (always) every node, (auto) only
    those the library does not cover. The rest get the pages as further reading.
    """
    if mode == grounding.WEB_OFF:
        return set()
    if mode == grounding.WEB_ALWAYS:
        return {n["id"] for n in nodes}
    return {n["id"] for n in nodes if not n.get("sources")}


def _merge_passages(*groups: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deduplicate passages by content fingerprint and renumber from 1."""
    merged: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for group in groups:
        for item in group or []:
            if not isinstance(item, dict):
                continue
            snippet = str(item.get("snippet") or item.get("content") or "").strip()
            if not snippet:
                continue
            key = content_key(snippet)
            if key in seen:
                continue
            seen.add(key)
            merged.append(
                {
                    **item,
                    "index": len(merged) + 1,
                    "snippet": snippet,
                }
            )
    return merged


async def _gather_deep_passages(
    query: str,
    notebook_ids: Sequence[str],
    source_ids: Optional[Sequence[str]],
    *,
    picked: bool,
    max_full_text_chars: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    NotebookLM-style deep document retrieval for roadmaps.

    1. Runs scoped vector/summary retrieval first (including saved AI Memory notes).
    2. For picked sources (or the top matching sources / small notebooks), fetches
       ``source.full_text`` in generous section windows so the model sees every
       year, semester, course, and chapter instead of only 6 snippets.
    """
    found = await rag.retrieve(
        query, list(notebook_ids), allow_global_fallback=False, source_ids=source_ids
    )
    base_passages = relevant_passages(found, picked=picked)

    # Identify which concrete sources should be read in full.
    target_sources: List[str] = []
    if source_ids:
        target_sources = [str(s) for s in dict.fromkeys(source_ids) if str(s).startswith("source:")][:4]
    else:
        for p in base_passages:
            pid = str(p.get("id") or "")
            if pid.startswith("source:") and pid not in target_sources:
                target_sources.append(pid)
            if len(target_sources) >= 2:
                break
        if not target_sources and notebook_ids:
            nb_sources = await notebook_source_ids(notebook_ids, limit=3)
            if nb_sources and len(nb_sources) <= 3:
                target_sources = nb_sources

    if not target_sources:
        return base_passages

    budget = max_full_text_chars if max_full_text_chars is not None else _max_full_text_chars()
    full_sections = await source_full_texts(
        target_sources,
        chunk_chars=FULL_TEXT_PASSAGE_CHARS,
        max_chunks_per_source=20,
        max_total_chars=budget,
        query=query,
    )
    summaries = await source_summaries(target_sources, limit=3)

    if not full_sections and not summaries:
        return base_passages

    # Full-document sections + dense summaries + high-signal retrieved passages
    # (which include any previously persisted [AI Memory] notes in the notebook).
    return _merge_passages(full_sections, summaries, base_passages)


async def _extract_document_blueprint(
    *,
    description: str,
    language: str,
    passages: Sequence[Dict[str, Any]],
    owner_id: str,
) -> str:
    """
    Stage-1 Reader Agent: scan long full-text passages and extract a lossless
    structured outline (every year, semester, course, credit, chapter) before
    the Synthesizer builds the 3-level roadmap JSON.
    """
    full_chars = sum(
        len(str(p.get("snippet") or ""))
        for p in passages
        if str(p.get("kind") or "") in ("full_text", "insight")
    )
    if full_chars < _blueprint_min_chars():
        return ""
    prompt = (
        f"Learner's goal:\n{description}\n\n"
        f"Output language code: {language}\n\n"
        "Read ALL passages below carefully and produce a complete hierarchical Markdown "
        "blueprint of every section, academic year, semester, course (with code/credits if present), "
        "overview fact, and key sub-topic relevant to the goal.\n\n"
        + _passage_block(passages)
    )
    try:
        blueprint = await _invoke_chat(
            prompt=prompt,
            system=BLUEPRINT_SYSTEM_PROMPT,
            owner_id=owner_id,
            max_tokens=_plan_max_tokens(),
        )
        return str(blueprint or "").strip()
    except Exception as exc:
        logger.warning(f"roadmap: stage-1 blueprint extraction skipped: {exc}")
        return ""


async def _shared_roadmap_scope_key(
    *,
    notebook_ids: Sequence[str],
    source_ids: Optional[Sequence[str]],
    node_count: Optional[int],
    language: str,
    web_mode: str,
    preferences: Optional[Dict[str, str]],
) -> str:
    """
    Cross-user semantic cache scope key for shared/course roadmaps.

    Includes notebook content fingerprints so adding or updating a document
    invalidates cached roadmaps automatically, and omits ``owner_id`` so
    students asking for the same curriculum/topic reuse the rich roadmap.
    """
    prints = await answer_reuse.notebook_fingerprints(list(notebook_ids or []))
    return _hash_prompt(
        {
            "kind": ROADMAP_PROMPT_VERSION,
            "n": node_count or "auto",
            "lang": language,
            "web": web_mode,
            "scope": sorted(str(n) for n in (notebook_ids or [])),
            "sources": sorted(str(s) for s in (source_ids or [])) if source_ids is not None else None,
            "prefs": sorted((preferences or {}).items()),
            "fingerprints": sorted(prints.items()),
        }
    )


def _build_roadmap_memory_markdown(
    plan: Dict[str, Any],
    blueprint: str = "",
    web_research: Optional[Dict[str, Any]] = None,
) -> str:
    """Render a generated roadmap + extracted blueprint + verified web facts into a retrievable note."""
    lines: List[str] = [f"# {plan.get('title') or 'แผนการเรียน'}"]
    if plan.get("description"):
        lines.append(str(plan["description"]))

    if blueprint:
        lines.append("\n## โครงสร้างรายละเอียดจากเอกสาร")
        lines.append(blueprint[:12000])
    else:
        nodes = plan.get("nodes") or []
        by_parent: Dict[Optional[str], List[Dict[str, Any]]] = {}
        for n in nodes:
            by_parent.setdefault(n.get("parent"), []).append(n)
        lines.append("\n## โครงสร้างแผนการเรียน")
        for main in by_parent.get(None, []):
            lines.append(f"\n### {main.get('label')} ({main.get('category') or ''})")
            if main.get("description"):
                lines.append(str(main["description"]))
            for sub in by_parent.get(main["id"], []):
                lines.append(f"- **{sub.get('label')}**: {sub.get('description') or ''}")
                for detail in by_parent.get(sub["id"], []):
                    lines.append(f"  - {detail.get('label')}: {detail.get('description') or ''}")

    notes_map = (web_research or {}).get("notes") or {}
    if notes_map:
        by_id = {str(n.get("id")): n for n in (plan.get("nodes") or [])}
        web_lines: List[str] = []
        for nid, (text, srcs) in list(notes_map.items())[:25]:
            if not text or not srcs:
                continue
            label = (by_id.get(nid) or {}).get("label") or nid
            urls = ", ".join(str(s.get("url") or "") for s in srcs[:3] if s.get("url"))
            web_lines.append(f"- **{label}**: {text}" + (f" ({urls})" if urls else ""))
        if web_lines:
            lines.append("\n## ข้อมูลเสริมจากเว็บที่ตรวจสอบแล้ว")
            lines.extend(web_lines)

    return "\n".join(lines).strip()


async def generate_plan(
    *,
    owner_id: str,
    description: str,
    language: str = "th",
    node_count: Optional[int] = None,
    title: Optional[str] = None,
    notebook_ids: Optional[Sequence[str]] = None,
    source_ids: Optional[Sequence[str]] = None,
    web_mode: str = grounding.WEB_AUTO,
    scope_label: str = "",
    settings: Optional[Dict[str, Any]] = None,
    report: Optional[Dict[str, Any]] = None,
    preferences: Optional[Dict[str, str]] = None,
    files_only: Optional[bool] = None,
) -> RoadmapSession:
    """
    Generate, ground and store a learning plan for ``owner_id``.

    Uses deep full-text reading + Stage-1 blueprint extraction + 3-level tree
    synthesis (MAIN -> SUB -> DETAIL). For shared/course scopes (no personal
    files), results are reused semantically across users and verified knowledge
    is remembered back into the notebook's knowledge memory.
    """
    usage.set_context(
        feature="roadmap",
        user_id=int(owner_id) if str(owner_id).isdigit() else None,
    )
    from siet_platform import library

    description = (description or "").strip()
    if not description:
        raise InvalidInputError("กรุณาบอกเรื่องหรือเป้าหมายที่อยากเรียน")
    if node_count is not None and (node_count < MIN_MAIN_NODES or node_count > MAX_NODES):
        raise InvalidInputError(f"จำนวนหัวข้อต้องอยู่ระหว่าง {MIN_MAIN_NODES} ถึง {MAX_NODES}")
    web_mode = grounding.effective_web_mode(web_mode)

    # The library is searched only inside the chosen scope - never the whole workspace.
    passages: List[Dict[str, Any]] = []
    if notebook_ids:
        picked_flag = bool(source_ids) if files_only is None else files_only
        passages = await _gather_deep_passages(
            description, list(notebook_ids), source_ids, picked=picked_flag
        )

    prompt_hash = _hash_prompt(
        {
            "kind": ROADMAP_PROMPT_VERSION,
            "desc": description.lower(),
            "n": node_count or "auto",
            "lang": language,
            "web": web_mode,
            "scope": sorted(notebook_ids or []),
            "sources": sorted(source_ids or []),
            "passages": [content_key(p["snippet"]) for p in passages],
            "prefs": sorted((preferences or {}).items()),
        }
    )

    include_personal = bool((settings or {}).get("include_personal"))
    shared_scope = bool(notebook_ids) and await knowledge_memory.is_shared_scope(
        notebook_ids or [],
        source_ids=source_ids,
        include_personal=include_personal,
    )
    shared_scope_key: Optional[str] = None
    validator_model = ""
    payload: Optional[Dict[str, Any]] = None
    cache_match: Optional[str] = None

    if shared_scope:
        shared_scope_key = await _shared_roadmap_scope_key(
            notebook_ids=notebook_ids or [],
            source_ids=source_ids,
            node_count=node_count,
            language=language,
            web_mode=web_mode,
            preferences=preferences,
        )
        validator_model = await answer_reuse.default_model_id()
        with answer_reuse.cross_user_context(requester_id=owner_id, verify_cross_user=True):
            hit = await answer_reuse.lookup(description, shared_scope_key, language, validator_model)
        if hit and isinstance(hit[0], dict) and hit[0].get("nodes"):
            payload, cache_match = hit[0], hit[1]
            if report is not None:
                report["cached"] = True
                report["cache_match"] = cache_match

    cache_key = f"features:learning-plan:{owner_id}:{prompt_hash}"
    if payload is None:
        cached = await cache_service.get_json(cache_key)
        if cached and isinstance(cached.get("payload"), dict):
            payload = cached["payload"]
            if report is not None:
                report["cached"] = True
                report["cache_match"] = "exact"

    if payload is None:
        # Stage 1: Reader Agent extracts lossless document blueprint for long docs
        blueprint = await _extract_document_blueprint(
            description=description,
            language=language,
            passages=passages,
            owner_id=owner_id,
        )

        # Stage 2: Synthesizer builds full 3-level tree (MAIN -> SUB -> DETAIL)
        raw = await _invoke_chat(
            prompt=_plan_prompt(
                description,
                language,
                node_count,
                passages,
                preferences,
                deep=True,
                blueprint=blueprint,
            ),
            system=SYSTEM_PROMPT,
            owner_id=owner_id,
            max_tokens=_plan_max_tokens(),
        )
        plan = normalize_plan(
            await _extract_json(raw),
            node_count,
            len(passages),
            max_depth=INITIAL_PLAN_DEPTH,
            preserve_categories=bool(passages),
        )
        nodes = plan["nodes"]
        meta = await library.source_metadata([p["id"] for p in passages])
        attach_library_sources(nodes, passages, meta)
        from_library = any(n["sources"] for n in nodes)

        # Stage 3: Web Researcher enriches uncovered topics and attaches reading links
        web_used, web_available, web_sources = False, True, []
        research: Optional[Dict[str, Any]] = None
        topics = web_topics(nodes, web_mode)
        note_ids = web_note_ids(nodes, web_mode)
        web_tried = bool(topics)
        if topics:
            research = await research_on_web(
                title=plan["title"], language=language, topics=topics, owner_id=owner_id
            )
            web_available = research["available"]
            web_used = merge_research(nodes, research, note_ids=note_ids)
            web_sources = research["sources"] if web_used else []

        payload = {
            **plan,
            "grounding": {
                "library": from_library,
                "web": web_used,
                "label": grounding_label(from_library, web_used),
                "scope_label": scope_label,
                "web_mode": web_mode,
                "web_available": web_available,
                # Searched, but nothing that could be cited came back.
                "web_empty": web_tried and web_available and not web_used,
                "web_sources": web_sources,
            },
        }
        await cache_service.set_json(cache_key, {"payload": payload}, ttl=DEFAULT_CACHE_TTL)

        # Stage 4: Cross-user semantic reuse + Persistent Knowledge Memory (shared scopes only)
        if shared_scope and shared_scope_key:
            with answer_reuse.cross_user_context(requester_id=owner_id, verify_cross_user=True):
                await answer_reuse.store(
                    description,
                    shared_scope_key,
                    language,
                    payload,
                    validator_model,
                    ttl=SHARED_CACHE_TTL,
                )
            if from_library or web_used:
                memory_md = _build_roadmap_memory_markdown(plan, blueprint=blueprint, web_research=research)
                await knowledge_memory.remember_knowledge(
                    title=plan.get("title") or description[:120],
                    content=memory_md,
                    notebook_ids=notebook_ids,
                    source_ids=source_ids,
                    kind="roadmap_memory",
                    allow_personal=False,
                    attach_insight=bool(blueprint and source_ids and len(source_ids) == 1),
                )

        if report is not None:
            report["cached"] = False

    session = RoadmapSession(
        owner_id=owner_id,
        title=(title or "").strip() or payload["title"],
        description=payload.get("description") or description[:2000],
        language=language,
        node_count=len(payload["nodes"]),
        nodes=payload["nodes"],
        edges=payload["edges"],
        prompt_hash=prompt_hash,
        settings=settings or {},
        grounding=payload["grounding"],
    )
    await session.save()
    logger.info(
        f"roadmap: plan {session.id} for {owner_id}: {len(payload['nodes'])} nodes, "
        f"library={payload['grounding']['library']} web={payload['grounding']['web']} "
        f"cached={bool((report or {}).get('cached'))} match={cache_match}"
    )
    return session


# ---------------------------------------------------------------------------
# Expanding one node into sub-nodes
# ---------------------------------------------------------------------------

# Initial creation produces up to 3 columns (main -> sub -> detail); interactive
# expansion lets the learner drill down up to 5 levels below a main node (6 columns).
INITIAL_PLAN_DEPTH = 2
MAX_DEPTH = 5  # levels below a main node: main (0) -> 1 -> 2 -> 3 -> 4 -> 5

EXPAND_SYSTEM_PROMPT = (
    "You break one step of a learning plan into smaller steps. Reply with ONE JSON object "
    'and nothing else, shaped as {"nodes": [{"label": str, "description": str, '
    '"refs": [int], "from_library": bool}]}.'
)


def depth_of(nodes: Sequence[Dict[str, Any]], node_id: str) -> int:
    """0 for a main node, 1 for its sub-node, 2 for a detail of that, etc."""
    by_id = {str(n["id"]): n for n in nodes}
    depth, current = 0, by_id.get(str(node_id))
    while current is not None and current.get("parent") and depth <= len(nodes):
        current = by_id.get(str(current["parent"]))
        depth += 1
    return depth


def expansion_block(nodes: Sequence[Dict[str, Any]], node_id: str) -> Optional[str]:
    """Why this node cannot be expanded (shown to the user), or None when it can."""
    if not any(str(n["id"]) == str(node_id) for n in nodes):
        return "ไม่พบหัวข้อนี้ใน Roadmap"
    if depth_of(nodes, node_id) >= MAX_DEPTH:
        return f"หัวข้อนี้อยู่ชั้นลึกสุดแล้ว (ขยายได้ {MAX_DEPTH} ชั้นจากหัวข้อหลัก)"
    if len(nodes) >= MAX_NODES:
        return f"Roadmap นี้มีครบ {MAX_NODES} หัวข้อแล้ว"
    return None


def next_node_ids(nodes: Sequence[Dict[str, Any]], count: int) -> List[str]:
    """Fresh ``n<number>`` ids that do not clash with any id already in the roadmap."""
    taken = {str(n["id"]) for n in nodes}
    numbers = [int(m.group(1)) for m in (re.fullmatch(r"n(\d+)", i) for i in taken) if m]
    out: List[str] = []
    candidate = max(numbers, default=len(nodes))
    while len(out) < count:
        candidate += 1
        if f"n{candidate}" not in taken:
            out.append(f"n{candidate}")
    return out


def build_children(
    payload: Dict[str, Any], nodes: Sequence[Dict[str, Any]], parent: Dict[str, Any], passages: int
) -> List[Dict[str, Any]]:
    """The model's steps as child nodes of ``parent`` - all of them, up to the node ceiling."""
    room = MAX_NODES - len(nodes)
    existing = [n for n in nodes if str(n.get("parent")) == str(parent["id"])]
    known = {_one_line(n.get("label"), MAX_LABEL_CHARS) for n in existing}
    picked: List[Dict[str, Any]] = []
    for raw in payload.get("nodes") or []:
        if not isinstance(raw, dict) or len(picked) >= room:
            continue
        label = _one_line(raw.get("label") or raw.get("title"), MAX_LABEL_CHARS)
        if not label or label in known:
            continue
        known.add(label)
        from_library = bool(raw.get("from_library")) and passages > 0
        picked.append(
            {
                "label": label,
                "description": _clip(raw.get("description"), MAX_DESCRIPTION_CHARS),
                "refs": _int_refs(raw.get("refs"), passages) if from_library else [],
                "from_library": from_library,
            }
        )
    if not picked:
        raise ExternalServiceError("AI ขยายหัวข้อนี้ไม่สำเร็จ ลองใหม่อีกครั้ง")

    level = depth_of(nodes, parent["id"]) + 1
    children = []
    for offset, (node_id, child) in enumerate(zip(next_node_ids(nodes, len(picked)), picked), start=1):
        children.append(
            {
                "id": node_id,
                **child,
                "category": parent.get("category"),
                "parent": str(parent["id"]),
                "level": level,
                "order": len(existing) + offset,
            }
        )
    return children


def graph_fingerprint(nodes: Sequence[Dict[str, Any]]) -> str:
    """Changes whenever a node is added, removed or reworded (sources are ignored)."""
    return _hash_prompt(
        {"nodes": sorted((str(n.get("id")), n.get("label"), n.get("description"), str(n.get("parent") or "")) for n in nodes)}
    )


def _expand_prompt(
    session: RoadmapSession,
    parent: Dict[str, Any],
    siblings: Sequence[Dict[str, Any]],
    passages: Sequence[Dict[str, Any]],
    *,
    retry: bool = False,
) -> str:
    already = "; ".join(str(s.get("label")) for s in siblings) or "none"
    again = "Your last answer had no step that is not already in the list above.\n" if retry else ""
    return (
        f'Learning plan: "{session.title}".\n'
        f'Step to break down: "{parent.get("label")}" — {parent.get("description") or ""}\n'
        f"Steps it already has (do not repeat them): {already}\n{again}\n"
        "Write the smaller steps a learner needs to understand this step in detail, in learning "
        f"order, in language code {session.language}. You decide how many: as many as the step "
        "needs, without padding.\n"
        "- label: a short name, at most 40 characters. description: 1-3 sentences on what to "
        "learn and how the learner can tell they have got it.\n\n" + _passage_block(passages)
    )


async def _draft_children(
    session: RoadmapSession,
    nodes: Sequence[Dict[str, Any]],
    parent: Dict[str, Any],
    passages: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Ask the model for the sub-nodes; how many is its call.

    The one answer that is not accepted is an empty one (nothing usable, or only
    steps the node already has): it is asked again once, then raised so the
    caller refunds the expansion.
    """
    usage.set_context(
        feature="roadmap_expand",
        user_id=int(session.owner_id) if str(session.owner_id).isdigit() else None,
    )
    siblings = [n for n in nodes if str(n.get("parent")) == str(parent["id"])]
    for attempt in range(2):
        raw = await _invoke_chat(
            prompt=_expand_prompt(session, parent, siblings, passages, retry=bool(attempt)),
            system=EXPAND_SYSTEM_PROMPT,
            owner_id=session.owner_id,
            max_tokens=_plan_max_tokens(),
        )
        try:
            return build_children(await _extract_json(raw), nodes, parent, len(passages))
        except ExternalServiceError:
            logger.warning(f"roadmap: expansion of {parent['id']} gave no new step (try {attempt + 1})")
    raise ExternalServiceError("AI ขยายหัวข้อนี้ไม่สำเร็จ ลองใหม่อีกครั้ง")


async def expand_node(
    *,
    session: RoadmapSession,
    node_id: str,
    notebook_ids: Optional[Sequence[str]] = None,
    source_ids: Optional[Sequence[str]] = None,
    web_mode: str = grounding.WEB_AUTO,
    files_only: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """
    Break ``node_id`` into sub-nodes and save the roadmap. Returns the new nodes.

    Uses the same order of knowledge as generation: the library inside the
    given scope, then the web, then the model.
    """
    from siet_platform import library

    nodes: List[Dict[str, Any]] = list(session.nodes or [])
    blocked = expansion_block(nodes, node_id)
    if blocked:
        raise InvalidInputError(blocked)
    parent = next(n for n in nodes if str(n["id"]) == str(node_id))
    web_mode = grounding.effective_web_mode(web_mode)

    passages: List[Dict[str, Any]] = []
    if notebook_ids:
        picked_flag = bool(source_ids) if files_only is None else files_only
        passages = await _gather_deep_passages(
            f"{parent.get('label')} {parent.get('description') or ''}".strip(),
            list(notebook_ids),
            source_ids,
            picked=picked_flag,
            max_full_text_chars=min(60000, _max_full_text_chars()),
        )

    children = await _draft_children(session, nodes, parent, passages)
    meta = await library.source_metadata([p["id"] for p in passages])
    attach_library_sources(children, passages, meta)

    web_used, web_available, pages = False, True, []
    research: Optional[Dict[str, Any]] = None
    topics = web_topics(children, web_mode)
    note_ids = web_note_ids(children, web_mode)
    if topics:
        research = await research_on_web(
            title=session.title, language=session.language, topics=topics, owner_id=session.owner_id
        )
        web_available = research["available"]
        web_used = merge_research(children, research, note_ids=note_ids)
        pages = research["sources"] if web_used else []

    # Remember verified expanded details back into shared notebooks (never private)
    if notebook_ids and (web_used or any(c.get("sources") for c in children)):
        include_personal = bool((session.settings or {}).get("include_personal"))
        if await knowledge_memory.is_shared_scope(
            notebook_ids, source_ids=source_ids, include_personal=include_personal
        ):
            detail_lines = [f"# {session.title} — {parent.get('label')}"]
            for c in children:
                detail_lines.append(f"- **{c.get('label')}**: {c.get('description') or ''}")
            await knowledge_memory.remember_knowledge(
                title=f"{session.title}: {parent.get('label')}",
                content="\n".join(detail_lines),
                notebook_ids=notebook_ids,
                source_ids=source_ids,
                kind="roadmap_expand_memory",
                allow_personal=False,
            )

    info = dict(session.grounding or {})
    info["library"] = bool(info.get("library")) or any(
        s.get("kind") == "library" for child in children for s in child["sources"]
    )
    info["web"] = bool(info.get("web")) or web_used
    info["label"] = grounding_label(info["library"], info["web"])
    info["web_available"] = web_available
    known_urls = {p.get("url") for p in info.get("web_sources") or []}
    info["web_sources"] = (info.get("web_sources") or []) + [p for p in pages if p["url"] not in known_urls]

    session.nodes = nodes + children
    session.edges = list(session.edges or []) + [{"source": str(parent["id"]), "target": c["id"]} for c in children]
    session.grounding = info
    await session.save_graph()
    logger.info(f"roadmap: expanded {node_id} of {session.id} with {len(children)} nodes (web={web_used})")
    return children


def _node_breadcrumb(nodes: Sequence[Dict[str, Any]], node_id: str) -> str:
    """Ancestor labels from main node down to ``node_id`` for pinpoint reference search."""
    by_id = {str(n["id"]): n for n in nodes}
    chain: List[str] = []
    cur = by_id.get(str(node_id))
    seen: Set[str] = set()
    while cur is not None and str(cur["id"]) not in seen:
        seen.add(str(cur["id"]))
        lbl = str(cur.get("label") or "").strip()
        if lbl:
            chain.append(lbl)
        parent = cur.get("parent")
        cur = by_id.get(str(parent)) if parent else None
    chain.reverse()
    return " > ".join(chain)


async def enrich_node_references(
    *,
    session: RoadmapSession,
    node_id: str,
    notebook_ids: Optional[Sequence[str]] = None,
    source_ids: Optional[Sequence[str]] = None,
    include_web: bool = True,
    enrich_description: bool = True,
    files_only: Optional[bool] = None,
) -> Dict[str, Any]:
    """
    Search for additional library and/or web references for a single node
    (at any depth), attach them to the node, persist the updated graph, and
    remember verified findings in shared knowledge memory.
    """
    from siet_platform import library

    usage.set_context(
        feature="roadmap_ref",
        user_id=int(session.owner_id) if str(session.owner_id).isdigit() else None,
    )
    nodes: List[Dict[str, Any]] = [dict(n) for n in (session.nodes or [])]
    target = next((n for n in nodes if str(n.get("id")) == str(node_id)), None)
    if not target:
        raise InvalidInputError("ไม่พบหัวข้อนี้ใน Roadmap")

    before_sources = list(target.get("sources") or [])
    before_keys = {
        (s.get("kind"), s.get("url") or s.get("title"), s.get("origin"))
        for s in before_sources
        if isinstance(s, dict)
    }
    breadcrumb = _node_breadcrumb(nodes, node_id)
    query = f"{breadcrumb} {target.get('description') or ''}".strip()

    # 1. Search the Knowledge Library for additional matching documents
    added_library = False
    if notebook_ids:
        found = await rag.retrieve(
            query,
            list(notebook_ids),
            allow_global_fallback=False,
            source_ids=source_ids,
        )
        picked_flag = bool(source_ids) if files_only is None else files_only
        passages = relevant_passages(found, picked=picked_flag)
        if passages:
            meta = await library.source_metadata([p["id"] for p in passages])
            current = list(target.get("sources") or [])
            for p in passages[:4]:
                src = _library_source(p, meta)
                if src not in current:
                    current.append(src)
                    added_library = True
            target["sources"] = current

    # 2. Search the Web via Gemini Google Search for verified reading links + facts
    web_used, web_available, pages = False, True, []
    web_text = ""
    if include_web:
        topic_for_search = {
            "id": str(target["id"]),
            "label": breadcrumb or str(target.get("label") or ""),
            "description": str(target.get("description") or ""),
        }
        research = await research_on_web(
            title=session.title,
            language=session.language,
            topics=[topic_for_search],
            owner_id=session.owner_id,
        )
        web_available = bool(research.get("available"))
        note_ids = {str(target["id"])} if enrich_description else set()
        web_used = merge_research([target], research, note_ids=note_ids)
        pages = research.get("sources") or [] if web_used else []
        note_entry = (research.get("notes") or {}).get(str(target["id"]))
        if note_entry:
            web_text = str(note_entry[0] or "").strip()

    # 3. Persist updated grounding + graph
    info = dict(session.grounding or {})
    info["library"] = bool(info.get("library")) or added_library or any(
        s.get("kind") == "library" for s in (target.get("sources") or [])
    )
    info["web"] = bool(info.get("web")) or web_used
    info["label"] = grounding_label(info["library"], info["web"])
    info["web_available"] = web_available
    known_urls = {p.get("url") for p in info.get("web_sources") or []}
    info["web_sources"] = (info.get("web_sources") or []) + [p for p in pages if p.get("url") not in known_urls]

    session.nodes = nodes
    session.grounding = info
    await session.save_graph()

    # 4. Remember verified web references in shared knowledge memory (never private)
    if notebook_ids and web_used and pages:
        include_personal = bool((session.settings or {}).get("include_personal"))
        if await knowledge_memory.is_shared_scope(
            notebook_ids, source_ids=source_ids, include_personal=include_personal
        ):
            urls = "\n".join(
                f"- {p.get('title') or p.get('url')}: {p.get('url')}"
                for p in pages[:5]
                if p.get("url")
            )
            mem_content = f"# {session.title} — {breadcrumb}\n\n{web_text or target.get('description') or ''}\n\nแหล่งอ้างอิงเพิ่มเติม:\n{urls}"
            await knowledge_memory.remember_knowledge(
                title=f"แหล่งอ้างอิง: {target.get('label') or breadcrumb}",
                content=mem_content,
                notebook_ids=notebook_ids,
                source_ids=source_ids,
                kind="roadmap_ref_memory",
                allow_personal=False,
            )

    added_sources = [
        s
        for s in (target.get("sources") or [])
        if isinstance(s, dict) and (s.get("kind"), s.get("url") or s.get("title"), s.get("origin")) not in before_keys
    ]
    logger.info(
        f"roadmap: enriched references for {node_id} of {session.id}: +{len(added_sources)} sources (web={web_used})"
    )
    return {
        "node": target,
        "added_sources": added_sources,
        "web_available": web_available,
        "web_used": web_used,
    }


async def ask_node(
    *,
    session: RoadmapSession,
    owner_id: str,
    question: str,
    node_id: Optional[str] = None,
    notebook_ids: Optional[Sequence[str]] = None,
    source_ids: Optional[Sequence[str]] = None,
    web_mode: str = grounding.WEB_AUTO,
    history: Optional[List[Dict[str, str]]] = None,
    personal_notebook_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Answer a learner's question focused on one roadmap node (or the whole plan),
    using deep RAG over the roadmap's knowledge scope + optional web search,
    with cross-user semantic cache reuse for shared scopes.
    """
    clean_q = (question or "").strip()
    if not clean_q:
        raise InvalidInputError("กรุณาพิมพ์คำถามที่ต้องการถาม AI")

    usage.set_context(
        feature="roadmap_ask",
        user_id=int(owner_id) if str(owner_id).isdigit() else None,
    )

    nodes = list(session.nodes or [])
    target = next((n for n in nodes if str(n.get("id")) == str(node_id)), None) if node_id else None
    if node_id and not target:
        raise InvalidInputError("ไม่พบหัวข้อนี้ใน Roadmap")

    breadcrumb = _node_breadcrumb(nodes, str(target["id"])) if target else str(session.title or "Roadmap")
    node_label = str(target.get("label") or "") if target else str(session.title or "Roadmap")
    node_desc = str(target.get("description") or "").strip() if target else str(session.description or "").strip()

    # Build a focused contextual question so deep RAG retrieves the exact
    # section/course and answers directly about the clicked node.
    context_lines = [
        f"บริบทจาก Roadmap: {session.title}",
        f"หัวข้อที่กำลังศึกษา: {breadcrumb}",
    ]
    if node_desc:
        context_lines.append(f"คำอธิบายหัวข้อในแผน: {node_desc[:800]}")
    scoped_question = "\n".join(context_lines) + f"\n\nคำถามของผู้เรียน: {clean_q}"

    web_mode = grounding.effective_web_mode(web_mode)
    lang = session.language or "th"
    use_history = [
        {"role": str(m.get("role") or "user"), "content": str(m.get("content") or "")[:1500]}
        for m in (history or [])[-6:]
        if isinstance(m, dict) and m.get("content")
    ]

    # Cross-user semantic reuse on first-turn questions in shared scopes
    include_personal = bool((session.settings or {}).get("include_personal"))
    shared_scope = (
        not use_history
        and bool(notebook_ids)
        and await knowledge_memory.is_shared_scope(
            notebook_ids or [],
            source_ids=source_ids,
            personal_notebook_id=personal_notebook_id,
            include_personal=include_personal,
        )
    )
    reuse_key: Optional[str] = None
    nb_category_keys: List[tuple[str, str]] = []
    validator_model = ""
    cache_query = f"{breadcrumb} :: {clean_q}"

    if shared_scope:
        reuse_key = await answer_reuse.scope_key(
            notebook_ids=notebook_ids,
            source_ids=source_ids,
            allow_global_fallback=False,
            web=web_mode,
            language=lang,
            model_id=None,
            detail="deep",
        )
        seen_keys = {reuse_key}
        if notebook_ids and (len(list(notebook_ids)) > 1 or source_ids is not None):
            for nb in list(notebook_ids)[:10]:
                if not nb:
                    continue
                cat_key = await answer_reuse.notebook_category_key(
                    notebook_id=str(nb),
                    web=web_mode,
                    language=lang,
                    model_id=None,
                    detail="deep",
                )
                if cat_key not in seen_keys:
                    nb_category_keys.append((str(nb), cat_key))
                    seen_keys.add(cat_key)
        validator_model = await answer_reuse.default_model_id()
        with answer_reuse.cross_user_context(requester_id=owner_id, verify_cross_user=True):
            hit = await answer_reuse.lookup(cache_query, reuse_key, lang, validator_model)
            if not hit and nb_category_keys:
                with answer_reuse.cross_user_context(
                    requester_id=owner_id,
                    verify_cross_user=True,
                    allowed_source_ids=source_ids,
                    force_verify=True,
                ):
                    for _nb, cat_key in nb_category_keys:
                        hit = await answer_reuse.lookup(cache_query, cat_key, lang, validator_model)
                        if hit:
                            break
        if hit and isinstance(hit[0], dict) and hit[0].get("answer"):
            return {
                **hit[0],
                "cached": True,
                "cache_match": hit[1],
                "node_id": str(target["id"]) if target else None,
                "node_label": node_label,
            }

    result = await rag.quick_ask(
        owner_id=owner_id,
        question=scoped_question,
        history=use_history or None,
        language=lang,
        notebook_ids=list(notebook_ids) if notebook_ids else None,
        scope_label=f"Roadmap: {session.title} ({node_label})",
        allow_global_fallback=False,
        source_ids=list(source_ids) if source_ids else None,
        web=web_mode,
        detail="deep",
    )

    if shared_scope and reuse_key and not result.get("fell_back") and not (
        result.get("web_searched") and not result.get("web_used")
    ):
        cited_ids = [
            str(c.get("id") or "")
            for c in (result.get("citations") or [])
            if isinstance(c, dict) and c.get("cited") and str(c.get("id") or "").startswith("source:")
        ]
        with answer_reuse.cross_user_context(
            requester_id=owner_id,
            verify_cross_user=True,
            cited_source_ids=cited_ids or None,
        ):
            await answer_reuse.store(
                cache_query,
                reuse_key,
                lang,
                result,
                validator_model,
                ttl=rag.ANSWER_CACHE_TTL,
            )
            if nb_category_keys and cited_ids:
                from siet_platform import library as _lib

                try:
                    nb_map = await _lib.notebooks_of_sources(
                        cited_ids, allowed_notebooks=list(notebook_ids or [])
                    )
                except Exception:
                    nb_map = {}
                cited_nbs = sorted({nb for sid in cited_ids for nb in nb_map.get(sid, [])})
                if len(cited_nbs) == 1:
                    cat_key = dict(nb_category_keys).get(cited_nbs[0])
                    if cat_key:
                        with answer_reuse.cross_user_context(
                            requester_id=owner_id,
                            verify_cross_user=True,
                            category_notebook_id=cited_nbs[0],
                            cited_source_ids=cited_ids,
                        ):
                            await answer_reuse.store(
                                cache_query,
                                cat_key,
                                lang,
                                result,
                                validator_model,
                                ttl=rag.ANSWER_CACHE_TTL,
                            )
        if result.get("web_used") and result.get("web_sources"):
            urls = "\n".join(
                f"- {s.get('title') or s.get('url')}: {s.get('url')}"
                for s in (result.get("web_sources") or [])[:5]
                if isinstance(s, dict) and s.get("url")
            )
            mem_body = f"หัวข้อ: {breadcrumb}\nคำถาม: {clean_q}\n\n{result.get('web_text') or result.get('answer') or ''}" + (
                f"\n\nแหล่งอ้างอิงที่ตรวจสอบแล้ว:\n{urls}" if urls else ""
            )
            await knowledge_memory.remember_knowledge(
                title=f"{node_label}: {clean_q[:80]}",
                content=mem_body,
                notebook_ids=notebook_ids,
                source_ids=source_ids,
                kind="roadmap_ask_memory",
                allow_personal=False,
                personal_notebook_id=personal_notebook_id,
            )

    return {
        **result,
        "cached": False,
        "cache_match": None,
        "node_id": str(target["id"]) if target else None,
        "node_label": node_label,
    }
