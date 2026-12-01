"""Tests for NotebookLM-style deep RAG mode, multi-step synthesis, and persistent knowledge memory."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kmitl_rag import answer_reuse, ask, grounding, web_verify
from kmitl_rag.routers import ask as ask_router
from siet_platform import knowledge_memory


@pytest.mark.asyncio
async def test_deep_retrieve_includes_full_text_and_summaries(monkeypatch):
    async def fake_search(question, notebook_ids, source_ids=None, *, limit=None):
        assert limit == ask.DEEP_MAX_CHUNKS
        # Return a full 14 distinct chunks to prove summaries & full_sections are never starved!
        return [
            {
                "id": "source:curr",
                "title": "หลักสูตร ค.อ.บ.",
                "content": f"บทนำหลักสูตร ย่อหน้าที่ {i} " + ("x" * 60),
                "matches": [f"บทนำหลักสูตร ย่อหน้าที่ {i} " + ("x" * 60)],
                "similarity": 0.9 - i * 0.01,
                "kind": "chunk",
            }
            for i in range(14)
        ]

    async def fake_summaries(source_ids, limit=2):
        return [
            {
                "id": "source_insight:1",
                "title": "Dense Summary · หลักสูตร ค.อ.บ.",
                "content": "สรุปภาพรวมหลักสูตร 4 ปี 137 หน่วยกิต",
                "matches": ["สรุปภาพรวมหลักสูตร 4 ปี 137 หน่วยกิต"],
                "similarity": 0.0,
                "kind": "insight",
            }
        ]

    async def fake_full_texts(source_ids, **kwargs):
        return [
            {
                "id": "source:curr",
                "title": "หลักสูตร ค.อ.บ. (ส่วนที่ 1/2)",
                "content": "แผนการศึกษาปีที่ 1 ภาคการศึกษาที่ 1 พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์ " * 80,
                "matches": ["แผนการศึกษาปีที่ 1 ภาคการศึกษาที่ 1 พื้นฐานการออกแบบและพัฒนาซอฟต์แวร์ " * 80],
                "similarity": None,
                "kind": "full_text",
            }
        ]

    monkeypatch.setattr(ask, "_search_notebooks", fake_search)
    monkeypatch.setattr(ask, "source_summaries", fake_summaries)
    monkeypatch.setattr(ask, "source_full_texts", fake_full_texts)

    cites = await ask.retrieve(
        "แผนการเรียนปี 1-4",
        ["notebook:course"],
        allow_global_fallback=False,
        source_ids=["source:curr"],
        deep=True,
    )
    titles = [c["title"] for c in cites]
    assert any("Dense Summary" in t for t in titles)
    assert any("ส่วนที่ 1/2" in t for t in titles)
    # Full-text chunk keeps far more text than standard MAX_CHUNK_CHARS
    ft = next(c for c in cites if "ส่วนที่ 1/2" in c["title"])
    assert len(ft["snippet"]) > ask.MAX_CHUNK_CHARS


@pytest.mark.asyncio
async def test_deep_quick_ask_runs_synthesis_agent_after_web_step(monkeypatch):
    calls = []

    async def fake_retrieve(*a, **k):
        assert k.get("deep") is True
        return [{"index": 1, "id": "source:1", "title": "หลักสูตร", "snippet": "เรียน 4 ปี 137 หน่วยกิต", "score": 0.9}]

    async def fake_invoke(**kwargs):
        calls.append(kwargs)
        idx = len(calls)
        if idx == 1:
            return {
                "text": "COVERAGE: partial\nMISSING: ค่าธรรมเนียมการศึกษา\n---\nหลักสูตรเรียน 4 ปี 137 หน่วยกิต [1]",
                "metadata": None,
                "search_available": False,
            }
        if idx == 2:
            return {
                "text": "ค่าธรรมเนียมการศึกษา 25,000 บาทต่อภาคเรียน",
                "metadata": {
                    "grounding_chunks": [{"web": {"title": "kmitl.ac.th", "uri": "https://r/1"}}],
                    "grounding_supports": [
                        {"segment": {"text": "ค่าธรรมเนียมการศึกษา 25,000 บาทต่อภาคเรียน"}, "grounding_chunk_indices": [0]}
                    ],
                },
                "search_available": True,
            }
        # Stage 3: Synthesizer combines library + verified web into one cohesive detailed answer
        return {
            "text": "### โครงสร้างหลักสูตรและค่าใช้จ่าย\n- หลักสูตรเรียน 4 ปี 137 หน่วยกิต [1]\n- ค่าธรรมเนียมการศึกษา 25,000 บาทต่อภาคเรียน [W1]",
            "metadata": None,
            "search_available": False,
        }

    async def fake_verify(sources):
        return {1: "https://www.kmitl.ac.th/tuition"}

    async def fake_none(*a, **k):
        return None

    monkeypatch.setattr(ask, "retrieve", fake_retrieve)
    monkeypatch.setattr(grounding, "invoke_chat", fake_invoke)
    monkeypatch.setattr(web_verify, "verify_sources", fake_verify)
    monkeypatch.setattr(answer_reuse, "lookup", fake_none)
    monkeypatch.setattr(answer_reuse, "store", fake_none)
    monkeypatch.setattr(answer_reuse, "default_model_id", lambda: fake_none())

    out = await ask.quick_ask(
        owner_id="1",
        question="สรุปหลักสูตรและค่าเทอม",
        notebook_ids=["notebook:c1"],
        web="always",
        detail="deep",
    )
    assert len(calls) == 3
    assert "150-350 words" not in calls[0]["system"]
    assert calls[2]["system"] == ask.SYNTHESIS_SYSTEM_PROMPT
    assert "### โครงสร้างหลักสูตรและค่าใช้จ่าย" in out["answer"]
    assert out["detail"] == "deep"
    assert out["web_used"] is True


def test_answer_cache_key_separates_deep_and_standard():
    std = ask.answer_cache_key(
        question="สรุปหลักสูตร",
        notebook_ids=["notebook:a"],
        source_ids=None,
        allow_global_fallback=False,
        web="auto",
        language="th",
        model_id=None,
        detail="standard",
    )
    deep = ask.answer_cache_key(
        question="สรุปหลักสูตร",
        notebook_ids=["notebook:a"],
        source_ids=None,
        allow_global_fallback=False,
        web="auto",
        language="th",
        model_id=None,
        detail="deep",
    )
    assert std != deep
    assert ask.ANSWER_CACHE_TTL >= 86400


@pytest.mark.asyncio
async def test_knowledge_memory_filters_personal_notebooks(monkeypatch):
    async def fake_personal_ids(ids):
        return {"notebook:priv"}

    monkeypatch.setattr(knowledge_memory, "_personal_notebook_ids", fake_personal_ids)
    shared = await knowledge_memory.filter_shared_notebooks(["notebook:course1", "notebook:priv", "notebook:staff1"])
    assert shared == ["notebook:course1", "notebook:staff1"]
    assert await knowledge_memory.is_shared_scope(["notebook:course1", "notebook:priv"]) is False
    assert await knowledge_memory.is_shared_scope(["notebook:course1", "notebook:staff1"]) is True


@pytest.mark.asyncio
async def test_ingest_additional_knowledge_structures_and_stores(monkeypatch):
    saved_notes = []
    attached_insights = []

    async def fake_invoke_chat(*, prompt, system, owner_id):
        return "## ข้อมูลอัปเดตหลักสูตร\n- เพิ่มวิชา AI Engineering (3 หน่วยกิต) ในปี 3 เทอม 1"

    async def fake_filter(nb_ids, personal_notebook_id=None):
        return list(nb_ids)

    async def fake_find_existing(nb_id, marker, title):
        return None

    async def fake_embed_inline(note_id, content):
        return True

    async def fake_attach_insight(source_id, insight_type, content):
        attached_insights.append((source_id, insight_type, content))
        return True

    async def fake_note_save(self):
        self.id = f"note:{len(saved_notes) + 1}"
        saved_notes.append(self)
        return "cmd:1"

    async def fake_add_to_nb(self, nb_id):
        self._linked_nb = nb_id

    from siet_platform import ai_helpers

    monkeypatch.setattr(ai_helpers, "_invoke_chat", fake_invoke_chat)
    monkeypatch.setattr(knowledge_memory, "filter_shared_notebooks", fake_filter)
    monkeypatch.setattr(knowledge_memory, "_find_existing_memory_note", fake_find_existing)
    monkeypatch.setattr(knowledge_memory, "_embed_note_inline", fake_embed_inline)
    monkeypatch.setattr(knowledge_memory, "_attach_source_insight", fake_attach_insight)
    monkeypatch.setattr(knowledge_memory.Note, "save", fake_note_save)
    monkeypatch.setattr(knowledge_memory.Note, "add_to_notebook", fake_add_to_nb)

    res = await knowledge_memory.ingest_additional_knowledge(
        content="ข้อมูลเพิ่มเติมจากอาจารย์: ปีหน้าจะเพิ่มวิชา AI Engineering 3 หน่วยกิต ในปี 3 เทอม 1",
        title="อัปเดตวิชาเลือก ค.อ.บ.",
        notebook_ids=["notebook:course1"],
        source_ids=["source:curr1"],
        owner_id="1",
    )
    assert res["stored"] is True
    assert res["note_ids"] == ["note:1"]
    assert res["insight_attached"] is True
    assert "AI Engineering" in res["structured_content"]
    assert saved_notes[0].title.startswith("[AI Memory]")
    assert saved_notes[0]._linked_nb == "notebook:course1"
    assert len(attached_insights) == 1


@pytest.mark.asyncio
async def test_remember_additional_knowledge_endpoint(monkeypatch):
    user = SimpleNamespace(id=1, role="teacher", username="t1", library_notebook_id="notebook:mine")

    async def fake_pick(u, doc_ids, nb_ids, src_ids):
        return ["notebook:course1"], ["source:curr1"], "เอกสารที่เลือก"

    async def fake_ingest(**kwargs):
        return {
            "stored": True,
            "title": kwargs["title"],
            "note_ids": ["note:99"],
            "insight_attached": True,
            "structured_content": "## สรุปข้อมูลเพิ่มเติม",
        }

    monkeypatch.setattr(ask_router, "_resolve_pick", fake_pick)
    monkeypatch.setattr(knowledge_memory, "ingest_additional_knowledge", fake_ingest)

    body = ask_router.RememberKnowledgeBody(
        content="รายละเอียดเพิ่มเติมของรายวิชาฝึกงานอุตสาหกรรม 300 ชั่วโมง สำหรับนักศึกษาปี 2 ภาคฤดูร้อน",
        title="รายละเอียดฝึกงานอุตสาหกรรม",
        scope="document",
        source_ids=["source:curr1"],
    )
    resp = await ask_router.remember_additional_knowledge(body, user=user)
    assert resp["stored"] is True
    assert resp["note_ids"] == ["note:99"]
    assert resp["insight_attached"] is True
    assert resp["scope_label"] == "เอกสารที่เลือก"


@pytest.mark.asyncio
async def test_cross_user_lookup_requires_llm_verification(monkeypatch):
    async def fake_get_cached_answer(question, key, language):
        return (
            "วิชา AI Engineering มี 3 หน่วยกิต",
            None,
            {
                "match_type": "exact",
                "similarity": 1.0,
                "cached_question": "วิชา AI Engineering มีกี่หน่วยกิต",
                "owner_id": "7",
                "payload": {
                    "answer": "วิชา AI Engineering มี 3 หน่วยกิต",
                    "sources": [{"id": "source:curr1"}],
                },
            },
        )

    verify_calls = []

    async def fake_verify_accept(*, new_question, cached_question, cached_answer, model_id=""):
        verify_calls.append((new_question, cached_question, cached_answer, model_id))
        return True

    monkeypatch.setattr(answer_reuse, "get_cached_answer", fake_get_cached_answer)
    monkeypatch.setattr(answer_reuse, "validate_cross_user_reuse", fake_verify_accept)

    # Same user ("7") skips cross-user verification and preserves exact match
    with answer_reuse.cross_user_context(requester_id="7", verify_cross_user=True):
        hit_same = await answer_reuse.lookup("วิชา AI Engineering มีกี่หน่วยกิต", "k1", "th", "gpt-4o")
    assert hit_same is not None
    assert hit_same[1] == "exact"
    assert verify_calls == []

    # Different user ("13") MUST pass LLM verifier and returns "verified"
    with answer_reuse.cross_user_context(requester_id="13", verify_cross_user=True):
        hit_other = await answer_reuse.lookup("AI Engineering กี่หน่วยกิตครับ", "k1", "th", "gpt-4o")
    assert hit_other is not None
    assert hit_other[1] == "verified"
    assert len(verify_calls) == 1
    assert "3 หน่วยกิต" in verify_calls[0][2]

    # When verifier rejects (False) or fails safe (None), lookup refuses reuse
    async def fake_verify_reject(**kwargs):
        return False

    monkeypatch.setattr(answer_reuse, "validate_cross_user_reuse", fake_verify_reject)
    with answer_reuse.cross_user_context(requester_id="13", verify_cross_user=True):
        miss_reject = await answer_reuse.lookup("วิชา Web Dev กี่หน่วยกิต", "k1", "th", "gpt-4o")
    assert miss_reject is None

    async def fake_verify_none(**kwargs):
        return None

    monkeypatch.setattr(answer_reuse, "validate_cross_user_reuse", fake_verify_none)
    with answer_reuse.cross_user_context(requester_id="13", verify_cross_user=True):
        miss_none = await answer_reuse.lookup("วิชา Web Dev กี่หน่วยกิต", "k1", "th", "gpt-4o")
    assert miss_none is None


@pytest.mark.asyncio
async def test_validate_cross_user_reuse_records_tokens(monkeypatch):
    from siet_platform import usage
    from siet_platform.cache import intent_validator

    class FakeResp:
        content = '{"reusable": true, "reason": "same course credit question"}'
        usage_metadata = {"input_tokens": 120, "output_tokens": 18, "total_tokens": 138}

    class FakeModel:
        model_name = "gemini-2.5-flash"
        provider = "google"

        async def ainvoke(self, messages):
            return FakeResp()

    async def fake_get_model(model_id):
        return FakeModel()

    monkeypatch.setattr(intent_validator, "ANSWER_CACHE_INTENT_VALIDATOR_ENABLED", True)
    monkeypatch.setattr(intent_validator.model_manager, "get_model", fake_get_model)

    with usage.track_request() as req_usage:
        ok = await intent_validator.validate_cross_user_reuse(
            new_question="วิชา AI กี่หน่วยกิต",
            cached_question="วิชา AI Engineering มีกี่หน่วยกิต",
            cached_answer="มีทั้งหมด 3 หน่วยกิต",
            model_id="model:adr9a9sz7pk0ke2w490s",
        )
    assert ok is True
    assert req_usage["calls"] == 1
    assert req_usage["input_tokens"] == 120
    assert req_usage["output_tokens"] == 18
    assert req_usage["models"] == ["gemini-2.5-flash"]
    assert req_usage["cost_usd"] > 0


@pytest.mark.asyncio
async def test_ask_auto_scope_shares_only_non_personal_answers(monkeypatch):
    user = SimpleNamespace(
        id=7,
        role="student",
        username="s7",
        library_notebook_id="notebook:lib7",
        is_points_exempt=False,
    )
    stored_calls = []

    async def fake_guard_spam(*args, **kwargs):
        return None

    async def fake_resolve_scope(*args, **kwargs):
        return (["notebook:course1", "notebook:lib7"], "คลังทั้งหมด", True)

    async def fake_scope_key(*, notebook_ids=None, source_ids=None, allow_global_fallback=False, web="auto", language="th", model_id=None, detail="standard"):
        return "nbs=" + ",".join(sorted(notebook_ids or []))

    async def fake_default_model_id():
        return "gemini-2.5-flash"

    async def fake_lookup(q, k, l, m):
        return None

    async def fake_store(q, k, l, payload, m, ttl=None):
        stored_calls.append((k, payload.get("answer")))

    async def fake_charge(*args, **kwargs):
        return SimpleNamespace(amount=0, charged=False)

    async def fake_refund(*args, **kwargs):
        return None

    async def fake_store_exchange(*args, **kwargs):
        return ("conv:1", "msg:1")

    async def fake_record_q_tokens(**kwargs):
        return None

    async def fake_get_balance(uid):
        return 100

    monkeypatch.setattr(ask_router, "_guard_spam", fake_guard_spam)
    monkeypatch.setattr(ask_router, "_resolve_scope", fake_resolve_scope)
    monkeypatch.setattr(ask_router.answer_reuse, "scope_key", fake_scope_key)
    monkeypatch.setattr(ask_router.answer_reuse, "default_model_id", fake_default_model_id)
    monkeypatch.setattr(ask_router.answer_reuse, "lookup", fake_lookup)
    monkeypatch.setattr(ask_router.answer_reuse, "store", fake_store)
    monkeypatch.setattr(ask_router.points, "charge", fake_charge)
    monkeypatch.setattr(ask_router.points, "refund", fake_refund)
    monkeypatch.setattr(ask_router.points, "get_balance", fake_get_balance)
    monkeypatch.setattr(ask_router, "_store_exchange", fake_store_exchange)
    monkeypatch.setattr(ask_router.usage, "record_user_question_tokens", fake_record_q_tokens)

    # Case 1: Only shared source cited -> stores to BOTH user key and shared key
    async def fake_ask_shared(**kwargs):
        return {
            "answer": "คำตอบจากหลักสูตรกลาง",
            "citations": [{"id": "source:curr1", "title": "หลักสูตรกลาง", "cited": True}],
            "used_web": False,
        }

    async def fake_meta_shared(src_ids, user_id=None, library_notebook_id=None):
        return {"source:curr1": {"scope": "shared", "title": "หลักสูตรกลาง"}}

    monkeypatch.setattr(ask_router, "quick_ask", fake_ask_shared)
    monkeypatch.setattr(ask_router.library, "source_metadata", fake_meta_shared)

    resp1 = await ask_router.ask(ask_router.AskBody(question="โครงสร้างหลักสูตรเป็นอย่างไร", scope="auto"), user=user)
    assert resp1["cached"] is False
    assert [k for k, _ in stored_calls] == [
        "nbs=notebook:course1,notebook:lib7",
        "nbs=notebook:course1",
    ]

    # Case 2: Personal source cited -> stores ONLY to user key, NOT shared key
    stored_calls.clear()

    async def fake_ask_personal(**kwargs):
        return {
            "answer": "คำตอบจากไฟล์ส่วนตัวของฉัน",
            "citations": [{"id": "source:priv1", "title": "โน้ตส่วนตัว", "cited": True}],
            "used_web": False,
        }

    async def fake_meta_personal(src_ids, user_id=None, library_notebook_id=None):
        return {"source:priv1": {"scope": "personal", "title": "โน้ตส่วนตัว"}}

    monkeypatch.setattr(ask_router, "quick_ask", fake_ask_personal)
    monkeypatch.setattr(ask_router.library, "source_metadata", fake_meta_personal)

    resp2 = await ask_router.ask(ask_router.AskBody(question="สรุปโน้ตส่วนตัวของฉัน", scope="auto"), user=user)
    assert resp2["cached"] is False
    assert [k for k, _ in stored_calls] == ["nbs=notebook:course1,notebook:lib7"]


@pytest.mark.asyncio
async def test_per_notebook_category_stores_and_isolates_across_scopes(monkeypatch):
    user = SimpleNamespace(
        id=7,
        role="student",
        username="s7",
        library_notebook_id="notebook:lib7",
        is_points_exempt=False,
    )
    stored_calls = []

    async def fake_guard_spam(*args, **kwargs):
        return None

    async def fake_resolve_scope(*args, **kwargs):
        return (["notebook:course1", "notebook:course2", "notebook:lib7"], "คลังทั้งหมด", True)

    async def fake_scope_key(*, notebook_ids=None, source_ids=None, allow_global_fallback=False, web="auto", language="th", model_id=None, detail="standard"):
        srcs = "|src=" + ",".join(sorted(source_ids)) if source_ids is not None else ""
        return "nbs=" + ",".join(sorted(notebook_ids or [])) + srcs

    async def fake_default_model_id():
        return "gemini-2.5-flash"

    async def fake_lookup(q, k, l, m):
        return None

    async def fake_store(q, k, l, payload, m, ttl=None):
        stored_calls.append(k)

    async def fake_charge(*args, **kwargs):
        return SimpleNamespace(amount=0, charged=False)

    async def fake_refund(*args, **kwargs):
        return None

    async def fake_store_exchange(*args, **kwargs):
        return ("conv:1", "msg:1")

    async def fake_record_q_tokens(**kwargs):
        return None

    async def fake_get_balance(uid):
        return 100

    monkeypatch.setattr(ask_router, "_guard_spam", fake_guard_spam)
    monkeypatch.setattr(ask_router, "_resolve_scope", fake_resolve_scope)
    monkeypatch.setattr(ask_router.answer_reuse, "scope_key", fake_scope_key)
    monkeypatch.setattr(ask_router.answer_reuse, "default_model_id", fake_default_model_id)
    monkeypatch.setattr(ask_router.answer_reuse, "lookup", fake_lookup)
    monkeypatch.setattr(ask_router.answer_reuse, "store", fake_store)
    monkeypatch.setattr(ask_router.points, "charge", fake_charge)
    monkeypatch.setattr(ask_router.points, "refund", fake_refund)
    monkeypatch.setattr(ask_router.points, "get_balance", fake_get_balance)
    monkeypatch.setattr(ask_router, "_store_exchange", fake_store_exchange)
    monkeypatch.setattr(ask_router.usage, "record_user_question_tokens", fake_record_q_tokens)

    # Single-notebook citation inside multi-notebook scope -> stores in exact + shared_all + notebook:course1 category
    async def fake_ask_one_nb(**kwargs):
        return {
            "answer": "คำตอบจากวิชา course1",
            "citations": [{"id": "source:curr1", "title": "หลักสูตร", "cited": True}],
            "used_web": False,
        }

    async def fake_meta_ok(src_ids):
        return {sid: {"scope": "shared", "title": sid} for sid in src_ids}

    async def fake_nb_map_single(src_ids, *, allowed_notebooks=None):
        return {"source:curr1": ["notebook:course1"]}

    monkeypatch.setattr(ask_router, "quick_ask", fake_ask_one_nb)
    monkeypatch.setattr(ask_router.library, "source_metadata", fake_meta_ok)
    monkeypatch.setattr(ask_router.library, "notebooks_of_sources", fake_nb_map_single)

    await ask_router.ask(ask_router.AskBody(question="รหัสวิชา 03376145 คืออะไร", scope="auto"), user=user)
    assert stored_calls == [
        "nbs=notebook:course1,notebook:course2,notebook:lib7",
        "nbs=notebook:course1,notebook:course2",
        "nbs=notebook:course1",
    ]

    # Cross-notebook citation -> stays in shared_all only (not mirrored to course1 or course2 category)
    stored_calls.clear()

    async def fake_ask_two_nbs(**kwargs):
        return {
            "answer": "เปรียบเทียบ 2 วิชา",
            "citations": [
                {"id": "source:curr1", "title": "c1", "cited": True},
                {"id": "source:phys1", "title": "c2", "cited": True},
            ],
            "used_web": False,
        }

    async def fake_nb_map_multi(src_ids, *, allowed_notebooks=None):
        return {"source:curr1": ["notebook:course1"], "source:phys1": ["notebook:course2"]}

    monkeypatch.setattr(ask_router, "quick_ask", fake_ask_two_nbs)
    monkeypatch.setattr(ask_router.library, "notebooks_of_sources", fake_nb_map_multi)

    await ask_router.ask(ask_router.AskBody(question="เปรียบเทียบวิชาสองเล่ม", scope="auto"), user=user)
    assert stored_calls == [
        "nbs=notebook:course1,notebook:course2,notebook:lib7",
        "nbs=notebook:course1,notebook:course2",
    ]


@pytest.mark.asyncio
async def test_category_lookup_respects_allowed_source_ids_and_force_verify(monkeypatch):
    async def fake_get_cached_answer(question, key, language):
        return (
            "คำตอบจากเอกสาร curr1",
            None,
            {
                "match_type": "exact",
                "similarity": 1.0,
                "cached_question": "หลักสูตร 2567 มีกี่หน่วยกิต",
                "owner_id": "7",
                "cited_source_ids": ["source:curr1"],
                "payload": {
                    "answer": "คำตอบจากเอกสาร curr1",
                    "citations": [{"id": "source:curr1", "cited": True}],
                },
            },
        )

    verify_calls = []

    async def fake_verify(**kwargs):
        verify_calls.append(kwargs)
        return True

    monkeypatch.setattr(answer_reuse, "get_cached_answer", fake_get_cached_answer)
    monkeypatch.setattr(answer_reuse, "validate_cross_user_reuse", fake_verify)

    # User picks a DIFFERENT file ("source:other") -> rejected BEFORE calling LLM verifier
    with answer_reuse.cross_user_context(
        requester_id="13",
        verify_cross_user=True,
        allowed_source_ids=["source:other"],
        force_verify=True,
    ):
        miss = await answer_reuse.lookup("หลักสูตร 2567 มีกี่หน่วยกิต", "cat_key", "th", "gpt-4o")
    assert miss is None
    assert verify_calls == []

    # Same user ("7") hitting category bucket with force_verify=True and matching file -> LLM verifies
    with answer_reuse.cross_user_context(
        requester_id="7",
        verify_cross_user=True,
        allowed_source_ids=["source:curr1"],
        force_verify=True,
    ):
        hit = await answer_reuse.lookup("หลักสูตร 2567 มีกี่หน่วยกิต", "cat_key", "th", "gpt-4o")
    assert hit is not None
    assert hit[1] == "verified"
    assert len(verify_calls) == 1



