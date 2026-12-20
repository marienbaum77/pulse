"""Обработка проекта: эмбеддинги → инкрементальная кластеризация → скоринг NWS."""
from collections import defaultdict
from datetime import timedelta
import logging
import re
import time

import numpy as np
from psycopg.types.json import Jsonb

from .. import db, events, jobs
from ..config import get_settings
from ..providers import refresh_provider
from ..textutil import utcnow
from .ingest import NEEDS_CONTENT_SQL
from . import minhash as minhash_mod
from . import scoring
from . import interest as interest_mod
from .clustering_core import MAX_REPRESENTATIVES, Cluster, OnlineClusterer, unit_vector

log = logging.getLogger("pulse.process")
DUP_SIM = 0.985  # сходство, выше которого материал считается почти-дубликатом уже принятого
SEARCH_SIM_THRESHOLD = 0.84
# В curated-режиме сюжет — это один материал и его пересказы; тематически близкие видео остаются отдельными кандидатами.
CURATED_SIM_THRESHOLD = 0.88
EMBED_BATCH_SIZE = 24


def _source_key(publisher_name: str | None, source_name: str | None, source_id: int | None) -> str | None:
    name = (publisher_name or "").strip() or (source_name or "").strip()
    if name:
        return name.casefold()
    if source_id is not None:
        return f"src:{int(source_id)}"
    return None


async def set_pipeline_progress(project_id: int, stage: str, **extra) -> None:
    """Сохраняет текущий этап конвейера в kv и рассылает SSE-событие."""
    payload = {"stage": stage, "updated_at": utcnow().isoformat(), **extra}
    if db.pool is not None:
        try:
            await db.execute(
                "INSERT INTO kv(key, value, updated_at) VALUES (%s, %s, now()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                (f"pipeline_progress:{project_id}", Jsonb(payload)),
            )
        except Exception:
            log.debug("failed to store pipeline_progress for project %s", project_id, exc_info=True)
    await events.notify("pipeline_progress", project_id=project_id, stage=stage, **extra)


def parse_topic_aspects(topic: str) -> list[str]:
    """Разбивает строку темы на подтемы по запятым, переносам строк, точкам с запятой, точкам и двоеточиям.
    Нужно, чтобы «размытая» тема из многих понятий не превращалась в один усреднённый вектор."""
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;.:\n]", topic or ""):
        part = part.strip()
        key = part.casefold()
        if part and key not in seen:
            seen.add(key)
            out.append(part[:120])
    return out


def project_topic_aspects(project: dict) -> list[str]:
    """Разбирает строку темы проекта на подтемы; если остались сохранённые topic_aspects, использует их как запасной вариант."""
    parsed = parse_topic_aspects(project.get("topic", ""))
    if parsed:
        return parsed
    raw = project.get("topic_aspects") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(a).strip()[:120] for a in raw if str(a).strip()]


async def load_aspect_vectors(project: dict, provider) -> np.ndarray | None:
    """Векторы аспектов темы с кешированием в kv; None, если аспектов нет или провайдер без настоящих эмбеддингов."""
    if provider.name == "stub":
        return None
    aspects = project_topic_aspects(project)
    if not aspects:
        return None
    pid = project["id"]
    sig = f"{provider.name}:{getattr(provider, 'embed_model', '')}"
    cache_key = f"aspect_vectors:{pid}"
    if db.pool is not None:
        cached = await db.fetchone("SELECT value FROM kv WHERE key = %s", (cache_key,))
        val = cached["value"] if cached else None
        if isinstance(val, dict) and val.get("sig") == sig and val.get("aspects") == aspects and val.get("vectors"):
            return np.asarray(val["vectors"], dtype=np.float32)
    vecs = np.asarray(await provider.embed(aspects, project_id=pid), dtype=np.float32)
    if db.pool is not None and len(vecs):
        await db.execute(
            "INSERT INTO kv(key, value, updated_at) VALUES (%s, %s, now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (cache_key, Jsonb({"sig": sig, "aspects": aspects, "vectors": vecs.tolist()})),
        )
    return vecs


def max_aspect_similarity(vectors: np.ndarray, aspect_vecs: np.ndarray) -> np.ndarray:
    """Для каждого вектора — максимальный косинус к аспектам темы (0..1)."""
    v = np.asarray(vectors, dtype=np.float32)
    v = v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-12)
    a = np.asarray(aspect_vecs, dtype=np.float32)
    a = a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-12)
    return np.clip(v @ a.T, 0.0, 1.0).max(axis=1)



class VectorIndex:
    """Растущая матрица единичных векторов для поиска ближайшего точным перебором (окно небольшое — индекс не нужен)."""

    def __init__(self):
        self.ids: list[int] = []
        self._m: np.ndarray | None = None

    def add(self, item_id: int, v: np.ndarray) -> None:
        if self._m is None:
            self._m = np.zeros((256, v.shape[0]), dtype=np.float32)
        if len(self.ids) >= self._m.shape[0]:
            self._m = np.vstack([self._m, np.zeros_like(self._m)])
        self._m[len(self.ids)] = v
        self.ids.append(item_id)

    def best(self, v: np.ndarray) -> tuple[int | None, float]:
        if not self.ids:
            return None, 0.0
        sims = self._m[: len(self.ids)] @ v
        j = int(np.argmax(sims))
        return self.ids[j], float(sims[j])


async def get_project(project_id: int) -> dict | None:
    return await db.fetchone("SELECT * FROM projects WHERE id = %s", (project_id,))


async def ensure_topic_embedding(project: dict, provider) -> None:
    if project["topic"].strip() and project["topic_embedding"] is None:
        vec = (await provider.embed([project["topic"]], project_id=project["id"]))[0]
        await db.execute("UPDATE projects SET topic_embedding = %s WHERE id = %s", (vec, project["id"]))
        project["topic_embedding"] = vec


async def ensure_embedding_space(project: dict, provider) -> bool:
    """Векторы разных моделей несравнимы (и часто разной размерности). Если модель эмбеддингов сменили — например, демо-режим на bge-m3 —
    пересчитываем векторы и пересобираем сюжеты. Материалы, черновики и публикации при этом сохраняются. True — пересчёт был."""
    pid = project["id"]
    sig = f"{provider.name}:{provider.embed_model}"
    key = f"embedding_signature:{pid}"
    row = await db.fetchone("SELECT value FROM kv WHERE key = %s", (key,))
    stored = row["value"].get("sig") if row else None
    changed = stored is not None and stored != sig
    if stored is None:
        existing = await db.fetchone("SELECT vector_dims(embedding) AS d FROM items WHERE project_id = %s AND embedding IS NOT NULL LIMIT 1", (pid,))
        if existing:  # база создана версией без записи о модели: сверяем размерность
            changed = int((await provider.embed(["ping"]))[0].shape[0]) != existing["d"]
    if changed:
        log.warning("project %s: модель эмбеддингов изменилась (%s → %s), пересчитываем векторы и сюжеты", pid, stored, sig)
        async with db.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM clusters c WHERE c.project_id = %s AND NOT EXISTS (SELECT 1 FROM drafts d WHERE c.id = ANY(d.cluster_ids))", (pid,))
                await conn.execute(
                    "UPDATE clusters SET centroid = NULL, published_centroid = NULL, score = NULL, score_breakdown = NULL, "
                    "state = CASE WHEN state = 'published' THEN 'published' ELSE 'closed' END WHERE project_id = %s", (pid,))
                await conn.execute("UPDATE items SET status = 'new', embedding = NULL, title_embedding = NULL, topic_score = NULL, cluster_id = NULL, dup_of = NULL, minhash = NULL WHERE project_id = %s", (pid,))
                await conn.execute("UPDATE projects SET topic_embedding = NULL WHERE id = %s", (pid,))
    from psycopg.types.json import Jsonb as _J
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES (%s, %s, now()) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        (key, _J({"sig": sig})),
    )
    return changed


async def deduplicate_new(project: dict) -> dict[str, int]:
    """Stage 1: Лексическая дедупликация новых материалов через MinHash/LSH.

    Для материалов со статусом 'new' ищет почти-дубликаты (перепечатки) среди материалов
    в текущем временном окне проекта.
    Если сходство Жаккара >= threshold (по умолчанию 0.82):
      - материал помечается как status='duplicate' с dup_of=parent_id;
      - наследует embedding, title_embedding, topic_score и cluster_id родителя (если родитель уже кластеризован);
      - НЕ отправляется на вычисление нейросетевых эмбеддингов в embed_new, экономя время и ресурсы GPU;
      - источник материала учитывается в source_count и охвате (coverage) сюжета.
    """
    settings = get_settings()
    if not settings.minhash_dedup_enabled:
        return {"checked": 0, "duplicates": 0}

    pid = project["id"]
    # Подборочный контент живёт дольше новостей — перепечатки ищем во всём его окне.
    curated_hours = project["curated_window_hours"] if project["content_profile"] != "news" else 0
    window = timedelta(hours=max(project["window_hours"], curated_hours))
    threshold = getattr(settings, "minhash_threshold", minhash_mod.DEFAULT_THRESHOLD)

    new_rows = await db.fetchall(
        "SELECT id, title, text, minhash FROM items WHERE project_id = %s AND status = 'new' ORDER BY published_at, id",
        (pid,),
    )
    if not new_rows:
        return {"checked": 0, "duplicates": 0}

    since = utcnow() - window
    existing_rows = await db.fetchall(
        "SELECT id, minhash, cluster_id, dup_of, "
        "CASE WHEN minhash IS NULL THEN title ELSE '' END AS title, "
        "CASE WHEN minhash IS NULL THEN text ELSE '' END AS text "
        "FROM items WHERE project_id = %s AND status IN ('embedded', 'clustered') AND published_at >= %s "
        "ORDER BY published_at, id",
        (pid, since),
    )

    index = minhash_mod.MinHashLSHIndex(threshold=threshold)
    backfill_minhashes: list[tuple[bytes, int]] = []
    for r in existing_rows:
        raw_mh = r["minhash"]
        if raw_mh:
            sig = np.frombuffer(raw_mh, dtype=np.uint32)
        else:
            sig = minhash_mod.compute_minhash(f"{r['title']}. {r['text'][:1200]}")
            backfill_minhashes.append((sig.tobytes(), r["id"]))
        index.insert(r["id"], sig, meta={"id": r["id"], "cluster_id": r["cluster_id"], "dup_of": r["dup_of"]})

    if backfill_minhashes:
        async with db.pool.connection() as conn:
            for mh_bytes, item_id in backfill_minhashes:
                await conn.execute("UPDATE items SET minhash = %s WHERE id = %s", (mh_bytes, item_id))

    duplicates_count = 0
    touched_clusters: set[int] = set()

    async with db.pool.connection() as conn:
        for r in new_rows:
            raw_mh = r["minhash"]
            if raw_mh:
                sig = np.frombuffer(raw_mh, dtype=np.uint32)
            else:
                sig = minhash_mod.compute_minhash(f"{r['title']}. {r['text'][:1200]}")

            sig_bytes = sig.tobytes()
            match_id, sim = index.query(sig)

            if match_id is not None:
                parent_meta = index.get_meta(match_id) or {}
                root_id = parent_meta.get("dup_of") or match_id
                parent_cluster_id = parent_meta.get("cluster_id")

                await conn.execute(
                    "UPDATE items SET status = 'duplicate', dup_of = %s, cluster_id = %s, "
                    "embedding = NULL, title_embedding = NULL, minhash = %s "
                    "WHERE id = %s",
                    (root_id, parent_cluster_id, sig_bytes, r["id"]),
                )
                duplicates_count += 1
                if parent_cluster_id is not None:
                    touched_clusters.add(parent_cluster_id)
            else:
                await conn.execute("UPDATE items SET minhash = %s WHERE id = %s", (sig_bytes, r["id"]))
                item_meta = {
                    "id": r["id"],
                    "cluster_id": None,
                    "dup_of": None,
                }
                index.insert(r["id"], sig, meta=item_meta)

    if touched_clusters:
        async with db.pool.connection() as conn:
            await conn.execute(AGG_SQL, (list(touched_clusters),))

    log.info("project %s: MinHash checked %d new items, detected %d duplicates", pid, len(new_rows), duplicates_count)
    return {"checked": len(new_rows), "duplicates": duplicates_count}


_UNSET = object()


EMBED_LEAD_CHARS = 250


def _compact_embed_text(title: str, body: str) -> str:
    """Компактный текст для одного эмбеддинга: заголовок + короткий лид до 250 знаков (в 3–6x быстрее 1200-значного тела)."""
    t = (title or "").strip()
    b = (body or "").strip()
    if not b or b == t:
        return t
    return f"{t}. {b[:EMBED_LEAD_CHARS]}"


async def embed_new(project: dict, provider) -> int:
    """Вычисляет один компактный вектор (заголовок + короткий лид) для новых материалов.
    Заодно считается topic_score — максимальная близость к подтемам проекта."""
    total = 0
    pid = project["id"]
    count_row = await db.fetchone(
        "SELECT count(*) AS n FROM items WHERE project_id = %s AND status = 'new'",
        (pid,),
    )
    total_new = int(count_row["n"]) if count_row else 0
    embed_model = getattr(provider, "embed_model", "") or ""
    if total_new > 0:
        await set_pipeline_progress(pid, "embedding", done=0, total=total_new, model=embed_model)
    started = time.monotonic()
    aspect_vecs: object = _UNSET
    while True:
        rows = await db.fetchall(
            "SELECT id, title, text FROM items WHERE project_id = %s AND status = 'new' ORDER BY id LIMIT %s",
            (pid, EMBED_BATCH_SIZE),
        )
        if not rows:
            return total
        if aspect_vecs is _UNSET:
            aspect_vecs = await load_aspect_vectors(project, provider)
        inputs = [_compact_embed_text(row["title"], row["text"] or "") for row in rows]
        vecs = np.asarray(await provider.embed(inputs, project_id=pid), dtype=np.float32)
        scores = max_aspect_similarity(vecs, aspect_vecs) if aspect_vecs is not None else None
        update_params = [
            (vecs[i], vecs[i], None if scores is None else float(scores[i]), row["id"])
            for i, row in enumerate(rows)
        ]
        async with db.pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.executemany(
                    "UPDATE items SET title_embedding = %s, embedding = %s, status = 'embedded', topic_score = %s "
                    "WHERE id = %s AND status = 'new'",
                    update_params,
                )
        total += len(rows)
        elapsed = max(time.monotonic() - started, 0.01)
        await set_pipeline_progress(
            pid,
            "embedding",
            done=total,
            total=max(total, total_new),
            items_per_sec=round(total / elapsed, 1),
            model=embed_model,
        )


# Догонка для материалов, встроенных до появления topic_score: свежие первыми — они сильнее влияют на рейтинг.
# Вектор заголовка уже есть у большинства материалов, поэтому topic_score пересчитывается без обращений к модели.
TOPIC_BACKFILL_BATCH = 128
_BACKFILL_BASE = (
    "i.project_id = %s AND i.status = 'clustered' AND i.embedding IS NOT NULL "
    "AND EXISTS (SELECT 1 FROM clusters c WHERE c.id = i.cluster_id AND c.state IN ('open','published'))"
)
TITLE_BACKFILL_WHERE = f"{_BACKFILL_BASE} AND i.title_embedding IS NULL"
TOPIC_BACKFILL_WHERE = f"{_BACKFILL_BASE} AND (i.title_embedding IS NULL OR i.topic_score IS NULL)"


async def needs_topic_backfill(project_id: int, with_scores: bool = True) -> bool:
    where = TOPIC_BACKFILL_WHERE if with_scores else TITLE_BACKFILL_WHERE
    return await db.fetchone(f"SELECT 1 FROM items i WHERE {where} LIMIT 1", (project_id,)) is not None


async def backfill_topic_scores(project_id: int, provider, limit: int = TOPIC_BACKFILL_BATCH) -> int:
    """Одна порция догонки: досчитывает векторы заголовков и topic_score старым материалам."""
    project = await get_project(project_id)
    if not project:
        return 0
    aspect_vecs = await load_aspect_vectors(project, provider)
    where = TOPIC_BACKFILL_WHERE if aspect_vecs is not None else TITLE_BACKFILL_WHERE
    rows = await db.fetchall(
        f"SELECT i.id, i.title, i.title_embedding FROM items i WHERE {where} ORDER BY i.published_at DESC, i.id LIMIT %s",
        (project_id, limit),
    )
    if not rows:
        return 0
    missing = [row["title"] for row in rows if row["title_embedding"] is None]
    fresh = iter(await provider.embed(missing, project_id=project_id) if missing else [])
    title_vecs = np.asarray(
        [next(fresh) if row["title_embedding"] is None else row["title_embedding"] for row in rows], dtype=np.float32
    )
    scores = max_aspect_similarity(title_vecs, aspect_vecs) if aspect_vecs is not None else None
    async with db.pool.connection() as conn:
        for i, row in enumerate(rows):
            await conn.execute(
                "UPDATE items SET title_embedding = COALESCE(title_embedding, %s), topic_score = %s WHERE id = %s",
                (title_vecs[i], None if scores is None else float(scores[i]), row["id"]),
            )
    return len(rows)


async def schedule_topic_backfill(project_id: int) -> None:
    await jobs.enqueue("backfill_topic_scores", {"project_id": project_id}, dedupe_key=f"topic-backfill:{project_id}")


@jobs.handler("backfill_topic_scores")
async def backfill_topic_scores_job(payload: dict) -> None:
    project_id = int(payload["project_id"])
    project = await get_project(project_id)
    if not project or not project["active"]:
        return
    provider = await refresh_provider()
    if provider.name == "stub":
        return  # без настоящих эмбеддингов тема не измеряется — догонять нечего
    with_scores = bool(project_topic_aspects(project))
    # Отдельный ключ, а не блокировка проекта: бэкфилл не мешает process_project, но две порции не дублируют работу.
    async with db.advisory_lock(db.AdvisoryLock.PROJECT_TOPIC_BACKFILL, project_id) as got:
        if not got:
            return  # уже работает другая порция; она сама поставит продолжение
        done = await backfill_topic_scores(project_id, provider)
    if done and await needs_topic_backfill(project_id, with_scores):
        await schedule_topic_backfill(project_id)
    elif done:
        log.info("project %s: topic scores backfill finished", project_id)
        await jobs.enqueue("process_project", {"project_id": project_id}, dedupe_key=f"process:{project_id}")


AGG_SQL = """
UPDATE clusters c SET item_count = s.n, source_count = GREATEST(s.sc, 1), first_seen = s.f, last_seen = s.l
FROM (SELECT i.cluster_id, count(*) AS n,
             count(DISTINCT COALESCE(NULLIF(i.publisher_name, ''), s.name, 'Источник')) AS sc,
             min(i.published_at) AS f, max(i.published_at) AS l
      FROM items i LEFT JOIN sources s ON s.id = i.source_id
      WHERE i.cluster_id = ANY(%s) AND i.status IN ('clustered', 'duplicate') GROUP BY i.cluster_id) s
WHERE c.id = s.cluster_id
"""
TITLE_SQL = """
UPDATE clusters c SET title = COALESCE(
  (SELECT i.title FROM items i WHERE i.cluster_id = c.id AND i.status = 'clustered' ORDER BY i.embedding <=> c.centroid LIMIT 1), c.title)
WHERE c.id = ANY(%s)
"""


def mode_window(project: dict, mode: str) -> timedelta:
    return timedelta(hours=project["curated_window_hours"] if mode == "curated" else project["window_hours"])


async def _cluster_mode(project: dict, mode: str, items: list[dict], *, strict_guards: bool = True) -> tuple[list[tuple[int, Cluster]], list[tuple[int, int]], list[Cluster]]:
    """Кластеризация материалов одного режима. В curated порог высокий: объединяются только пересказы одного
    и того же материала (видео и статья о нём), а не просто близкие по теме — каждый материал сам по себе кандидат."""
    pid = project["id"]
    window = mode_window(project, mode)
    since = items[0]["published_at"] - window
    rows = await db.fetchall(
        "SELECT id, centroid, item_count, first_seen, last_seen FROM clusters "
        "WHERE project_id = %s AND mode = %s AND state <> 'closed' AND last_seen >= %s AND centroid IS NOT NULL",
        (pid, mode, since),
    )
    existing_items = await db.fetchall(
        "SELECT i.id, i.cluster_id, i.embedding, i.title_embedding, i.source_id, i.publisher_name, s.name AS source_name "
        "FROM items i LEFT JOIN sources s ON s.id = i.source_id "
        "WHERE i.project_id = %s AND i.mode = %s AND i.status = 'clustered' AND i.embedding IS NOT NULL AND i.published_at >= %s "
        "ORDER BY i.published_at ASC, i.id ASC",
        (pid, mode, since),
    )
    index = VectorIndex()
    cluster_titles: dict[int, list[np.ndarray]] = defaultdict(list)
    cluster_sources: dict[int, set[str]] = defaultdict(set)
    cluster_members: dict[int, list[np.ndarray]] = defaultdict(list)
    for r in existing_items:
        if r.get("embedding") is None:
            continue
        emb = unit_vector(r["embedding"])
        if emb.ndim != 1 or emb.shape[0] == 0:
            continue
        index.add(r["id"], emb)
        cid = r.get("cluster_id")
        if cid is not None:
            cid_int = int(cid)
            if len(cluster_members[cid_int]) < MAX_REPRESENTATIVES:
                cluster_members[cid_int].append(emb)
            if r.get("title_embedding") is not None:
                cluster_titles[cid_int].append(unit_vector(r["title_embedding"]))
            sk = _source_key(r.get("publisher_name"), r.get("source_name"), r.get("source_id"))
            if sk:
                cluster_sources[cid_int].add(sk)

    init_clusters: list[Cluster] = []
    for r in rows:
        cid = int(r["id"])
        t_vecs = cluster_titles.get(cid)
        title_centroid = np.mean(t_vecs, axis=0) if t_vecs else None
        init_clusters.append(
            Cluster.from_db(
                cid,
                r["centroid"],
                r["item_count"],
                r["first_seen"],
                r["last_seen"],
                title_centroid=title_centroid,
                sources=cluster_sources.get(cid, ()),
                members=cluster_members.get(cid, ()),
            )
        )

    base_threshold = max(project["sim_threshold"], CURATED_SIM_THRESHOLD) if mode == "curated" else project["sim_threshold"]
    clusterer = OnlineClusterer(base_threshold, window, init_clusters, strict_guards=strict_guards)

    assigned: list[tuple[int, Cluster]] = []
    dups: list[tuple[int, int]] = []
    for r in items:
        v = unit_vector(r["embedding"])
        near_id, near_sim = index.best(v)
        if near_id is not None and near_sim >= DUP_SIM:
            dups.append((r["id"], near_id))
            continue
        sk = _source_key(r.get("publisher_name"), r.get("source_name"), r.get("source_id"))
        override = max(base_threshold, SEARCH_SIM_THRESHOLD) if r["is_search_result"] else None
        cluster, _ = clusterer.add(
            v,
            r["published_at"],
            title_vec=r.get("title_embedding"),
            source_key=sk,
            threshold_override=override,
        )
        assigned.append((r["id"], cluster))
        index.add(r["id"], v)
    return assigned, dups, [c for c in clusterer.clusters if c.touched]


async def cluster_new(project: dict, provider=None) -> dict:
    pid = project["id"]
    items = await db.fetchall(
        "SELECT i.id, i.published_at, i.embedding, i.title_embedding, i.mode, i.source_id, i.publisher_name, "
        "s.name AS source_name, "
        "EXISTS(SELECT 1 FROM sources s2 WHERE s2.id = i.source_id AND s2.url LIKE 'https://news.google.com/rss/search?%%') AS is_search_result "
        "FROM items i LEFT JOIN sources s ON s.id = i.source_id "
        "WHERE i.project_id = %s AND i.status = 'embedded' ORDER BY i.published_at, i.id",
        (pid,),
    )
    if not items:
        return {"clustered": 0, "duplicates": 0, "new_clusters": 0}
    if provider is None:
        provider = await refresh_provider()
    strict_guards = getattr(provider, "name", "stub") != "stub"
    assigned: list[tuple[int, Cluster]] = []
    dups: list[tuple[int, int]] = []
    touched: list[tuple[str, Cluster]] = []
    for mode in ("news", "curated"):
        batch = [r for r in items if r["mode"] == mode]
        if batch:
            a, d, t = await _cluster_mode(project, mode, batch, strict_guards=strict_guards)
            assigned += a
            dups += d
            touched += [(mode, c) for c in t]

    new_clusters = sum(1 for _, c in touched if c.is_new)
    async with db.pool.connection() as conn:
        async with conn.transaction():
            for mode, c in touched:
                if c.id is None:
                    cur = await conn.execute(
                        "INSERT INTO clusters(project_id, centroid, first_seen, last_seen, item_count, mode) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                        (pid, c.centroid, c.first_seen, c.last_seen, c.n, mode),
                    )
                    c.id = (await cur.fetchone())["id"]
                else:
                    await conn.execute("UPDATE clusters SET centroid = %s WHERE id = %s", (c.centroid, c.id))
            for item_id, c in assigned:
                await conn.execute("UPDATE items SET status = 'clustered', cluster_id = %s WHERE id = %s", (c.id, item_id))
                await conn.execute("UPDATE items SET cluster_id = %s WHERE dup_of = %s AND cluster_id IS NULL", (c.id, item_id))
            for item_id, dup_of in dups:
                await conn.execute(
                    "UPDATE items SET status = 'duplicate', dup_of = %s, cluster_id = (SELECT cluster_id FROM items WHERE id = %s) WHERE id = %s",
                    (dup_of, dup_of, item_id),
                )
            ids = [c.id for _, c in touched]
            if ids:
                await conn.execute(AGG_SQL, (ids,))
                await conn.execute(TITLE_SQL, (ids,))
    return {"clustered": len(assigned), "duplicates": len(dups), "new_clusters": new_clusters}


# Окно сюжета зависит от режима: новость устаревает за window_hours, подборочный материал живёт curated_window_hours.
MODE_WINDOW_SQL = "make_interval(hours => CASE WHEN c.mode = 'curated' THEN %s ELSE %s END)"
SCORE_SQL = f"""
SELECT c.id, c.centroid, c.mode,
  (SELECT avg(i.title_embedding) FROM items i
   WHERE i.cluster_id = c.id AND i.status = 'clustered' AND i.title_embedding IS NOT NULL) AS title_centroid,
  (SELECT avg(i.topic_score) FROM items i
   WHERE i.cluster_id = c.id AND i.status = 'clustered' AND i.topic_score IS NOT NULL) AS topic_score,
  c.source_count, c.last_seen,
  COALESCE((SELECT avg(a) FROM (SELECT DISTINCT s.id, LEAST(1, s.authority * COALESCE(s.performance, 1)) AS a FROM items i JOIN sources s ON s.id = i.source_id
            WHERE i.cluster_id = c.id AND i.status IN ('clustered', 'duplicate')) t), 0.5) AS authority,
  (SELECT count(*) FROM items i WHERE i.cluster_id = c.id AND i.status IN ('clustered', 'duplicate')
     AND i.published_at >= now() - interval '6 hours') AS recent,
  (SELECT COALESCE(max(char_length(btrim(i.text))), 0) FROM items i
   WHERE i.cluster_id = c.id AND i.status IN ('clustered', 'duplicate')) AS content_length,
  (SELECT COALESCE(jsonb_agg(i.meta), '[]'::jsonb) FROM items i
   WHERE i.cluster_id = c.id AND i.status IN ('clustered', 'duplicate')) AS metas
FROM clusters c
WHERE c.project_id = %s AND c.state IN ('open', 'published') AND c.centroid IS NOT NULL
  AND c.last_seen >= now() - {MODE_WINDOW_SQL}
"""


def _windows(project: dict) -> tuple[int, int]:
    return project["curated_window_hours"], project["window_hours"]


async def refresh_clusters(project: dict) -> int:
    """Закрывает устаревшие кластеры и пересчитывает NWS для активных."""
    pid = project["id"]
    await db.execute(
        f"UPDATE clusters c SET state = 'closed' WHERE c.project_id = %s AND c.state = 'open' AND c.last_seen < now() - {MODE_WINDOW_SQL}",
        (pid, *_windows(project)),
    )
    rows = sorted(await db.fetchall(SCORE_SQL, (pid, *_windows(project))), key=lambda r: r["id"])
    now = utcnow()
    # Без настоящей модели эмбеддингов «близость к теме» не измеряется и остаётся нейтральной.
    provider = await refresh_provider()
    await ensure_topic_embedding(project, provider)
    topic_vec = None if provider.name == "stub" else project["topic_embedding"]
    neutral = frozenset({"topic_fit"}) if topic_vec is None else frozenset()
    async with db.pool.connection() as conn:
        for r in rows:
            # Приоритет — средний topic_score материалов сюжета (устойчив к размытому центроиду больших сюжетов).
            # Если оценок ещё нет (старые материалы, идёт догонка), остаётся прежний расчёт по центроиду заголовков.
            item_fit = r["topic_score"] is not None
            centroid = r["title_centroid"] if r["title_centroid"] is not None else r["centroid"]
            age_hours = (now - r["last_seen"]).total_seconds() / 3600
            curated = r["mode"] == "curated"
            if curated:
                feats, row_neutral = scoring.compute_curated_features(
                    centroid=centroid,
                    authority=float(r["authority"]),
                    age_hours=age_hours,
                    window_hours=project["curated_window_hours"],
                    topic_vec=topic_vec,
                    topic_fit=float(r["topic_score"]) if item_fit else None,
                    metas=list(r["metas"] or []),
                    content_length=int(r["content_length"]),
                )
            else:
                feats = scoring.compute_features(
                    centroid=centroid,
                    source_count=r["source_count"],
                    authority=float(r["authority"]),
                    age_hours=age_hours,
                    recent_items=r["recent"],
                    window_hours=project["window_hours"],
                    topic_vec=topic_vec,
                    topic_fit=float(r["topic_score"]) if item_fit else None,
                )
                row_neutral = frozenset()
            if not item_fit:
                # оценки по материалам ещё нет: близость к теме считается по центроиду или остаётся нейтральной
                if r["title_centroid"] is None and topic_vec is not None:
                    feats["topic_fit"] = 0.5
                row_neutral |= neutral if r["title_centroid"] is not None else neutral | frozenset({"topic_fit"})
            if curated:
                # Веса из настроек проекта описывают новостные признаки; у подборочного контента свой набор.
                score, parts = scoring.nws(feats, {}, row_neutral, defaults=scoring.CURATED_WEIGHTS)
            else:
                score, parts = scoring.nws(feats, project["weights"], row_neutral)
            await conn.execute("UPDATE clusters SET score = %s, score_breakdown = %s WHERE id = %s", (score, Jsonb(parts), r["id"]))
    return len(rows)


# Вид сюжета для контент-плана: новостной сюжет — news, подборочный — вид главного материала (видео важнее статьи,
# как и при выборе формата поста).
CLUSTER_KIND_SQL = (
    "CASE WHEN c.mode = 'news' THEN 'news' ELSE COALESCE((SELECT i.kind FROM items i WHERE i.cluster_id = c.id AND i.status = 'clustered' "
    "ORDER BY array_position(ARRAY['video','article','post'], i.kind), i.id LIMIT 1), 'article') END"
)
CONTENT_KINDS = ("news", "video", "article", "post")
# Сколько кандидатов смотрит оценка интересности за один проход: сильный сюжет не должен теряться
# за первой десяткой по близости к теме. Новых оценок (вызовов модели) за проход — interest.MAX_RATINGS_PER_RUN.
RATING_POOL = 60
# Источники, из которых недавно уже сделан пост (черновик в работе, на проверке или утверждён).
_RECENT_SOURCES_SQL = (
    "SELECT i2.source_id FROM drafts d JOIN items i2 ON i2.cluster_id = ANY(d.cluster_ids) "
    "WHERE d.project_id = c.project_id AND d.status IN ('generating','pending_review','approved') "
    "AND d.created_at > now() - make_interval(hours => %s) AND i2.source_id IS NOT NULL"
)


async def select_clusters(project: dict, limit: int, kinds: list[str] | None = None, *, for_rating: bool = False) -> list[dict]:
    """Кандидаты на публикацию: открытые новостные сюжеты с достаточным числом материалов, уже опубликованные,
    которые заметно выросли (для поста-обновления), и открытые curated-материалы — им второй источник не нужен.
    Новостной сюжет из меньшего числа материалов проходит, если модель оценила его не ниже single_min_interest;
    for_rating берёт такие сюжеты и без оценки — это пул для оценки интересности.
    kinds ограничивает вид материала (слот контент-плана «только видео»), а source_cooldown_hours проекта
    отсекает сюжеты, все источники которых уже дали пост за последние часы."""
    kinds = [k for k in (kinds or []) if k in CONTENT_KINDS]
    cooldown = int(project.get("source_cooldown_hours") or 0)
    single = project.get("single_min_interest") if for_rating or interest_mod.thresholds_allowed(project) else None
    return await db.fetchall(
        f"SELECT c.id, c.title, c.score, c.item_count, c.source_count, c.state, c.mode, c.interest, {CLUSTER_KIND_SQL} AS kind, "
        "ARRAY(SELECT DISTINCT i.source_id FROM items i WHERE i.cluster_id = c.id AND i.status IN ('clustered', 'duplicate') "
        "AND i.source_id IS NOT NULL) AS source_ids FROM clusters c "
        f"WHERE c.project_id = %s AND c.score IS NOT NULL AND c.last_seen >= now() - {MODE_WINDOW_SQL} AND ("
        "  (c.mode = 'curated' AND c.state = 'open') OR "
        "  (c.mode = 'news' AND c.state = 'open' AND (c.item_count >= %s "
        "   OR (%s::real IS NOT NULL AND (%s OR c.interest >= %s)))) OR "
        "  (c.mode = 'news' AND c.state = 'published' AND c.item_count >= COALESCE(c.item_count_at_publish, 0) * 1.5 "
        "   AND c.item_count - COALESCE(c.item_count_at_publish, 0) >= 3)"
        ") AND (%s <= 0 OR COALESCE((c.score_breakdown->'topic_fit'->>'neutral')::boolean, false) "
        "OR COALESCE((c.score_breakdown->'topic_fit'->>'value')::float, 0.5) >= %s) "
        f"AND (cardinality(%s::text[]) = 0 OR {CLUSTER_KIND_SQL} = ANY(%s::text[])) "
        "AND (%s <= 0 OR EXISTS (SELECT 1 FROM items i WHERE i.cluster_id = c.id AND i.status IN ('clustered', 'duplicate') "
        f"AND (i.source_id IS NULL OR i.source_id NOT IN ({_RECENT_SOURCES_SQL})))) "
        "ORDER BY COALESCE((c.score_breakdown->'topic_fit'->>'value')::float, 0.5) DESC, c.score DESC, c.id LIMIT %s",
        (project["id"], *_windows(project), project["min_items"], single, for_rating, single,
         project["topic_threshold"], project["topic_threshold"], kinds, kinds, cooldown, cooldown, limit),
    )


async def instant_remaining(project: dict) -> int:
    """Сколько постов по порогу интересности ещё можно выпустить за последние 24 часа; 0 — порог выключен или лимит исчерпан."""
    if project.get("instant_interest") is None or not interest_mod.thresholds_allowed(project):
        return 0
    row = await db.fetchone(
        "SELECT count(*) AS n FROM drafts WHERE project_id = %s AND instant AND status <> 'failed' "
        "AND created_at > now() - interval '24 hours'",
        (project["id"],),
    )
    return max(0, int(project["instant_daily_limit"]) - row["n"])


async def queue_instant(project: dict) -> list[int]:
    """Ставит в очередь немедленную публикацию сюжетов, которые модель уже оценила не ниже порога.
    Посты-обновления опубликованных сюжетов сюда не попадают: они ждут слота, как и раньше."""
    remaining = await instant_remaining(project)
    if not remaining:
        return []
    threshold = float(project["instant_interest"])
    hot = [c for c in await select_clusters(project, RATING_POOL) if c["state"] == "open" and (c["interest"] or 0) >= threshold]
    hot.sort(key=lambda c: -c["interest"])
    if project.get("source_cooldown_hours"):
        hot = diversify(hot)
    ids = [c["id"] for c in hot[:remaining]]
    if ids:
        await jobs.enqueue("generate", {"project_id": project["id"], "kind": "post", "cluster_ids": ids, "instant": True},
                           dedupe_key=f"instant:{project['id']}")
    return ids


def diversify(candidates: list[dict]) -> list[dict]:
    """Из уже упорядоченных кандидатов оставляет по одному на источник: при кулдауне два поста из одного
    YouTube-канала за один запуск расписания — то же, что и подряд."""
    used: set[int] = set()
    out = []
    for c in candidates:
        sources = set(c.get("source_ids") or [])
        if sources and sources <= used:
            continue
        used |= sources
        out.append(c)
    return out


async def clear_clusters(project_id: int) -> tuple[int, int]:
    """Удаляет сюжеты без публикаций и черновиков, оставляя связанные материалы вне повторной обработки."""
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                "SELECT c.id FROM clusters c WHERE c.project_id = %s AND c.state <> 'published' AND c.published_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE c.id = ANY(d.cluster_ids)) FOR UPDATE",
                (project_id,),
            )
            cluster_ids = [row["id"] for row in await cur.fetchall()]
            if not cluster_ids:
                return 0, 0
            cur = await conn.execute(
                "UPDATE items SET status = 'ignored', cluster_id = NULL, dup_of = NULL, "
                "embedding = NULL, title_embedding = NULL "
                "WHERE cluster_id = ANY(%s) RETURNING id",
                (cluster_ids,),
            )
            ignored_items = len(await cur.fetchall())
            await conn.execute("DELETE FROM clusters WHERE id = ANY(%s)", (cluster_ids,))
    return len(cluster_ids), ignored_items


async def process_project(project_id: int) -> dict:
    project = await get_project(project_id)
    if not project or not project["active"]:
        return {}
    t0 = time.monotonic()
    stats: dict = {}
    async with db.advisory_lock(db.AdvisoryLock.PROJECT_PIPELINE, project_id) as got:
        if not got:
            raise jobs.Retry(5)
        try:
            provider = await refresh_provider()
            if await ensure_embedding_space(project, provider):
                project = await get_project(project_id)
            await ensure_topic_embedding(project, provider)
            await set_pipeline_progress(project_id, "dedup")
            dedup_stats = await deduplicate_new(project)
            embedded = await embed_new(project, provider)
            await set_pipeline_progress(project_id, "clustering")
            stats = await cluster_new(project, provider=provider)
            stats["lexical_duplicates"] = dedup_stats.get("duplicates", 0)
            stats["duplicates"] = stats.get("duplicates", 0) + stats["lexical_duplicates"]
            stats["embedded"] = embedded
            stats["merged"] = max(0, stats.get("clustered", 0) - stats.get("new_clusters", 0))
            await set_pipeline_progress(project_id, "scoring")
            stats["scored"] = await refresh_clusters(project)
            # Оценка интересности сюжетов (после скоринга); самые интересные публикуются сразу.
            if interest_mod.enabled(provider, project):
                if interest_mod.local_enabled(project):
                    all_open = await db.fetchall(
                        f"SELECT c.id FROM clusters c WHERE c.project_id = %s AND c.state = 'open' "
                        f"AND c.last_seen >= now() - {MODE_WINDOW_SQL} ORDER BY c.id DESC",
                        (project_id, *_windows(project)),
                    )
                    if all_open:
                        await interest_mod.rank_by_interest(project, provider, all_open, limit=len(all_open))
                candidates = await select_clusters(project, RATING_POOL, for_rating=True)
                if candidates:
                    await interest_mod.rank_by_interest(project, provider, candidates, limit=len(candidates))
                    await queue_instant(project)
            # Автогенерация topic_aspects через LLM отключена: подтемы разбираются из поля topic локально.
        finally:
            await set_pipeline_progress(
                project_id,
                "idle",
                last_run={
                    "embedded": stats.get("embedded", 0),
                    "clustered": stats.get("clustered", 0),
                    "new_clusters": stats.get("new_clusters", 0),
                    "merged": stats.get("merged", 0),
                    "duplicates": stats.get("duplicates", 0),
                    "scored": stats.get("scored", 0),
                    "duration_sec": round(time.monotonic() - t0, 1),
                    "finished_at": utcnow().isoformat(),
                },
            )
    log.info("project %s processed: %s", project_id, stats)
    await events.notify("pipeline", project_id=project_id, stage="processed", **stats)
    if provider.name != "stub" and await needs_topic_backfill(project_id, bool(project_topic_aspects(project))):
        await schedule_topic_backfill(project_id)
    return stats


async def recluster_open(project_id: int) -> dict:
    """Пересобирает открытые сюжеты без черновиков с текущим порогом и правилами кластеризации."""
    async with db.advisory_lock(db.AdvisoryLock.PROJECT_PIPELINE, project_id) as got:
        if not got:
            raise jobs.Retry(5)
        await set_pipeline_progress(project_id, "clustering")
        async with db.pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "SELECT c.id FROM clusters c WHERE c.project_id = %s AND c.state = 'open' AND c.published_at IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE c.id = ANY(d.cluster_ids)) FOR UPDATE",
                    (project_id,),
                )
                cluster_ids = [int(row["id"]) for row in await cur.fetchall()]
                reset_items = 0
                if cluster_ids:
                    cur = await conn.execute(
                        "UPDATE items SET status = CASE WHEN embedding IS NOT NULL THEN 'embedded' ELSE 'new' END, "
                        "cluster_id = NULL, dup_of = NULL "
                        "WHERE cluster_id = ANY(%s) AND status IN ('clustered', 'duplicate') RETURNING id",
                        (cluster_ids,),
                    )
                    reset_items = len(await cur.fetchall())
                    await conn.execute("DELETE FROM clusters WHERE id = ANY(%s)", (cluster_ids,))
    stats = await process_project(project_id)
    return {"reset_clusters": len(cluster_ids), "reset_items": reset_items, **stats}


@jobs.handler("recluster_project")
async def recluster_project_job(payload: dict) -> None:
    await recluster_open(int(payload["project_id"]))


@jobs.handler("process_project")
async def process_project_job(payload: dict) -> None:
    project_id = int(payload["project_id"])
    pending_rows = await db.fetchall(
        "SELECT DISTINCT ON (i.source_id) i.source_id, i.article_content_status, i.article_content_started_at "
        f"FROM items i JOIN sources s ON s.id = i.source_id WHERE i.project_id = %s AND {NEEDS_CONTENT_SQL} "
        "AND i.status = 'new' AND i.article_content_status IN ('pending','running') "
        "ORDER BY i.source_id, i.published_at DESC",
        (project_id,),
    )
    if pending_rows and jobs.current_age_seconds() < 900:
        any_running = False
        for pending in pending_rows:
            source_id = int(pending["source_id"])
            if pending["article_content_status"] == "running":
                age = (utcnow() - pending["article_content_started_at"]).total_seconds() if pending["article_content_started_at"] else 0
                if age < 600:
                    any_running = True
                    continue
                await db.execute(
                    "UPDATE items SET article_content_status = 'pending', article_content_started_at = NULL "
                    "WHERE source_id = %s AND status = 'new' AND article_content_status = 'running' "
                    "AND article_content_started_at < now() - interval '10 minutes'",
                    (source_id,),
                )
            active = await db.fetchone(
                "SELECT 1 FROM jobs WHERE kind = 'enrich_articles' AND status IN ('queued','running') "
                "AND payload->>'source_id' = %s LIMIT 1",
                (str(source_id),),
            )
            if not active:
                await jobs.enqueue(
                    "enrich_articles",
                    {"source_id": source_id, "project_id": project_id},
                    dedupe_key=f"enrich:{project_id}:{source_id}",
                )
        raise jobs.Retry(5 if any_running else 3)
    await process_project(project_id)
