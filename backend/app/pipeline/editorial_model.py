"""Локальная редакционная модель Pulse: сбор решений редактора и обучение модели вкуса.

Источники сигналов:
- editor_approved: одобренные редактором черновики (publications со статусом 'sent', approved_by IS NOT NULL).
- editor_rejected: отклонённые редактором черновики (drafts со статусом 'rejected').
- auto_published (опционально, только при явном флаге include_auto_published=True): малый вес 0.35.

Двухэтапная схема (Fisher LDA + Platt calibration + kNN contrast) удалена в пользу лёгкой
логистической регрессии на L2-нормированных эмбеддингах заголовков (модуль taste_model).
"""
from datetime import datetime, timedelta, timezone
import logging
import os
import re

import numpy as np
from psycopg.types.json import Jsonb

from .. import db, events, jobs
from ..providers import get_provider
from . import stats
from .interest import thresholds_allowed  # noqa: F401
from .taste_model import (  # noqa: F401
    average_precision,
    bootstrap_metrics,
    roc_auc,
    serialized_state_size,
)

log = logging.getLogger("pulse.editorial")

FEATURE_NAMES = ("taste", "contrast_margin")
FEATURE_LABELS = {
    "taste": "вкус эталона",
    "contrast_margin": "контраст примеров",
}
SOURCE_PRIORITY = {
    "stream_unlabeled": 0,
    "auto_published": 1,
    "reference_weak": 1,
    "reference_ad": 1,
    "reference_channel": 1,
    "editor_rejected": 2,
    "editor_approved": 2,
}
DEFAULT_DUP_SIM = 0.80
DEFAULT_MATCH_SIM = 0.80
DEFAULT_NEG_MARGIN = 0.03
MAX_STATE_BYTES = 20_000
EMBED_BATCH = 64
MIN_CLASS_EXAMPLES = 15

_URL = re.compile(r"https?://\S+|www\.\S+|t\.me/\S+", re.I)
_MARKUP = re.compile(r"[*_~`#\[\]<>()]")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0000FE0F\U0000200D]+")
_AD = re.compile(r"erid|#реклама|#партнерский|#партнёрский|t\.me/\+|бот\s+в\s+закрепе|промокод", re.I)
_SCALE = re.compile(r"\b(?:рекорд\w*|перв(?:ый|ого|ому)|#1|бенчмарк\w*|benchmark\w*)\b|\d+(?:[.,]\d+)?\s*(?:%|млн|млрд|тыс\.?|[kmb]\b|ГБ|ТБ|GB|TB|ГГц|GHz)", re.I)
_SELF_PROMO = re.compile(r"\b(?:мой|моя|моё|наш|наша|наше)\s+(?:репозитори\w*|сервис\w*|курс\w*|канал\w*)|\b(?:my|our)\s+(?:repo\w*|service|course|channel)\b", re.I)


def _unit(vec) -> np.ndarray | None:
    if vec is None:
        return None
    a = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(a))
    return a / norm if norm > 0 else None


def _normalize_rows(vectors) -> np.ndarray:
    x = np.asarray(vectors, dtype=np.float32)
    if x.ndim == 1:
        x = x.reshape(1, -1)
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)


def extract_hook_text(text: str) -> str:
    """Извлекает очищенную первую строку (хук) заголовка длиной до 140 символов."""
    first = next((line.strip() for line in (text or "").splitlines() if line.strip()), "")
    first = _EMOJI.sub("", _MARKUP.sub("", _URL.sub("", first)))
    first = re.sub(r"\s+", " ", first).strip(" ,:;—–-|")
    if len(first) <= 140:
        return first
    cut = first[:140].rsplit(" ", 1)[0]
    return cut.rstrip(" ,:;—–-") + "…"


def is_ad(text: str) -> bool:
    """Определяет рекламный текст по регулярному выражению."""
    return bool(_AD.search(text or ""))


def anchor_features(text: str) -> tuple[float, float]:
    """Возвращает эвристические признаки масштаба и самопродвижения."""
    scale = min(1.0, len(_SCALE.findall(text or "")) / 2)
    promo = 1.0 if _SELF_PROMO.search(text or "") else 0.0
    return scale, promo


def _compact_state(state: dict) -> dict:
    from .taste_model import _compact_state as cs
    return cs(state)


def _extract_topic_fit(score_breakdown) -> float | None:
    if not isinstance(score_breakdown, dict):
        return None
    tf = score_breakdown.get("topic_fit")
    if isinstance(tf, dict) and tf.get("value") is not None:
        try:
            return float(tf["value"])
        except (TypeError, ValueError):
            return None
    return None


async def _cluster_vectors(cluster_ids: list[int], *, embed_titles: bool = True) -> dict[int, dict]:
    if not cluster_ids:
        return {}
    clusters = await db.fetchall(
        "SELECT c.id, c.project_id, c.title, c.centroid, c.source_count, c.item_count, c.last_seen, c.interest, "
        "c.score_breakdown, "
        "(SELECT i.source_id FROM items i WHERE i.cluster_id = c.id ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1) AS source_id, "
        "EXISTS (SELECT 1 FROM items i WHERE i.cluster_id = c.id AND i.status = 'ignored') AS has_ignored "
        "FROM clusters c WHERE c.id = ANY(%s)",
        (list(set(cluster_ids)),),
    )
    items = await db.fetchall(
        "SELECT cluster_id, title_embedding FROM items WHERE cluster_id = ANY(%s) AND status = 'clustered' "
        "AND title_embedding IS NOT NULL ORDER BY cluster_id, published_at DESC, id DESC",
        (list({r["id"] for r in clusters}),),
    )
    grouped: dict[int, list] = {r["id"]: [] for r in clusters}
    for item in items:
        if len(grouped[item["cluster_id"]]) < 8:
            grouped[item["cluster_id"]].append(item["title_embedding"])
    out = {}
    missing_rows = []
    for row in clusters:
        vectors = [_unit(v) for v in grouped[row["id"]]]
        vectors = [v for v in vectors if v is not None]
        topic_fit = _extract_topic_fit(row.get("score_breakdown"))
        if vectors:
            out[row["id"]] = {**row, "topic_fit": topic_fit, "vector": _unit(np.mean(vectors, axis=0)), "vector_source": "title"}
        else:
            out[row["id"]] = {**row, "topic_fit": topic_fit, "vector": None, "vector_source": "missing"}
            if embed_titles and not row["has_ignored"] and extract_hook_text(row.get("title") or ""):
                missing_rows.append(row)
    if missing_rows:
        provider = get_provider()
        for start in range(0, len(missing_rows), EMBED_BATCH):
            batch = missing_rows[start:start + EMBED_BATCH]
            try:
                embedded = await provider.embed([r["title"] for r in batch], project_id=batch[0]["project_id"])
            except Exception as e:
                log.info("cluster title embedding failed: %s", e)
                continue
            for row, vec in zip(batch, embedded):
                unit = _unit(vec)
                if unit is not None:
                    out[row["id"]]["vector"] = unit
                    out[row["id"]]["vector_source"] = "title"
    return out


async def cluster_vector(cluster_id: int) -> np.ndarray | None:
    row = (await _cluster_vectors([cluster_id])).get(cluster_id)
    return row["vector"] if row else None


async def _upsert_example(project_id: int, example: dict, vector=None) -> None:
    await db.execute(
        "INSERT INTO editorial_examples(project_id, label, source_kind, hook_text, hook_embedding, sample_weight, cluster_id, external_url, meta) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (project_id, md5(hook_text)) DO UPDATE SET "
        "label = EXCLUDED.label, hook_embedding = EXCLUDED.hook_embedding, sample_weight = EXCLUDED.sample_weight, "
        "cluster_id = EXCLUDED.cluster_id, external_url = EXCLUDED.external_url, meta = EXCLUDED.meta, source_kind = EXCLUDED.source_kind "
        "WHERE (COALESCE(editorial_examples.meta->>'manual_label', '') <> 'true' "
        "OR COALESCE(EXCLUDED.meta->>'manual_label', '') = 'true') "
        "AND CASE editorial_examples.source_kind "
        "WHEN 'editor_approved' THEN 2 WHEN 'editor_rejected' THEN 2 WHEN 'stream_unlabeled' THEN 0 ELSE 1 END <= %s",
        (project_id, example["label"], example["source_kind"], example["hook_text"], vector,
         example.get("sample_weight", 1.0), example.get("cluster_id"), example.get("external_url"),
         Jsonb(example.get("meta") or {}), SOURCE_PRIORITY[example["source_kind"]]),
    )


def include_auto_published_enabled() -> bool:
    """Возвращает True, если автопубликации явно включены в обучающую выборку модели вкуса."""
    return os.getenv("EDITORIAL_INCLUDE_AUTO_PUBLISHED", "").lower() in {"1", "true", "yes"}


async def sync_examples(project_id: int, *, include_auto_published: bool | None = None) -> dict:
    """Синхронизирует обучающие примеры решений редактора из drafts и publications."""
    project = await db.fetchone("SELECT * FROM projects WHERE id = %s", (project_id,))
    if not project:
        return {"editor": 0, "auto_published": 0, "reference": 0, "stream": 0}
    if include_auto_published is None:
        include_auto_published = include_auto_published_enabled()

    # Удаляем устаревшие решения редактора, которых больше нет в черновиках или исключённых сюжетах
    await db.execute(
        "DELETE FROM editorial_examples e WHERE e.project_id = %s "
        "AND e.source_kind IN ('editor_approved', 'editor_rejected') "
        "AND COALESCE(e.meta->>'manual_label', '') <> 'true' "
        "AND NOT (COALESCE(e.meta->>'preserved', '') = 'true' "
        "         AND (e.cluster_id IS NULL OR NOT EXISTS (SELECT 1 FROM clusters c WHERE c.id = e.cluster_id AND c.state = 'open'))) "
        "AND NOT ("
        "  (e.source_kind = 'editor_rejected' AND COALESCE(e.meta->>'source_action', '') = 'cluster_excluded' AND EXISTS ("
        "    SELECT 1 FROM clusters c WHERE c.id = e.cluster_id AND c.state = 'excluded' "
        "    AND NOT EXISTS (SELECT 1 FROM items i WHERE i.cluster_id = c.id AND i.status = 'ignored')"
        "  )) OR EXISTS ("
        "    SELECT 1 FROM drafts d WHERE d.id = NULLIF(e.meta->>'draft_id', '')::bigint "
        "    AND d.project_id = e.project_id AND NOT d.instant AND ("
        "      (e.source_kind = 'editor_rejected' AND d.status = 'rejected') OR "
        "      (e.source_kind = 'editor_approved' AND d.status = 'approved' AND d.approved_by IS NOT NULL)"
        "    )"
        "  )"
        ")",
        (project_id,),
    )

    rejected = await db.fetchall(
        "SELECT id, cluster_ids, COALESCE(updated_at, created_at) AS decided_at, created_at FROM drafts "
        "WHERE project_id = %s AND status = 'rejected' AND NOT instant AND cardinality(cluster_ids) > 0",
        (project_id,),
    )
    approved = await db.fetchall(
        "SELECT d.id, d.cluster_ids, COALESCE(MAX(p.sent_at), d.updated_at, d.created_at) AS decided_at, d.created_at "
        "FROM drafts d LEFT JOIN publications p ON p.draft_id = d.id AND p.status = 'sent' "
        "WHERE d.project_id = %s AND d.status = 'approved' AND d.approved_by IS NOT NULL AND NOT d.instant "
        "AND cardinality(d.cluster_ids) > 0 GROUP BY d.id, d.cluster_ids, d.updated_at, d.created_at",
        (project_id,),
    )
    excluded_clusters = await db.fetchall(
        "SELECT c.id AS cluster_id, COALESCE(c.last_seen, c.first_seen) AS decided_at "
        "FROM clusters c WHERE c.project_id = %s AND c.state = 'excluded' "
        "AND NOT EXISTS (SELECT 1 FROM items i WHERE i.cluster_id = c.id AND i.status = 'ignored')",
        (project_id,),
    )
    relatives = {p["draft_id"]: p["relative"] for p in await stats.settled_posts(project_id)}
    manual_rows = await db.fetchall(
        "SELECT cluster_id, label FROM editorial_examples WHERE project_id = %s "
        "AND COALESCE(meta->>'manual_label', '') = 'true' AND cluster_id IS NOT NULL",
        (project_id,),
    )
    manual_cids = {int(r["cluster_id"]) for r in manual_rows}
    manual_pos_count = sum(1 for r in manual_rows if int(r.get("label") or 0) == 1)
    if manual_cids:
        await db.execute(
            "DELETE FROM editorial_examples WHERE project_id = %s "
            "AND source_kind IN ('editor_approved', 'editor_rejected') "
            "AND COALESCE(meta->>'manual_label', '') <> 'true' "
            "AND cluster_id = ANY(%s)",
            (project_id, list(manual_cids)),
        )

    rejected_times = [
        r.get("decided_at") or r.get("created_at")
        for r in rejected
        if (r.get("decided_at") or r.get("created_at")) is not None
    ]
    if rejected_times:
        cutoff = min(rejected_times) - timedelta(days=1)
        kept_approved = [
            r for r in approved
            if (r.get("decided_at") or r.get("created_at")) is None
            or (r.get("decided_at") or r.get("created_at")) >= cutoff
        ]
        if len(kept_approved) >= MIN_CLASS_EXAMPLES or (
            kept_approved and len(kept_approved) + manual_pos_count >= MIN_CLASS_EXAMPLES
        ):
            approved = kept_approved

    decisions_raw = [("editor_rejected", row, 3.0) for row in rejected if row["cluster_ids"][0] not in manual_cids]
    decisions_raw += [
        (
            "editor_rejected",
            {
                "id": -int(c["cluster_id"]),
                "cluster_ids": [c["cluster_id"]],
                "decided_at": c["decided_at"],
                "created_at": c["decided_at"],
                "source_action": "cluster_excluded",
            },
            2.5,
        )
        for c in excluded_clusters if int(c["cluster_id"]) not in manual_cids
    ]
    decisions_raw += [
        ("editor_approved", row, 3.0 * min(1.5, max(0.5, relatives.get(row["id"], 1.0))))
        for row in approved if row["cluster_ids"][0] not in manual_cids
    ]
    by_cid: dict[int, tuple[str, dict, float]] = {}
    min_dt = datetime.min.replace(tzinfo=timezone.utc)
    for kind, row, weight in decisions_raw:
        cid = int(row["cluster_ids"][0])
        prev = by_cid.get(cid)
        if prev is None:
            by_cid[cid] = (kind, row, weight)
            continue
        prev_ts = prev[1].get("decided_at") or prev[1].get("created_at") or min_dt
        cur_ts = row.get("decided_at") or row.get("created_at") or min_dt
        if (cur_ts, int(row["id"])) > (prev_ts, int(prev[1]["id"])):
            by_cid[cid] = (kind, row, weight)
    decisions = list(by_cid.values())

    kept_draft_ids = [int(row["id"]) for _, row, _ in decisions if int(row["id"]) > 0]
    kept_excluded_cids = [int(row["cluster_ids"][0]) for _, row, _ in decisions if int(row["id"]) < 0]
    await db.execute(
        "DELETE FROM editorial_examples WHERE project_id = %s "
        "AND source_kind IN ('editor_approved', 'editor_rejected') "
        "AND COALESCE(meta->>'manual_label', '') <> 'true' "
        "AND NOT (COALESCE(meta->>'preserved', '') = 'true' "
        "         AND (cluster_id IS NULL OR NOT EXISTS (SELECT 1 FROM clusters c WHERE c.id = cluster_id AND c.state = 'open'))) "
        "AND NOT (NULLIF(meta->>'draft_id', '') IS NOT NULL AND NULLIF(meta->>'draft_id', '')::bigint = ANY(%s)) "
        "AND NOT (COALESCE(meta->>'source_action', '') = 'cluster_excluded' AND cluster_id = ANY(%s))",
        (project_id, kept_draft_ids, kept_excluded_cids),
    )

    vectors_by_cluster = await _cluster_vectors([row["cluster_ids"][0] for _, row, _ in decisions], embed_titles=True)
    editor_count = 0
    for kind, row, weight in decisions:
        cid = row["cluster_ids"][0]
        cluster = vectors_by_cluster.get(cid)
        if not cluster or cluster.get("has_ignored"):
            continue
        hook = extract_hook_text(cluster["title"])
        if not hook:
            continue
        vec = cluster["vector"] if cluster.get("vector_source") == "title" else None
        meta: dict = {"vector_source": "title" if vec is not None else "missing"}
        if int(row["id"]) > 0:
            meta["draft_id"] = int(row["id"])
        else:
            meta["source_action"] = row.get("source_action") or "cluster_excluded"
        if cluster.get("source_id") is not None:
            meta["source_id"] = int(cluster["source_id"])
        if cluster.get("topic_fit") is not None:
            meta["topic_fit"] = round(float(cluster["topic_fit"]), 4)
        decided = row.get("decided_at") or row.get("created_at")
        if decided is not None:
            meta["decided_at"] = decided.isoformat()
            meta["published_at"] = decided.isoformat()
        if vec is None:
            meta["excluded"] = True
        await db.execute(
            "DELETE FROM editorial_examples WHERE project_id = %s "
            "AND cluster_id = %s AND COALESCE(meta->>'manual_label', '') <> 'true' "
            "AND source_kind IN ('editor_approved', 'editor_rejected') "
            "AND md5(hook_text) <> md5(%s)",
            (project_id, cid, hook),
        )
        example = {"label": int(kind == "editor_approved"), "source_kind": kind, "hook_text": hook,
                   "sample_weight": weight, "cluster_id": cid, "meta": meta}
        await _upsert_example(project_id, example, vec)
        if vec is not None:
            editor_count += 1

    await db.execute(
        "UPDATE editorial_examples e SET meta = jsonb_set(COALESCE(e.meta, '{}'::jsonb), '{decided_at}', "
        "to_jsonb(COALESCE((SELECT COALESCE(MAX(p.sent_at), d.updated_at, d.created_at) FROM drafts d "
        "LEFT JOIN publications p ON p.draft_id = d.id AND p.status = 'sent' "
        "WHERE d.id = NULLIF(e.meta->>'draft_id', '')::bigint GROUP BY d.id, d.updated_at, d.created_at), "
        "NULLIF(e.meta->>'published_at', '')::timestamptz, e.created_at)::text)) "
        "WHERE e.project_id = %s AND e.source_kind IN ('editor_approved', 'editor_rejected') "
        "AND NULLIF(e.meta->>'draft_id', '') IS NOT NULL "
        "AND COALESCE(e.meta->>'decided_at', '') = ''",
        (project_id,),
    )

    auto_count = 0
    if include_auto_published:
        auto_rows = await db.fetchall(
            "SELECT DISTINCT d.id, d.cluster_ids, d.created_at FROM drafts d JOIN publications p ON p.draft_id = d.id "
            "WHERE d.project_id = %s AND p.status = 'sent' AND d.approved_by IS NULL AND NOT d.instant "
            "AND cardinality(d.cluster_ids) > 0", (project_id,),
        )
        auto_clusters = await _cluster_vectors([r["cluster_ids"][0] for r in auto_rows], embed_titles=True)
        for row in auto_rows:
            cid = row["cluster_ids"][0]
            cluster = auto_clusters.get(cid)
            if not cluster or cluster["vector"] is None or cluster.get("vector_source") != "title":
                continue
            hook = extract_hook_text(cluster["title"])
            if not hook:
                continue
            meta = {"draft_id": row["id"], "vector_source": "title", "imitation_warning": "llm_auto_published"}
            if row.get("created_at") is not None:
                meta["published_at"] = row["created_at"].isoformat()
            await _upsert_example(
                project_id,
                {"label": 1, "source_kind": "auto_published", "hook_text": hook,
                 "sample_weight": 0.35, "cluster_id": cid, "meta": meta},
                cluster["vector"],
            )
            auto_count += 1
    else:
        await db.execute(
            "DELETE FROM editorial_examples WHERE project_id = %s AND source_kind = 'auto_published'", (project_id,),
        )

    # Неразмеченный PU-поток удалён в рамках упрощения
    await db.execute(
        "DELETE FROM editorial_examples WHERE project_id = %s AND source_kind = 'stream_unlabeled'", (project_id,),
    )
    return {"reference": 0, "editor": editor_count, "stream": 0, "auto_published": auto_count}


async def evaluate_interest_local(project: dict, cluster_ids: list[int]) -> dict[int, tuple[float, str]]:
    """Локальная оценка кандидатов через модель вкуса taste_model (0..10)."""
    if not cluster_ids:
        return {}
    from . import taste_model

    taste_scores = await taste_model.score_candidates_taste(project, cluster_ids)
    out = {}
    for cid in cluster_ids:
        if cid in taste_scores:
            score = round(float(taste_scores[cid]), 3)
            out[cid] = (score, f"Оценка модели вкуса: {score:.1f}/10")
        else:
            out[cid] = (5.0, "Модель вкуса ещё не обучена: балл 5.0")
    return out


async def train_project(project_id: int) -> dict:
    """Обучает модель вкуса проекта и сохраняет её состояние."""
    from . import taste_model

    return await taste_model.train_taste_project(project_id)


async def schedule_training(project_id: int, *, delay_seconds: float = 0.0, force: bool = False) -> None:
    """Ставит задачу обучения модели в очередь фоновых задач."""
    payload: dict = {"project_id": project_id}
    if force:
        payload["force"] = True
    dedupe_key = f"editorial:{project_id}"
    await jobs.enqueue("train_editorial_model", payload, dedupe_key=dedupe_key, delay_seconds=delay_seconds)
    if force:
        await db.execute(
            "UPDATE jobs SET payload = payload || '{\"force\": true}'::jsonb, run_at = LEAST(run_at, now()) "
            "WHERE dedupe_key = %s AND status = 'queued'",
            (dedupe_key,),
        )


async def live_editorial_summary(project_id: int) -> dict:
    """Возвращает живую сводку примеров (одобренные, отклонённые, исключённые сюжеты) без ожидания переобучения."""
    approved_rows = await db.fetchall(
        "SELECT d.cluster_ids[1] AS cluster_id, COALESCE(NULLIF(c.title, ''), NULLIF(d.title, ''), '') AS title, "
        "COALESCE(MAX(p.sent_at), d.updated_at, d.created_at) AS decided_at "
        "FROM drafts d "
        "LEFT JOIN clusters c ON c.id = d.cluster_ids[1] "
        "LEFT JOIN publications p ON p.draft_id = d.id AND p.status = 'sent' "
        "WHERE d.project_id = %s AND d.status = 'approved' AND d.approved_by IS NOT NULL AND NOT d.instant "
        "AND cardinality(d.cluster_ids) > 0 "
        "AND NOT EXISTS (SELECT 1 FROM items i WHERE i.cluster_id = d.cluster_ids[1] AND i.status = 'ignored') "
        "GROUP BY d.id, d.cluster_ids, c.title, d.title, d.updated_at, d.created_at",
        (project_id,),
    )
    rejected_rows = await db.fetchall(
        "SELECT d.cluster_ids[1] AS cluster_id, COALESCE(NULLIF(c.title, ''), NULLIF(d.title, ''), '') AS title, "
        "COALESCE(d.updated_at, d.created_at) AS decided_at "
        "FROM drafts d "
        "LEFT JOIN clusters c ON c.id = d.cluster_ids[1] "
        "WHERE d.project_id = %s AND d.status = 'rejected' AND NOT d.instant "
        "AND cardinality(d.cluster_ids) > 0 "
        "AND NOT EXISTS (SELECT 1 FROM items i WHERE i.cluster_id = d.cluster_ids[1] AND i.status = 'ignored')",
        (project_id,),
    )
    excluded_rows = await db.fetchall(
        "SELECT c.id AS cluster_id, c.title, COALESCE(c.last_seen, c.first_seen) AS decided_at "
        "FROM clusters c WHERE c.project_id = %s AND c.state = 'excluded' "
        "AND NOT EXISTS (SELECT 1 FROM items i WHERE i.cluster_id = c.id AND i.status = 'ignored')",
        (project_id,),
    )
    stored_rows = await db.fetchall(
        "SELECT cluster_id, label, hook_text, "
        "COALESCE(NULLIF(meta->>'decided_at', '')::timestamptz, created_at) AS decided_at, meta "
        "FROM editorial_examples WHERE project_id = %s "
        "AND source_kind IN ('editor_approved', 'editor_rejected') "
        "AND (COALESCE(meta->>'manual_label', '') = 'true' OR COALESCE(meta->>'preserved', '') = 'true') "
        "AND COALESCE(meta->>'excluded', '') <> 'true'",
        (project_id,),
    )
    auto_row = await db.fetchone(
        "SELECT count(*) AS n FROM drafts WHERE project_id = %s AND status = 'approved' AND approved_by IS NULL",
        (project_id,),
    )

    pos_by_key: dict[str, dict] = {}
    neg_by_key: dict[str, dict] = {}
    min_dt = datetime.min.replace(tzinfo=timezone.utc)

    def _put(bucket: dict[str, dict], cid: int | None, title: str, decided_at, kind: str) -> None:
        hook = extract_hook_text(title)
        if not hook:
            return
        key = f"cid:{cid}" if cid is not None else f"hook:{hook.casefold()}"
        ts = decided_at or min_dt
        prev = bucket.get(key)
        if prev is None or ts >= (prev.get("_ts") or min_dt):
            bucket[key] = {"cluster_id": cid, "title": hook, "decided_at": decided_at.isoformat() if decided_at else None, "kind": kind, "_ts": ts}

    for r in approved_rows:
        _put(pos_by_key, int(r["cluster_id"]), r.get("title") or "", r.get("decided_at"), "draft")
    for r in rejected_rows:
        _put(neg_by_key, int(r["cluster_id"]), r.get("title") or "", r.get("decided_at"), "draft")
    for r in excluded_rows:
        _put(neg_by_key, int(r["cluster_id"]), r.get("title") or "", r.get("decided_at"), "cluster")
    for r in stored_rows:
        cid = int(r["cluster_id"]) if r.get("cluster_id") is not None else None
        meta = r.get("meta") or {}
        kind = "manual" if str(meta.get("manual_label") or "").lower() == "true" else "draft"
        if int(r.get("label") or 0) == 1:
            _put(pos_by_key, cid, r.get("hook_text") or "", r.get("decided_at"), kind)
        else:
            _put(neg_by_key, cid, r.get("hook_text") or "", r.get("decided_at"), kind)

    for k in list(neg_by_key):
        if k in pos_by_key:
            neg_by_key.pop(k, None)

    pos_list = sorted(pos_by_key.values(), key=lambda x: x["_ts"], reverse=True)
    neg_list = sorted(neg_by_key.values(), key=lambda x: x["_ts"], reverse=True)
    for item in pos_list + neg_list:
        item.pop("_ts", None)

    return {
        "n_pos": len(pos_list),
        "n_neg": len(neg_list),
        "auto_approved_count": int(auto_row["n"]) if auto_row else 0,
        "recent_approved": pos_list[:5],
        "recent_rejected": neg_list[:5],
    }


async def register_editorial_action(project_id: int) -> None:
    """Регистрирует действие редактора (одобрение/отклонение/исключение) и инициирует дообучение с дебаунсом."""
    row = await db.fetchone(
        "UPDATE projects SET editorial_actions_since_train = editorial_actions_since_train + 1 WHERE id = %s "
        "RETURNING editorial_actions_since_train, editorial_model_state", (project_id,),
    )
    if row:
        state = row.get("editorial_model_state") or {}
        is_trained = state.get("stage", "untrained") == "trained"
        should_schedule = int(row["editorial_actions_since_train"] or 0) >= 5
        if not should_schedule and state.get("stage", "untrained") == "untrained":
            summary = await live_editorial_summary(project_id)
            should_schedule = summary["n_pos"] >= MIN_CLASS_EXAMPLES and summary["n_neg"] >= MIN_CLASS_EXAMPLES
        if should_schedule:
            active_job = await db.fetchone(
                "SELECT 1 FROM jobs WHERE kind = 'train_editorial_model' "
                "AND payload->>'project_id' = %s AND status IN ('queued', 'running') LIMIT 1",
                (str(project_id),),
            )
            if not active_job:
                await schedule_training(project_id, delay_seconds=60.0 if is_trained else 0.0)
                await db.execute("UPDATE projects SET editorial_actions_since_train = 0 WHERE id = %s", (project_id,))
    await events.notify("editorial", project_id=project_id)


@jobs.handler("train_editorial_model")
async def train_editorial_model(payload: dict) -> None:
    """Обработчик фоновой задачи обучения модели вкуса."""
    project_id = int(payload["project_id"])
    async with db.advisory_lock(db.AdvisoryLock.PROJECT_EDITORIAL_TRAIN, project_id) as got:
        if not got:
            raise jobs.Retry(5)
        await events.notify("editorial", project_id=project_id, status="running")
        try:
            prev_row = await db.fetchone(
                "SELECT editorial_model_state->>'version' AS version FROM projects WHERE id = %s",
                (project_id,),
            )
            prev_version = prev_row["version"] if prev_row else None
            await sync_examples(project_id)
            from . import taste_model

            state = await taste_model.train_taste_project(project_id, force=bool(payload.get("force")))
            if state.get("version") != prev_version:
                log.info("editorial taste model for project %s trained: %s (v%s)", project_id, state["stage"], state.get("version"))
                await jobs.enqueue("process_project", {"project_id": project_id}, dedupe_key=f"process:{project_id}")
            else:
                log.info("editorial taste model for project %s kept champion v%s", project_id, prev_version)
        except ValueError as e:
            log.info("editorial taste model for project %s not trained: %s", project_id, e)
        finally:
            await events.notify("editorial", project_id=project_id, status="done")
