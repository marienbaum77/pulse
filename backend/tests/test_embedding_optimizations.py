from datetime import timedelta
import json
from types import SimpleNamespace

import numpy as np
import pytest

from app import db, jobs, scheduler
from app.pipeline import process
from app.providers import OpenAICompatProvider
from app.textutil import utcnow

from .helpers import MiniServer, make_project

pytestmark = pytest.mark.usefixtures("clean")


async def test_openai_embed_buckets_by_length_and_restores_original_order(monkeypatch):
    sent_batches: list[list[str]] = []

    def handler(method, path, headers, body):
        payload = json.loads(body)
        batch = payload["input"]
        sent_batches.append(batch)
        data = [
            {"index": i, "embedding": [float(len(text)), float(sum(ord(c) for c in text))]}
            for i, text in enumerate(batch)
        ]
        return 200, {"Content-Type": "application/json"}, json.dumps({"data": data, "usage": {"prompt_tokens": len(batch)}})

    texts = ["aaaaa", "b", "cccccccc", "dd", "eee"]
    async with MiniServer(handler) as srv:
        settings = SimpleNamespace(
            llm_chat_enabled=False,
            llm_model="stub",
            embed_model="bge-m3",
            llm_timeout=10.0,
            embed_batch_size=2,
            llm_base_url=srv.url + "/v1",
            llm_api_key="k",
            embed_base_url=srv.url + "/v1",
            embed_api_key="k",
        )
        monkeypatch.setattr("app.providers.get_settings", lambda: settings)
        provider = OpenAICompatProvider()
        try:
            empty = await provider.embed([])
            assert len(empty) == 0 and sent_batches == []

            vecs = await provider.embed(texts)
        finally:
            await provider._client.aclose()
            if provider._embed_client is not provider._client:
                await provider._embed_client.aclose()

    assert sent_batches == [["b", "dd"], ["eee", "aaaaa"], ["cccccccc"]]
    assert vecs.shape == (len(texts), 2)
    for i, text in enumerate(texts):
        assert vecs[i].tolist() == [float(len(text)), float(sum(ord(c) for c in text))]


async def test_embed_new_skips_aspect_vectors_when_no_new_items_and_caches_in_kv():
    class CountingProvider:
        name = "openai"
        embed_model = "test-emb"

        def __init__(self):
            self.calls: list[list[str]] = []

        async def embed(self, texts: list[str], project_id: int | None = None) -> np.ndarray:
            self.calls.append(list(texts))
            out = np.zeros((len(texts), 4), dtype=np.float32)
            for i, t in enumerate(texts):
                out[i, len(t) % 4] = 1.0
            return out

    pid = await make_project()
    await db.execute("UPDATE projects SET topic = 'базы данных, облака', topic_aspects = '[]'::jsonb WHERE id = %s", (pid,))
    project = await process.get_project(pid)
    prov = CountingProvider()

    # 1. Нет новых материалов -> аспекты вообще не запрашиваются
    assert await process.embed_new(project, prov) == 0
    assert prov.calls == []

    # 2. Появился материал -> аспекты посчитаны один раз и закешированы в kv
    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, text, published_at, status) "
        "VALUES (%s, 'h1', 'Новая БД', 'Подробное описание релиза базы данных', now(), 'new')",
        (pid,),
    )
    assert await process.embed_new(project, prov) == 1
    assert len(prov.calls) == 2
    assert prov.calls[0] == ["базы данных", "облака"]
    cached = await db.fetchone("SELECT value FROM kv WHERE key = %s", (f"aspect_vectors:{pid}",))
    assert cached and cached["value"]["aspects"] == ["базы данных", "облака"]

    # 3. Следующий материал использует кеш аспектов без повторного вызова модели
    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, text, published_at, status) "
        "VALUES (%s, 'h2', 'Облачный кластер', 'Описание нового облачного сервиса', now(), 'new')",
        (pid,),
    )
    assert await process.embed_new(project, prov) == 1
    assert len(prov.calls) == 3  # только сам материал, без аспектов

    # 4. Смена подтем сбрасывает кеш
    await db.execute("UPDATE projects SET topic = 'нейросети', topic_aspects = '[]'::jsonb WHERE id = %s", (pid,))
    project = await process.get_project(pid)
    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, text, published_at, status) "
        "VALUES (%s, 'h3', 'Модель ИИ', 'Новая модель вышла в релиз', now(), 'new')",
        (pid,),
    )
    assert await process.embed_new(project, prov) == 1
    assert len(prov.calls) == 5
    assert prov.calls[3] == ["нейросети"]


async def test_embed_new_avoids_duplicate_embedding_when_body_empty_or_equals_title():
    class CaptureProvider:
        name = "openai"
        embed_model = "test-emb"

        def __init__(self):
            self.seen: list[str] = []

        async def embed(self, texts: list[str], project_id: int | None = None) -> np.ndarray:
            self.seen.extend(texts)
            out = np.zeros((len(texts), 4), dtype=np.float32)
            for i in range(len(texts)):
                out[i, i % 4] = 1.0
            return out

    pid = await make_project()
    await db.execute("UPDATE projects SET topic_aspects = '[]'::jsonb, topic = '' WHERE id = %s", (pid,))
    long_body = "Длинный подробный текст статьи. " + ("x" * 300)
    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, text, published_at, status) VALUES "
        "(%s, 'e1', 'Короткий пост без текста', '', now(), 'new'), "
        "(%s, 'e2', 'Заголовок равен тексту', 'Заголовок равен тексту', now(), 'new'), "
        "(%s, 'e3', 'Заголовок статьи', %s, now(), 'new')",
        (pid, pid, pid, long_body),
    )
    prov = CaptureProvider()
    assert await process.embed_new(await process.get_project(pid), prov) == 3
    # Единый компактный вектор: заголовок без дублирования тела и лид не длиннее EMBED_LEAD_CHARS
    assert prov.seen == [
        "Короткий пост без текста",
        "Заголовок равен тексту",
        f"Заголовок статьи. {long_body[:process.EMBED_LEAD_CHARS]}",
    ]
    rows = await db.fetchall("SELECT url_hash, embedding, title_embedding FROM items WHERE project_id = %s ORDER BY url_hash", (pid,))
    for row in rows:
        assert np.allclose(row["embedding"], row["title_embedding"])
    assert not np.allclose(rows[0]["embedding"], rows[1]["embedding"])
    assert not np.allclose(rows[1]["embedding"], rows[2]["embedding"])


async def test_deduplicate_new_leaves_duplicate_items_without_vectors():
    pid = await make_project()
    text = "Инженеры выпустили крупное обновление системы хранения данных с репликацией и снапшотами для кластеров."
    vec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    cluster = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen, item_count, centroid) "
        "VALUES (%s, 'Обновление СХД', now(), now(), 1, %s) RETURNING id",
        (pid, vec),
    )
    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, text, published_at, status, cluster_id, embedding, title_embedding, topic_score) "
        "VALUES (%s, 'orig', 'Обновление СХД', %s, now(), 'clustered', %s, %s, %s, 0.9)",
        (pid, text, cluster["id"], vec, vec),
    )
    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, text, published_at, status) "
        "VALUES (%s, 'dup', 'Обновление СХД', %s, now(), 'new')",
        (pid, text),
    )
    stats = await process.deduplicate_new(await process.get_project(pid))
    assert stats["duplicates"] == 1
    dup = await db.fetchone("SELECT status, cluster_id, embedding, title_embedding FROM items WHERE url_hash = 'dup'")
    assert dup["status"] == "duplicate"
    assert dup["cluster_id"] == cluster["id"]
    assert dup["embedding"] is None and dup["title_embedding"] is None


async def test_process_project_job_enqueues_all_pending_sources_in_parallel():
    pid = await make_project()
    s1 = await db.fetchone("INSERT INTO sources(project_id, type, name, url) VALUES (%s, 'rss', 'S1', 'https://s1.test/rss') RETURNING id", (pid,))
    s2 = await db.fetchone("INSERT INTO sources(project_id, type, name, url) VALUES (%s, 'rss', 'S2', 'https://s2.test/rss') RETURNING id", (pid,))
    for idx, sid in enumerate((s1["id"], s2["id"])):
        await db.execute(
            "INSERT INTO items(project_id, source_id, url, url_hash, title, text, published_at) "
            "VALUES (%s, %s, %s, %s, 'Короткий', 'Тизер', now())",
            (pid, sid, f"https://s{idx+1}.test/1", f"short-{idx}"),
        )
    with pytest.raises(jobs.Retry):
        await process.process_project_job({"project_id": pid})
    enqueued = await db.fetchall(
        "SELECT (payload->>'source_id')::int AS sid FROM jobs WHERE kind = 'enrich_articles' AND status = 'queued' ORDER BY id"
    )
    assert {r["sid"] for r in enqueued} == {s1["id"], s2["id"]}


async def test_maintenance_and_clear_clusters_prune_stale_vectors_safely():
    pid = await make_project()
    vec = np.array([1.0, 0.5, 0.0, 0.0], dtype=np.float32)
    old_ts = utcnow() - timedelta(days=5)

    old_closed = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen, state, centroid) "
        "VALUES (%s, 'Старый закрытый', %s, %s, 'closed', %s) RETURNING id",
        (pid, old_ts, old_ts, vec),
    )
    old_drafted_closed = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen, state, centroid) "
        "VALUES (%s, 'Закрытый с черновиком', %s, %s, 'closed', %s) RETURNING id",
        (pid, old_ts, old_ts, vec),
    )
    await db.execute(
        "INSERT INTO drafts(project_id, cluster_ids, title, body, status) VALUES (%s, %s, 'Драфт', 'Текст', 'pending_review')",
        (pid, [old_drafted_closed["id"]]),
    )
    open_cluster = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen, state, centroid) "
        "VALUES (%s, 'Актуальный', now(), now(), 'open', %s) RETURNING id",
        (pid, vec),
    )
    clear_target = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen, state, centroid) "
        "VALUES (%s, 'На очистку', now(), now(), 'open', %s) RETURNING id",
        (pid, vec),
    )

    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, text, published_at, status, cluster_id, embedding, title_embedding) VALUES "
        "(%s, 'ign', 'Ignored', 't', now(), 'ignored', NULL, %s, %s), "
        "(%s, 'dup', 'Dup', 't', now(), 'duplicate', %s, %s, %s), "
        "(%s, 'old-c', 'Old', 't', %s, 'clustered', %s, %s, %s), "
        "(%s, 'draft-c', 'Drafted', 't', %s, 'clustered', %s, %s, %s), "
        "(%s, 'open-c', 'Open', 't', now(), 'clustered', %s, %s, %s), "
        "(%s, 'clr-c', 'Clear', 't', now(), 'clustered', %s, %s, %s)",
        (
            pid, vec, vec,
            pid, open_cluster["id"], vec, vec,
            pid, old_ts, old_closed["id"], vec, vec,
            pid, old_ts, old_drafted_closed["id"], vec, vec,
            pid, open_cluster["id"], vec, vec,
            pid, clear_target["id"], vec, vec,
        ),
    )

    await scheduler.maintenance()

    by_hash = {
        r["url_hash"]: r
        for r in await db.fetchall("SELECT url_hash, embedding, title_embedding FROM items WHERE project_id = %s", (pid,))
    }
    assert by_hash["ign"]["embedding"] is None and by_hash["ign"]["title_embedding"] is None
    assert by_hash["dup"]["embedding"] is None and by_hash["dup"]["title_embedding"] is None
    assert by_hash["old-c"]["embedding"] is None and by_hash["old-c"]["title_embedding"] is None
    assert by_hash["draft-c"]["embedding"] is not None and by_hash["draft-c"]["title_embedding"] is not None
    assert by_hash["open-c"]["embedding"] is not None and by_hash["open-c"]["title_embedding"] is not None

    c_old = await db.fetchone("SELECT centroid FROM clusters WHERE id = %s", (old_closed["id"],))
    c_draft = await db.fetchone("SELECT centroid FROM clusters WHERE id = %s", (old_drafted_closed["id"],))
    c_open = await db.fetchone("SELECT centroid FROM clusters WHERE id = %s", (open_cluster["id"],))
    assert c_old["centroid"] is None
    assert c_draft["centroid"] is not None
    assert c_open["centroid"] is not None

    await process.clear_clusters(pid)
    cleared = await db.fetchone("SELECT status, embedding, title_embedding FROM items WHERE url_hash = 'clr-c'")
    assert cleared["status"] == "ignored"
    assert cleared["embedding"] is None and cleared["title_embedding"] is None


async def test_halfvec_storage_and_pgvector_operations():
    cols = await db.fetchall(
        "SELECT table_name, column_name, udt_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND ("
        "(table_name = 'items' AND column_name IN ('embedding', 'title_embedding')) OR "
        "(table_name = 'clusters' AND column_name IN ('centroid', 'published_centroid')) OR "
        "(table_name = 'projects' AND column_name = 'topic_embedding') OR "
        "(table_name = 'editorial_examples' AND column_name = 'hook_embedding')) "
        "ORDER BY table_name, column_name"
    )
    assert len(cols) == 6
    assert all(c["udt_name"] == "halfvec" for c in cols)

    pid = await make_project()
    v1 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    v2 = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
    await db.execute("UPDATE projects SET topic_embedding = %s WHERE id = %s", (v1, pid))
    proj = await db.fetchone("SELECT topic_embedding FROM projects WHERE id = %s", (pid,))
    assert isinstance(proj["topic_embedding"], np.ndarray)
    assert proj["topic_embedding"].dtype == np.float32
    assert np.allclose(proj["topic_embedding"], v1, atol=1e-3)

    cluster = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen, centroid) VALUES (%s, 'C', now(), now(), %s) RETURNING id",
        (pid, v1),
    )
    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, text, published_at, status, cluster_id, embedding, title_embedding) "
        "VALUES (%s, 'h1', 'First', 't', now(), 'clustered', %s, %s, %s), "
        "(%s, 'h2', 'Second', 't', now(), 'clustered', %s, %s, %s)",
        (pid, cluster["id"], v1, v1, pid, cluster["id"], v2, v2),
    )
    nearest = await db.fetchone(
        "SELECT i.title, vector_dims(i.embedding) AS dims FROM items i JOIN clusters c ON c.id = i.cluster_id "
        "WHERE c.id = %s ORDER BY i.embedding <=> c.centroid LIMIT 1",
        (cluster["id"],),
    )
    assert nearest == {"title": "First", "dims": 4}
    avg_row = await db.fetchone(
        "SELECT avg(title_embedding) AS avg_title FROM items WHERE cluster_id = %s",
        (cluster["id"],),
    )
    assert isinstance(avg_row["avg_title"], np.ndarray) and avg_row["avg_title"].dtype == np.float32
    assert np.allclose(avg_row["avg_title"], np.array([0.5, 0.5, 0.0, 0.0], dtype=np.float32), atol=1e-3)
