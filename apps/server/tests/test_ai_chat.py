"""Phase 2：RAG tool + /ai/chat（无外网大模型时走降级路径）。"""
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from qdrant_client.http.exceptions import ResponseHandlingException
from sqlalchemy import select

from fastapi.testclient import TestClient

from app.ai.models import RagDocument
from app.ai.qdrant_store import ensure_collection
from app.ai.seed import seed_knowledge
from app.ai.tools import BabyScope
from app.main import app
from app.record.database import SessionLocal


def _create_baby(client: TestClient, headers: dict) -> str:
    response = client.post("/api/v1/babies", headers=headers, json={"nickname": "小米粥", "birth_date": "2024-01-15", "gender": "unknown"})
    assert response.status_code in (200, 201), response.text
    return response.json()["id"]


def test_ensure_seeded_skips_missing_seed_file(monkeypatch, tmp_path):
    from app.ai import seed

    monkeypatch.setattr(seed, "SEED_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(seed, "ensure_collection", lambda: None)
    db = Mock()
    db.scalar.return_value = None

    seed.ensure_seeded(db)


def test_rag_search_hits_seed_for_feeding_query(auth):
    ensure_collection()
    with SessionLocal() as db:
        written = seed_knowledge(db, force=True)
        assert written > 0
        # 需要一个 baby scope 才能调 tool（检索本身不依赖宝宝，但封装在 BabyScope）
        headers = auth()
        client = TestClient(app)
        baby_id = _create_baby(client, headers)
        from uuid import UUID
        from app.auth.models import User
        from sqlalchemy import select

        user = db.scalar(select(User).limit(1))
        scope = BabyScope(db, user.family_id, UUID(baby_id))
        hits = scope.search_parenting_knowledge("婴儿几个月开始添加辅食", top_k=5)
        assert hits, "辅食相关问题应命中 seed"
        assert any("辅食" in h["content"] or "6" in h["content"] for h in hits)
        assert scope._last_sources
        assert all(s.title for s in scope._last_sources)


def test_chat_without_model_returns_structured_answer(auth):
    headers = auth()
    client = TestClient(app)
    baby_id = _create_baby(client, headers)
    response = client.post(
        "/api/v1/ai/chat",
        headers=headers,
        json={"baby_id": baby_id, "message": "辅食应该什么时候开始添加？"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["conversation_id"]
    assert body["answer"]["summary"]
    assert "sources" in body["answer"]
    # 降级路径仍应尽量带上来自知识库的出处
    assert isinstance(body["answer"]["sources"], list)


def test_chat_cross_family_baby_404(auth):
    client = TestClient(app)
    headers_a = auth("openid-a")
    baby_a = _create_baby(client, headers_a)
    headers_b = auth("openid-b")
    response = client.post(
        "/api/v1/ai/chat",
        headers=headers_b,
        json={"baby_id": baby_a, "message": "今天怎么样"},
    )
    assert response.status_code == 404


def test_chat_unknown_baby_404(auth):
    headers = auth()
    client = TestClient(app)
    response = client.post(
        "/api/v1/ai/chat",
        headers=headers,
        json={"baby_id": str(uuid4()), "message": "你好"},
    )
    assert response.status_code == 404


def test_active_conversation_and_clear(auth):
    headers = auth()
    client = TestClient(app)
    baby_id = _create_baby(client, headers)
    first = client.post("/api/v1/ai/chat", headers=headers, json={"baby_id": baby_id, "message": "安全睡眠要注意什么"})
    assert first.status_code == 200
    conv_id = first.json()["conversation_id"]
    active = client.get(f"/api/v1/ai/conversations/active?baby_id={baby_id}", headers=headers)
    assert active.status_code == 200
    assert active.json()["conversation_id"] == conv_id
    assert len(active.json()["messages"]) >= 2
    cleared = client.post(f"/api/v1/ai/conversations/new?baby_id={baby_id}", headers=headers)
    assert cleared.status_code == 200
    assert cleared.json()["conversation_id"] != conv_id


def test_record_trace_appends_without_calling_chat(auth):
    headers = auth()
    client = TestClient(app)
    baby_id = _create_baby(client, headers)
    traced = client.post(
        "/api/v1/ai/record-trace",
        headers=headers,
        json={"baby_id": baby_id, "summary": "喂奶 · 180 ml", "record_id": str(uuid4())},
    )
    assert traced.status_code == 200, traced.text
    body = traced.json()
    assert body["user_content"] == "【日常记录】喂奶 · 180 ml"
    assert body["answer"]["summary"] == "已记下：喂奶 · 180 ml"
    assert body["answer"]["related_record_ids"]
    active = client.get(f"/api/v1/ai/conversations/active?baby_id={baby_id}", headers=headers)
    assert active.status_code == 200
    messages = active.json()["messages"]
    assert len(messages) == 2
    assert messages[0]["role"] == "user"
    assert messages[0]["content"].startswith("【日常记录】")
    assert messages[1]["role"] == "assistant"
    assert messages[1]["content"].startswith("已记下：")


def test_sleep_and_growth_tools_only_return_matching_types(auth):
    from datetime import datetime, timedelta, timezone
    from uuid import UUID

    from sqlalchemy import select

    from app.auth.models import User
    from app.record.database import SessionLocal

    headers = auth()
    client = TestClient(app)
    baby_id = _create_baby(client, headers)
    now = datetime.now(timezone.utc)
    sleep = client.post(
        f"/api/v1/babies/{baby_id}/records",
        headers=headers,
        json={
            "record_type": "sleep",
            "occurred_at": now.isoformat(),
            "payload": {"kind": "sleep", "duration_minutes": 90},
            "note": None,
        },
    )
    assert sleep.status_code == 201, sleep.text
    growth = client.post(
        f"/api/v1/babies/{baby_id}/records",
        headers=headers,
        json={
            "record_type": "growth",
            "occurred_at": (now - timedelta(days=1)).isoformat(),
            "payload": {"kind": "growth", "height_cm": "68.5", "weight_kg": "8.2"},
            "note": None,
        },
    )
    assert growth.status_code == 201, growth.text
    feeding = client.post(
        f"/api/v1/babies/{baby_id}/records",
        headers=headers,
        json={
            "record_type": "feeding",
            "occurred_at": now.isoformat(),
            "payload": {"kind": "feeding", "feeding_type": "formula", "amount_ml": 120},
            "note": None,
        },
    )
    assert feeding.status_code == 201, feeding.text

    with SessionLocal() as db:
        user = db.scalar(select(User).limit(1))
        scope = BabyScope(db, user.family_id, UUID(baby_id))
        sleep_data = scope.get_recent_sleep(days=7)
        assert sleep_data["session_count"] == 1
        assert sleep_data["total_minutes"] == 90
        assert sleep_data["sessions"][0]["duration_minutes"] == 90
        growth_data = scope.get_growth_history()
        assert growth_data["point_count"] == 1
        assert growth_data["latest"]["height_cm"] is not None
        assert float(growth_data["latest"]["height_cm"]) == 68.5


def test_baby_memory_save_and_search(auth):
    from uuid import UUID

    from sqlalchemy import select

    from app.auth.models import User
    from app.record.database import SessionLocal

    headers = auth()
    client = TestClient(app)
    baby_id = _create_baby(client, headers)
    with SessionLocal() as db:
        user = db.scalar(select(User).limit(1))
        scope = BabyScope(db, user.family_id, UUID(baby_id))
        saved = scope.save_baby_memory("通常晚上八点左右入睡", category="sleep")
        assert saved["id"]
        hits = scope.search_baby_memory("入睡")
        assert len(hits) == 1
        assert "八点" in hits[0]["content"]
        db.commit()


def test_chat_image_media_wrong_family_404(auth):
    client = TestClient(app)
    headers_a = auth("openid-img-a")
    baby_a = _create_baby(client, headers_a)
    upload = client.post(
        "/api/v1/media",
        data={"baby_id": baby_a},
        files={"file": ("photo.jpg", b"\xff\xd8\xff\xd9", "image/jpeg")},
        headers=headers_a,
    )
    assert upload.status_code == 201, upload.text
    media_id = upload.json()["id"]
    headers_b = auth("openid-img-b")
    baby_b = _create_baby(client, headers_b)
    response = client.post(
        "/api/v1/ai/chat",
        headers=headers_b,
        json={"baby_id": baby_b, "message": "这是什么", "media_id": media_id},
    )
    assert response.status_code == 404


def test_chat_with_own_image_accepted_without_model(auth):
    """无大模型时带图不 500，走降级卡片。"""
    headers = auth()
    client = TestClient(app)
    baby_id = _create_baby(client, headers)
    # Minimal JPEG
    upload = client.post(
        "/api/v1/media",
        data={"baby_id": baby_id},
        files={"file": ("photo.jpg", b"\xff\xd8\xff\xd9", "image/jpeg")},
        headers=headers,
    )
    assert upload.status_code == 201, upload.text
    media_id = upload.json()["id"]
    response = client.post(
        "/api/v1/ai/chat",
        headers=headers,
        json={"baby_id": baby_id, "message": "", "media_id": media_id},
    )
    assert response.status_code == 200, response.text
    assert "图片" in response.json()["answer"]["summary"] or response.json()["answer"]["summary"]

@pytest.mark.parametrize("failure_stage", ["initialize", "index", "search"])
def test_chat_degrades_when_vector_store_is_unavailable(auth, monkeypatch, failure_stage):
    from app.ai import qdrant_store

    local_index = qdrant_store.get_qdrant()
    if failure_stage == "search":
        with SessionLocal() as db:
            assert seed_knowledge(db) > 0
    unavailable = Mock(wraps=local_index)
    offline = ResponseHandlingException(httpx.ConnectError("offline"))
    if failure_stage == "initialize":
        unavailable.get_collections.side_effect = offline
    elif failure_stage == "index":
        unavailable.upsert.side_effect = offline
    unavailable.query_points.side_effect = offline
    monkeypatch.setattr(qdrant_store, "_client", unavailable)

    headers = auth()
    client = TestClient(app, raise_server_exceptions=False)
    baby_id = _create_baby(client, headers)
    response = client.post(
        "/api/v1/ai/chat", headers=headers,
        json={"baby_id": baby_id, "message": "今天记录了什么？"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["answer"]["sources"] == []
    with SessionLocal() as db:
        seeded = db.scalar(select(RagDocument.id).limit(1)) is not None
        assert seeded == (failure_stage == "search")
    history = client.get("/api/v1/ai/conversations/active", headers=headers, params={"baby_id": baby_id})
    assert history.status_code == 200, history.text
    assert [item["role"] for item in history.json()["messages"]] == ["user", "assistant"]
