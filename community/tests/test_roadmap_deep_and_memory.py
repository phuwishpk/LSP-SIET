"""Tests for NotebookLM-style deep roadmap reading, 3-level trees, cross-user semantic reuse, and knowledge memory."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from siet_community import roadmap_plan
from siet_platform import knowledge_memory, retrieval


def _node(node_id, label, category=None, parent=None, **extra):
    return {"id": node_id, "label": label, "category": category, "parent": parent, **extra}


def test_normalize_plan_builds_three_level_curriculum_tree_with_document_categories():
    """Level 0 (year/overview) -> Level 1 (semester) -> Level 2 (individual courses) on initial generation."""
    plan = roadmap_plan.normalize_plan(
        {
            "title": "แผนการเรียนหลักสูตร ค.อ.บ. คอมพิวเตอร์ศึกษา",
            "nodes": [
                _node("ov", "ข้อมูลทั่วไปและโครงสร้างหลักสูตร", "ข้อมูลทั่วไปและโครงสร้างหลักสูตร"),
                _node("ov1", "ชื่อปริญญาและหน่วยกิต", parent="ov"),
                _node("ov1a", "จำนวนหน่วยกิตรวม 137 หน่วยกิต", parent="ov1"),
                _node("y1", "แผนการศึกษาปีที่ 1", "แผนการศึกษาปีที่ 1"),
                _node("y1s1", "ภาคการศึกษาที่ 1", parent="y1"),
                _node("c1", "พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์", parent="y1s1", refs=[1], from_library=True),
                _node("c2", "ระบบคอมพิวเตอร์", parent="y1s1", refs=[1], from_library=True),
                _node("y1s2", "ภาคการศึกษาที่ 2", parent="y1"),
                _node("c3", "เครือข่ายคอมพิวเตอร์", parent="y1s2", refs=[2], from_library=True),
                _node("y2", "แผนการศึกษาปีที่ 2", "แผนการศึกษาปีที่ 2"),
                _node("y2s1", "ภาคการศึกษาที่ 1", parent="y2"),
                _node("c4", "การออกแบบและพัฒนาซอฟต์แวร์ 2", parent="y2s1"),
                # Level 3 node must roll up safely onto its level-1 ancestor (max_depth=2)
                _node("c4_deep", "รายละเอียดบทที่ 1", parent="c4"),
            ],
        },
        passages=2,
        max_depth=2,
        preserve_categories=True,
    )

    by_label = {n["label"]: n for n in plan["nodes"]}
    by_cat_label = {(n["category"], n["label"]): n for n in plan["nodes"]}
    mains = [n for n in plan["nodes"] if n["parent"] is None]
    assert [n["category"] for n in mains] == [
        "ข้อมูลทั่วไปและโครงสร้างหลักสูตร",
        "แผนการศึกษาปีที่ 1",
        "แผนการศึกษาปีที่ 2",
    ]
    y1s1 = by_cat_label[("แผนการศึกษาปีที่ 1", "ภาคการศึกษาที่ 1")]
    y1s2 = by_cat_label[("แผนการศึกษาปีที่ 1", "ภาคการศึกษาที่ 2")]
    y2s1 = by_cat_label[("แผนการศึกษาปีที่ 2", "ภาคการศึกษาที่ 1")]
    assert y1s1["parent"] == by_label["แผนการศึกษาปีที่ 1"]["id"]
    assert y1s1["level"] == 1
    assert y2s1["parent"] == by_label["แผนการศึกษาปีที่ 2"]["id"]
    assert y2s1["level"] == 1
    assert by_label["พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์"]["parent"] == y1s1["id"]
    assert by_label["พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์"]["level"] == 2
    assert by_label["พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์"]["category"] == "แผนการศึกษาปีที่ 1"
    assert by_label["เครือข่ายคอมพิวเตอร์"]["parent"] == y1s2["id"]
    assert by_label["เครือข่ายคอมพิวเตอร์"]["level"] == 2
    # Level-3 node rolled up onto level-1 parent (y2s1) so depth stays <= 2
    assert by_label["รายละเอียดบทที่ 1"]["level"] == 2
    assert by_label["รายละเอียดบทที่ 1"]["parent"] == y2s1["id"]


def test_chunk_full_text_prioritizes_curriculum_study_plan_sections_in_huge_pdf():
    # Simulate a 260-page PDF (25 buckets): boilerplate everywhere EXCEPT buckets 2, 3, 4
    # which contain the actual Year 1-4 Study Plan (แผนการศึกษา + ภาคการศึกษา)
    buckets = []
    for i in range(25):
        if i == 0:
            buckets.append("ข้อมูลทั่วไปและโครงสร้างหลักสูตร ชื่อปริญญา ค.อ.บ. จำนวนหน่วยกิตรวม 137 หน่วยกิต " + ("ก" * 1800))
        elif i == 2:
            buckets.append("แผนการศึกษาปีที่ 1 ภาคการศึกษาที่ 1 พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์ ภาคการศึกษาที่ 2 " + ("ข" * 1800))
        elif i == 3:
            buckets.append("แผนการศึกษาปีที่ 2 ภาคการศึกษาที่ 1 ภาคการศึกษาที่ 2 ภาคฤดูร้อน ฝึกงานอุตสาหกรรม " + ("ค" * 1800))
        elif i == 4:
            buckets.append("แผนการศึกษาปีที่ 3 ภาคการศึกษาที่ 1 แผนการศึกษาปีที่ 4 ปฏิบัติการสอนในสถานศึกษา " + ("ง" * 1800))
        else:
            buckets.append(f"ภาคผนวกหน้า {i} " + ("จ" * 1800))

    full_text = "\n\n".join(buckets)
    chunks = retrieval.chunk_full_text(
        "source:curr",
        "หลักสูตร ค.อ.บ.",
        full_text,
        chunk_chars=2200,
        max_chunks=6,
        query="แผนการศึกษา ปีที่ 1 ถึง 4 หลักสูตร ค.อ.บ.",
    )
    assert len(chunks) == 6
    joined = "\n".join(c["content"] for c in chunks)
    assert "ข้อมูลทั่วไปและโครงสร้างหลักสูตร" in joined
    assert "แผนการศึกษาปีที่ 1" in joined
    assert "แผนการศึกษาปีที่ 2" in joined
    assert "แผนการศึกษาปีที่ 3" in joined
    assert "แผนการศึกษาปีที่ 4" in joined
    assert all(c["id"] == "source:curr" and c["kind"] == "full_text" for c in chunks)


def test_generate_plan_runs_blueprint_reuses_across_users_and_saves_memory(monkeypatch):
    """
    End-to-end test:
    1. User 1 generates a roadmap on a shared course curriculum -> Stage-1 reader
       extracts blueprint -> Stage-2 synthesizes 3-level tree -> saved to shared
       semantic cache AND persisted to knowledge_memory.
    2. User 2 asks in similar wording on the same shared scope -> served from
       shared semantic cache with ZERO new LLM calls!
    """
    state = {
        "llm_calls": [],
        "shared_cache": {},
        "memories": [],
        "saved_sessions": [],
    }

    long_doc_text = "แผนการศึกษาปีที่ 1 ภาคการศึกษาที่ 1 พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์ " * 200

    async def fake_retrieve(query, nb_ids, **kwargs):
        return [
            {"index": 1, "id": "source:curr1", "title": "หลักสูตร ค.อ.บ.", "snippet": "ข้อมูลหลักสูตร", "score": 0.9}
        ]

    async def fake_full_texts(source_ids, **kwargs):
        return [
            {
                "id": "source:curr1",
                "title": "หลักสูตร ค.อ.บ. (ส่วนที่ 1/1)",
                "content": long_doc_text,
                "matches": [long_doc_text],
                "similarity": None,
                "kind": "full_text",
            }
        ]

    async def fake_summaries(source_ids, limit=3):
        return []

    async def fake_chat(*, prompt, system, owner_id, max_tokens=None):
        state["llm_calls"].append({"system": system, "owner_id": owner_id, "prompt": prompt})
        if system == roadmap_plan.BLUEPRINT_SYSTEM_PROMPT:
            return "## ปีที่ 1\n- ภาคการศึกษาที่ 1: พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์\n## ปีที่ 2\n- ภาคการศึกษาที่ 1: ระบบฐานข้อมูล"
        return '{"title": "แผนการเรียน ค.อ.บ."}'

    async def fake_extract_json(raw):
        return {
            "title": "แผนการเรียน ค.อ.บ.",
            "description": "แผน 4 ปี",
            "nodes": [
                _node("ov", "ข้อมูลทั่วไป", "ข้อมูลทั่วไป", refs=[1], from_library=True),
                _node("y1", "แผนการศึกษาปีที่ 1", "แผนการศึกษาปีที่ 1", refs=[1], from_library=True),
                _node("y1s1", "ภาคการศึกษาที่ 1", parent="y1", refs=[1], from_library=True),
                _node("c1", "พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์", parent="y1s1", refs=[1], from_library=True),
                _node("y2", "แผนการศึกษาปีที่ 2", "แผนการศึกษาปีที่ 2", refs=[1], from_library=True),
            ],
        }

    async def fake_is_shared(nb_ids, **kwargs):
        return not kwargs.get("include_personal", False)

    async def fake_fingerprints(nb_ids):
        return {nb: "1:1:2026-12-01" for nb in nb_ids}

    async def fake_lookup(question, key, language, model_id):
        entry = state["shared_cache"].get(key)
        return (entry, "similar") if entry else None

    async def fake_store(question, key, language, payload, model_id, ttl=None):
        state["shared_cache"][key] = payload

    async def fake_remember(**kwargs):
        state["memories"].append(kwargs)
        return {"stored": True, "note_ids": ["note:mem1"], "insight_attached": True}

    async def fake_source_meta(ids):
        return {"source:curr1": {"title": "หลักสูตร ค.อ.บ.", "scope": "course", "room_code": "CED101"}}

    async def fake_cache_get(key):
        return None

    async def fake_cache_set(key, val, ttl=None):
        return None

    async def fake_save(self):
        self.id = f"roadmap_session:{len(state['saved_sessions']) + 1}"
        state["saved_sessions"].append(self)

    monkeypatch.setattr(roadmap_plan.rag, "retrieve", fake_retrieve)
    monkeypatch.setattr(roadmap_plan, "source_full_texts", fake_full_texts)
    monkeypatch.setattr(roadmap_plan, "source_summaries", fake_summaries)
    monkeypatch.setattr(roadmap_plan, "_invoke_chat", fake_chat)
    monkeypatch.setattr(roadmap_plan, "_extract_json", fake_extract_json)
    monkeypatch.setattr(knowledge_memory, "is_shared_scope", fake_is_shared)
    monkeypatch.setattr(knowledge_memory, "remember_knowledge", fake_remember)
    monkeypatch.setattr(roadmap_plan.answer_reuse, "notebook_fingerprints", fake_fingerprints)
    monkeypatch.setattr(roadmap_plan.answer_reuse, "default_model_id", lambda: asyncio.sleep(0, result="m1"))
    monkeypatch.setattr(roadmap_plan.answer_reuse, "lookup", fake_lookup)
    monkeypatch.setattr(roadmap_plan.answer_reuse, "store", fake_store)
    monkeypatch.setattr(roadmap_plan.cache_service, "get_json", fake_cache_get)
    monkeypatch.setattr(roadmap_plan.cache_service, "set_json", fake_cache_set)
    monkeypatch.setattr(roadmap_plan.RoadmapSession, "save", fake_save)

    from siet_platform import library

    monkeypatch.setattr(library, "source_metadata", fake_source_meta)

    # User 1 generates roadmap
    report1 = {}
    s1 = asyncio.run(
        roadmap_plan.generate_plan(
            owner_id="user_1",
            description="วางแผนการเรียนหลักสูตร ค.อ.บ. คอมพิวเตอร์ศึกษา",
            notebook_ids=["notebook:course1"],
            source_ids=["source:curr1"],
            web_mode="off",
            report=report1,
        )
    )
    assert report1["cached"] is False
    # Both Stage-1 Reader (blueprint) AND Stage-2 Synthesizer ran
    assert len(state["llm_calls"]) == 2
    assert state["llm_calls"][0]["system"] == roadmap_plan.BLUEPRINT_SYSTEM_PROMPT
    assert state["llm_calls"][1]["system"] == roadmap_plan.SYSTEM_PROMPT
    assert "Pre-extracted complete document blueprint" in state["llm_calls"][1]["prompt"]
    # 3-level tree preserved right away
    levels = {n["label"]: n["level"] for n in s1.nodes}
    assert levels["แผนการศึกษาปีที่ 1"] == 0
    assert levels["ภาคการศึกษาที่ 1"] == 1
    assert levels["พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์"] == 2
    # Persisted into shared knowledge memory (with insight attached for the single source)
    assert len(state["memories"]) == 1
    assert state["memories"][0]["allow_personal"] is False
    assert state["memories"][0]["attach_insight"] is True

    # User 2 asks with different wording on the same shared curriculum -> semantic reuse HIT!
    report2 = {}
    s2 = asyncio.run(
        roadmap_plan.generate_plan(
            owner_id="user_2",
            description="ขอ roadmap หลักสูตร ค.อ.บ. คอม",
            notebook_ids=["notebook:course1"],
            source_ids=["source:curr1"],
            web_mode="off",
            report=report2,
        )
    )
    assert report2["cached"] is True
    assert report2["cache_match"] == "similar"
    assert len(state["llm_calls"]) == 2  # NO new LLM calls!
    assert len(s2.nodes) == len(s1.nodes)


def test_personal_scope_never_shares_cache_or_writes_shared_memory(monkeypatch):
    state = {"shared_stores": 0, "memories": 0}

    async def fake_retrieve(query, nb_ids, **kwargs):
        return [{"index": 1, "id": "source:priv", "title": "โน้ตส่วนตัว", "snippet": "ความลับ", "score": 0.9}]

    async def fake_full_texts(source_ids, **kwargs):
        return []

    async def fake_summaries(source_ids, limit=3):
        return []

    async def fake_chat(*, prompt, system, owner_id, max_tokens=None):
        return "{}"

    async def fake_extract_json(raw):
        return {
            "title": "แผนส่วนตัว",
            "nodes": [
                _node("m1", "ขั้น 1", "พื้นฐาน", refs=[1], from_library=True),
                _node("m2", "ขั้น 2", "แนวคิดหลัก"),
                _node("m3", "ขั้น 3", "ฝึกปฏิบัติ"),
            ],
        }

    async def fake_store(*a, **k):
        state["shared_stores"] += 1

    async def fake_remember(**k):
        state["memories"] += 1
        return {"stored": False}

    async def fake_source_meta(ids):
        return {"source:priv": {"title": "โน้ตส่วนตัว", "scope": "personal", "room_code": None}}

    async def fake_none(*a, **k):
        return None

    async def fake_save(self):
        self.id = "roadmap_session:priv1"

    monkeypatch.setattr(roadmap_plan.rag, "retrieve", fake_retrieve)
    monkeypatch.setattr(roadmap_plan, "source_full_texts", fake_full_texts)
    monkeypatch.setattr(roadmap_plan, "source_summaries", fake_summaries)
    monkeypatch.setattr(roadmap_plan, "_invoke_chat", fake_chat)
    monkeypatch.setattr(roadmap_plan, "_extract_json", fake_extract_json)
    monkeypatch.setattr(roadmap_plan.answer_reuse, "store", fake_store)
    monkeypatch.setattr(knowledge_memory, "remember_knowledge", fake_remember)
    monkeypatch.setattr(roadmap_plan.cache_service, "get_json", fake_none)
    monkeypatch.setattr(roadmap_plan.cache_service, "set_json", fake_none)
    monkeypatch.setattr(roadmap_plan.RoadmapSession, "save", fake_save)

    from siet_platform import library

    monkeypatch.setattr(library, "source_metadata", fake_source_meta)

    asyncio.run(
        roadmap_plan.generate_plan(
            owner_id="user_1",
            description="แผนจากโน้ตส่วนตัว",
            notebook_ids=["notebook:personal1"],
            source_ids=["source:priv"],
            settings={"include_personal": True},
            web_mode="off",
        )
    )
    assert state["shared_stores"] == 0
    assert state["memories"] == 0


def test_enrich_node_references_attaches_library_and_web_and_remembers(monkeypatch):
    state = {"saved_graph": 0, "memories": []}
    page = {"kind": "web", "title": "FreeRTOS Docs", "url": "https://www.freertos.org/rtos"}

    async def fake_retrieve(query, nb_ids, **kwargs):
        return [{"index": 1, "id": "source:curr", "title": "หลักสูตร", "snippet": "RTOS scheduling", "score": 0.85}]

    async def fake_source_meta(ids):
        return {"source:curr": {"title": "หลักสูตร ค.อ.บ.", "scope": "course", "room_code": "CED101"}}

    async def fake_research(*, title, language, topics, owner_id):
        assert "ระบบปฏิบัติการเรียลไทม์" in topics[0]["label"]
        return {
            "available": True,
            "notes": {"n3": ("RTOS จัดการ task แบบ deterministic", [page])},
            "sources": [page],
        }

    async def fake_is_shared(nb_ids, **kwargs):
        return True

    async def fake_remember(**kwargs):
        state["memories"].append(kwargs)
        return {"stored": True, "note_ids": ["note:ref1"], "insight_attached": False}

    class FakeSession:
        id = "roadmap_session:ref1"
        owner_id = "1"
        title = "แผนการเรียน ค.อ.บ."
        language = "th"
        settings = {"web": "off"}
        grounding = {"library": True, "web": False, "web_sources": []}
        nodes = [
            {"id": "n1", "label": "รายวิชาเลือก", "parent": None, "sources": []},
            {"id": "n2", "label": "03376146 อุปกรณ์และระบบฝังตัวแบบเรียลไทม์", "parent": "n1", "sources": []},
            {"id": "n3", "label": "ระบบปฏิบัติการเรียลไทม์", "description": "พื้นฐาน RTOS", "parent": "n2", "sources": []},
        ]

        async def save_graph(self):
            state["saved_graph"] += 1

    from siet_platform import library

    monkeypatch.setattr(roadmap_plan.rag, "retrieve", fake_retrieve)
    monkeypatch.setattr(library, "source_metadata", fake_source_meta)
    monkeypatch.setattr(roadmap_plan, "research_on_web", fake_research)
    monkeypatch.setattr(knowledge_memory, "is_shared_scope", fake_is_shared)
    monkeypatch.setattr(knowledge_memory, "remember_knowledge", fake_remember)

    session = FakeSession()
    result = asyncio.run(
        roadmap_plan.enrich_node_references(
            session=session,
            node_id="n3",
            notebook_ids=["notebook:course1"],
            include_web=True,
            enrich_description=True,
        )
    )
    assert state["saved_graph"] == 1
    assert result["web_used"] is True
    assert len(result["added_sources"]) == 2  # 1 library + 1 web
    assert any(s.get("url") == page["url"] for s in result["node"]["sources"])
    assert "RTOS จัดการ task แบบ deterministic" in result["node"]["description"]
    assert session.grounding["web"] is True
    assert len(state["memories"]) == 1


def test_ask_node_scopes_question_to_breadcrumb_and_reuses_cache(monkeypatch):
    state = {"rag_calls": [], "cache": {}}

    async def fake_quick_ask(**kwargs):
        state["rag_calls"].append(kwargs)
        return {
            "answer": "RTOS คือระบบปฏิบัติการที่รับประกันเวลาตอบสนอง [1]",
            "citations": [{"index": 1, "cited": True}],
            "web_sources": [],
            "web_used": False,
            "web_searched": False,
            "coverage": "full",
            "fell_back": False,
        }

    async def fake_is_shared(nb_ids, **kwargs):
        return True

    async def fake_scope_key(**kwargs):
        return "node-ask-scope-1"

    async def fake_lookup(query, key, lang, model_id):
        hit = state["cache"].get((key, query))
        return (hit, "exact") if hit else None

    async def fake_store(query, key, lang, payload, model_id, ttl=None):
        state["cache"][(key, query)] = payload

    monkeypatch.setattr(roadmap_plan.rag, "quick_ask", fake_quick_ask)
    monkeypatch.setattr(knowledge_memory, "is_shared_scope", fake_is_shared)
    monkeypatch.setattr(roadmap_plan.answer_reuse, "scope_key", fake_scope_key)
    monkeypatch.setattr(roadmap_plan.answer_reuse, "default_model_id", lambda: asyncio.sleep(0, result="m1"))
    monkeypatch.setattr(roadmap_plan.answer_reuse, "lookup", fake_lookup)
    monkeypatch.setattr(roadmap_plan.answer_reuse, "store", fake_store)

    session = SimpleNamespace(
        id="roadmap_session:ask1",
        title="แผนการเรียน ค.อ.บ.",
        description="แผน 4 ปี",
        language="th",
        settings={"web": "auto"},
        nodes=[
            {"id": "n1", "label": "รายวิชาเลือก", "parent": None, "description": ""},
            {"id": "n2", "label": "03376146 ระบบฝังตัวแบบเรียลไทม์", "parent": "n1", "description": ""},
            {"id": "n3", "label": "ระบบปฏิบัติการเรียลไทม์", "parent": "n2", "description": "RTOS พื้นฐาน"},
        ],
    )

    # User 1 asks about node n3 -> deep RAG with full breadcrumb context
    r1 = asyncio.run(
        roadmap_plan.ask_node(
            session=session,
            owner_id="1",
            question="อธิบายหัวข้อนี้แบบละเอียด",
            node_id="n3",
            notebook_ids=["notebook:c1"],
        )
    )
    assert r1["cached"] is False
    assert r1["node_label"] == "ระบบปฏิบัติการเรียลไทม์"
    assert len(state["rag_calls"]) == 1
    assert state["rag_calls"][0]["detail"] == "deep"
    assert "รายวิชาเลือก > 03376146 ระบบฝังตัวแบบเรียลไทม์ > ระบบปฏิบัติการเรียลไทม์" in state["rag_calls"][0]["question"]

    # User 2 asks same question on node n3 -> served from shared cache!
    r2 = asyncio.run(
        roadmap_plan.ask_node(
            session=session,
            owner_id="2",
            question="อธิบายหัวข้อนี้แบบละเอียด",
            node_id="n3",
            notebook_ids=["notebook:c1"],
        )
    )
    assert r2["cached"] is True
    assert len(state["rag_calls"]) == 1


def test_usage_track_request_accumulates_tokens_and_thb_cost():
    from siet_platform import pricing, usage

    async def run():
        with usage.track_request() as bucket:
            await usage.record(
                kind=usage.KIND_CHAT,
                model="gemini-2.5-flash",
                input_tokens=10000,
                output_tokens=1000,
            )
            await usage.record(
                kind=usage.KIND_EMBEDDING,
                model="gemini-embedding-001",
                input_tokens=500,
            )
            return bucket

    bucket = asyncio.run(run())
    assert bucket["calls"] == 2
    assert bucket["input_tokens"] == 10500
    assert bucket["output_tokens"] == 1000
    assert bucket["total_tokens"] == 11500
    assert bucket["cost_usd"] >= 0.0
    assert bucket["cost_thb"] == round(bucket["cost_usd"] * pricing.USD_THB_RATE, 4)


def test_schema_defines_per_user_token_ledger_and_node_chats():
    from siet_platform import schema

    joined = "\n".join(schema.STATEMENTS)
    assert "CREATE TABLE IF NOT EXISTS user_question_tokens" in joined
    assert "CREATE TABLE IF NOT EXISTS roadmap_node_messages" in joined


def test_remember_roadmap_answer_saves_to_personal_notebook_with_isolation(monkeypatch):
    from siet_community.routers import community as community_router

    captured = []

    async def fake_roadmap_or_404(sid, user):
        return SimpleNamespace(
            id=sid,
            title="แผนการเรียน ค.อ.บ.",
            nodes=[{"id": "n60", "label": "03376132 ปัญญาประดิษฐ์เพื่องานด้านการศึกษา"}],
            settings={},
        )

    async def fake_ensure_personal(user):
        return "notebook:personal_u7"

    async def fake_remember(**kwargs):
        captured.append(kwargs)
        return {"stored": True, "note_ids": ["note:personal_1"]}

    monkeypatch.setattr(community_router, "_my_roadmap_or_404", fake_roadmap_or_404)
    monkeypatch.setattr(community_router.library, "ensure_personal_notebook", fake_ensure_personal)
    monkeypatch.setattr(knowledge_memory, "remember_knowledge", fake_remember)

    user = SimpleNamespace(id=7, role="student", username="67030002", library_notebook_id="notebook:personal_u7")
    body = community_router.RoadmapAskRememberBody(
        node_id="n60",
        question="สรุปหัวข้อโปรเจกต์วิชานี้",
        answer="วิชานี้เน้นสร้างนวัตกรรม AI ทางการศึกษา เช่น Chatbot ช่วยสอนและระบบแนะนำการเรียน",
        target="personal",
    )
    res = asyncio.run(community_router.remember_roadmap_answer("roadmap_session:x", body, user=user))
    assert res["stored"] is True
    assert res["target"] == "personal"
    assert captured[0]["allow_personal"] is True
    assert captured[0]["notebook_ids"] == ["notebook:personal_u7"]




