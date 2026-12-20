"""Отложенная оценка локальной редакционной модели на numpy, без scikit-learn в рантайме.

  python backend/scripts/eval_editorial_model.py --synthetic --out docs/thesis_figures
  python backend/scripts/eval_editorial_model.py --final --data sample_data/labeling_project1_labeled.csv --backup-dump backups/pulse-2026-11-30_1258.sql.gz --out docs/thesis_figures
  python backend/scripts/eval_editorial_model.py --final --frozen-bundle docs/thesis_figures --out docs/thesis_figures

По умолчанию скрипт НЕ обращается к живой БД (чтобы исключить неявную зависимость от состояния БД).
Для подключения к БД требуется явный флаг --use-live-db.
"""
import argparse
import asyncio
import csv
import ctypes
from datetime import datetime, timedelta
import gzip
import hashlib
import io
import json
import os
import platform
import re
import subprocess
import sys
import time
import tracemalloc
from collections import defaultdict, deque
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.pipeline.editorial_model import FEATURE_LABELS, FEATURE_NAMES, anchor_features  # noqa: E402
from app.pipeline.taste_model import (  # noqa: E402
    average_precision,
    pr_auc_trapezoid,
    precision_at_k,
    prevalence_baseline,
    roc_auc,
    serialized_state_size,
)
from app.pipeline import interest, scoring, taste_model  # noqa: E402

BOOTSTRAP_ROUNDS = 1000
LATENCY_RUNS = 1000
CASE_NAMES = ("Gemini 4", "Canva", "Opera", "Qwen 4.8", "my-list", "ai-bro", "OpenClaw")
SOURCE_KINDS = {
    "reference_channel", "reference_ad", "reference_weak", "editor_approved", "editor_rejected",
    "stream_unlabeled", "auto_published",
}
METHOD_LABELS = {
    "proposed": "Предложенная модель",
    "logreg_stack_v2": "Локальная модель (logreg_stack_v2)",
    "taste_model": "Прежняя taste_model (перцентиль)",
    "hybrid": "Гибрид (LLM + перцентиль)",
    "llm": "LLM-судья (clusters.interest)",
    "nws": "NWS (clusters.score)",
    "topic": "Косинус с темой",
    "prevalence": "Базовый уровень (доля позитивов)",
    "anchor": "Без anchor",
    "knn": "Без kNN",
    "taste_only": "Только этап A",
}
COLORS = {
    "proposed": "#1B4F72",
    "logreg_stack_v2": "#1B4F72",
    "taste_model": "#009E73",
    "hybrid": "#D71921",
    "llm": "#E69F00",
    "nws": "#CC79A7",
    "topic": "#56B4E9",
    "prevalence": "#7F7F7F",
    "anchor": "#0072B2",
    "knn": "#D55E00",
    "taste_only": "#009E73",
}
DASHES = {
    "proposed": "-",
    "logreg_stack_v2": "-",
    "taste_model": "--",
    "hybrid": "-.",
    "llm": ":",
    "nws": "--",
    "topic": "-.",
    "prevalence": ":",
    "anchor": "--",
    "knn": "-.",
    "taste_only": ":",
}
FEATURE_RU_LABELS = {
    "z_lin": "Линейный скор (z_lin)",
    "top3_pos": "Сходство с 3 ближ. позитивами (top3_pos)",
    "knn_margin": "Контраст kNN: позитив − негатив (knn_margin)",
    "source_prior": "Априор источника (source_prior)",
    "topic_fit": "Близость к теме (topic_fit)",
    "log_sources": "Лог. числа источников (log_sources)",
    "ad_flag": "Флаг рекламы (ad_flag)",
}
DEMO_WARNING = "СИНТЕТИЧЕСКИЙ демо-прогон — не реальная оценка качества"


def _sha256_file(path: Path) -> str | None:
    if not path or not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _git_info() -> dict:
    root = Path(__file__).resolve().parents[2]
    out: dict = {"commit": None, "commit_short": None, "branch": None, "dirty": None}
    try:
        out["commit"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
        out["commit_short"] = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=root, text=True).strip()
        out["branch"] = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, text=True).strip()
        st = subprocess.check_output(["git", "status", "--porcelain"], cwd=root, text=True).strip()
        out["dirty"] = bool(st)
    except Exception:
        pass
    return out


def _hardware_env() -> dict:
    import sklearn

    cpu = platform.processor() or os.environ.get("PROCESSOR_IDENTIFIER") or platform.machine()
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpu": cpu,
        "cpu_count": os.cpu_count(),
        "numpy": np.__version__,
        "sklearn": sklearn.__version__,
    }


def _process_rss_mb() -> float | None:
    if sys.platform == "win32":
        try:
            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]
            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), ctypes.c_ulong]
            k32.K32GetProcessMemoryInfo.restype = ctypes.c_int
            handle = k32.GetCurrentProcess()
            if k32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return round(counters.WorkingSetSize / (1024 * 1024), 3)
        except Exception:
            return None
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(usage / 1024.0, 3)
    except Exception:
        return None


def _number(row: dict, key: str, default: float) -> float:
    raw = row.get(key)
    if raw is None or str(raw).strip() == "":
        return float(default)
    try:
        return float(str(raw).replace(",", "."))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Поле {key} должно быть числом: {raw!r}") from exc


def read_rows(path: str) -> list[dict]:
    raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8-sig")
    if path.lower().endswith(".csv"):
        sample = raw[:2048]
        dialect = csv.excel_tab if sample.count("\t") > sample.count(",") else csv.excel
        source = list(csv.DictReader(io.StringIO(raw), dialect=dialect))
    else:
        source = [json.loads(line) for line in raw.splitlines() if line.strip()]
    rows = []
    for number, row in enumerate(source, 1):
        if not str(row.get("title") or "").strip():
            raise ValueError(f"Строка {number}: пустой title")
        if str(row.get("label")) not in {"0", "1"}:
            raise ValueError(f"Строка {number}: label должен быть 0 или 1")
        default_kind = "editor_approved" if int(row["label"]) else "editor_rejected"
        kind = str(row.get("source_kind") or default_kind)
        if kind not in SOURCE_KINDS:
            raise ValueError(f"Строка {number}: неизвестный source_kind {kind!r}")
        cid_raw = row.get("cluster_id")
        cid = int(cid_raw) if str(cid_raw or "").strip().isdigit() else cid_raw
        pub_at = str(row.get("published_at") or row.get("created_at") or "").strip()
        sid_raw = row.get("source_id")
        sid = int(sid_raw) if str(sid_raw or "").strip().isdigit() else (None if sid_raw in {None, ""} else sid_raw)
        has_tf = row.get("topic_fit") not in {None, ""}
        rows.append({
            **row,
            "title": str(row["title"]).strip(),
            "label": int(row["label"]),
            "source_kind": kind,
            "hours_ago": _number(row, "hours_ago", 0),
            "source_count": max(0, int(_number(row, "source_count", 1))),
            "recent_items": max(0, int(_number(row, "recent_items", 0))),
            "topic_fit": min(1.0, max(0.0, _number(row, "topic_fit", 0.5))),
            "topic_fit_explicit": has_tf,
            "source_id": sid,
            "sample_weight": max(0.01, _number(row, "sample_weight", 1)),
            "created_at": str(row.get("created_at") or pub_at),
            "published_at": pub_at,
            "cluster_id": cid,
            "split": str(row.get("split") or "").strip(),
            "event_group": str(row.get("event_group") or "").strip(),
        })
    if len(rows) < 20:
        raise ValueError("Для разбиения нужно не менее 20 размеченных строк")
    return rows


def _parse_pg_ts(ts_str: str) -> datetime:
    s = ts_str.strip().replace(" ", "T")
    if s.endswith("+00"):
        s += ":00"
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


def load_from_backup_dump(
    rows: list[dict],
    dump_path: Path,
    project_id: int = 1,
) -> tuple[list[dict], np.ndarray, np.ndarray, dict]:
    """Детерминированно обогащает строки из замороженного SQL-дампа PostgreSQL (.sql.gz) без живой БД."""
    cids = {int(r["cluster_id"]) for r in rows if isinstance(r.get("cluster_id"), int)}
    cur_table: str | None = None
    cols: list[str] = []
    proj_row: dict = {}
    clusters_map: dict[int, dict] = {}
    all_proj_clusters: list[tuple[datetime, int, float, str]] = []
    examples_map: dict[int, dict] = {}
    item_first_src: dict[int, tuple[tuple[bool, str, int], int | None]] = {}
    aspect_vectors: np.ndarray | None = None
    kv_models: dict = {}

    opener = gzip.open if str(dump_path).endswith(".gz") else open
    with opener(dump_path, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("COPY public."):
                m = re.match(r"COPY public\.(\w+)\s*\(([^)]+)\)\s*FROM stdin;", line)
                if m:
                    cur_table = m.group(1)
                    cols = [c.strip() for c in m.group(2).split(",")]
            elif cur_table:
                if line.strip() == r"\.":
                    cur_table = None
                    continue
                parts = line.rstrip("\n").split("\t")
                if cur_table == "projects":
                    d = dict(zip(cols, parts))
                    if d.get("id") == str(project_id):
                        proj_row = d
                elif cur_table == "clusters":
                    d = dict(zip(cols, parts))
                    if d.get("project_id") == str(project_id) and d.get("interest", r"\N") != r"\N":
                        all_proj_clusters.append((
                            _parse_pg_ts(d["created_at"]),
                            int(d["id"]),
                            float(d["interest"]),
                            d.get("interest_model") or "llm",
                        ))
                    if parts[0].isdigit() and int(parts[0]) in cids:
                        clusters_map[int(parts[0])] = d
                elif cur_table == "editorial_examples":
                    d = dict(zip(cols, parts))
                    if d.get("project_id") == str(project_id) and d.get("cluster_id", "").isdigit():
                        cid = int(d["cluster_id"])
                        if cid in cids:
                            prev = examples_map.get(cid)
                            meta = json.loads(d["meta"]) if d.get("meta", "").startswith("{") else {}
                            cur_man = str(meta.get("manual_label") or "").lower() == "true"
                            if prev is None:
                                examples_map[cid] = d
                            else:
                                prev_meta = json.loads(prev["meta"]) if prev.get("meta", "").startswith("{") else {}
                                prev_man = str(prev_meta.get("manual_label") or "").lower() == "true"
                                if (cur_man and not prev_man) or (cur_man == prev_man and int(d["id"]) > int(prev["id"])):
                                    examples_map[cid] = d
                elif cur_table == "items":
                    d = dict(zip(cols, parts))
                    if d.get("cluster_id", "").isdigit():
                        cid = int(d["cluster_id"])
                        if cid in cids:
                            ts = d.get("published_at", "")
                            iid = int(d["id"]) if d.get("id", "").isdigit() else 0
                            sid = int(d["source_id"]) if d.get("source_id", "").isdigit() else None
                            key = (ts == r"\N", ts, iid)
                            prev_src = item_first_src.get(cid)
                            if prev_src is None or key < prev_src[0]:
                                item_first_src[cid] = (key, sid)
                elif cur_table == "kv":
                    d = dict(zip(cols, parts))
                    if d.get("key") == f"aspect_vectors:{project_id}" and d.get("value", "").startswith("{"):
                        val = json.loads(d["value"])
                        aspect_vectors = np.asarray(val["vectors"], dtype=np.float32)
                        kv_models["embed_sig"] = val.get("sig")
                        kv_models["aspects"] = val.get("aspects")
                    elif d.get("key") == "llm_runtime" and d.get("value", "").startswith("{"):
                        kv_models["llm_runtime"] = json.loads(d["value"])

    all_proj_clusters.sort(key=lambda x: (x[0], x[1]))

    kept_rows: list[dict] = []
    vectors: list[list[float]] = []
    excluded_rows: list[dict] = []

    for row in rows:
        if row.get("split") == "excluded":
            excluded_rows.append({"cluster_id": row.get("cluster_id"), "title": row.get("title"), "split": "excluded"})
            continue
        cid = row.get("cluster_id")
        if not isinstance(cid, int) or cid not in clusters_map or cid not in examples_map:
            raise ValueError(f"Кластер {cid} отсутствует в дампе {dump_path}")
        cd = clusters_map[cid]
        ed = examples_map[cid]
        emb_str = ed.get("hook_embedding", "")
        if not emb_str.startswith("["):
            raise ValueError(f"У кластера {cid} отсутствует hook_embedding в дампе {dump_path}")
        vec = [float(x) for x in emb_str.strip("[]").split(",")]

        sb = json.loads(cd["score_breakdown"]) if cd.get("score_breakdown", "").startswith("{") else {}
        tf_obj = sb.get("topic_fit")
        tf_val = float(tf_obj["value"]) if isinstance(tf_obj, dict) and tf_obj.get("value") is not None else None
        c_ts = _parse_pg_ts(cd["created_at"])
        c_mdl = cd.get("interest_model") or "llm"
        floor = c_ts - timedelta(hours=interest.RANK_WINDOW_HOURS)
        rank_window = [val for ts, _, val, mdl in all_proj_clusters if mdl == c_mdl and floor <= ts <= c_ts][-interest.RANK_WINDOW_LIMIT:]
        sid = item_first_src.get(cid, (None, None))[1]

        enriched = dict(row)
        enriched["nws_score"] = float(cd["score"]) if cd.get("score", r"\N") != r"\N" else None
        enriched["llm_score"] = float(cd["interest"]) if cd.get("interest", r"\N") != r"\N" else None
        enriched["interest_model"] = c_mdl
        enriched["item_count"] = int(cd["item_count"]) if cd.get("item_count", "").isdigit() else int(row["source_count"])
        enriched["created_at"] = cd["created_at"]
        if tf_val is not None:
            enriched["topic_fit"] = tf_val
            enriched["topic_fit_explicit"] = True
        enriched["source_id"] = sid
        enriched["db_rank_window"] = rank_window
        enriched["meta"] = {"vector_source": "title", "source_id": sid, "topic_fit": enriched["topic_fit"]}
        kept_rows.append(enriched)
        vectors.append(vec)

    vec_arr = np.asarray(vectors, dtype=np.float32)
    if aspect_vectors is None or aspect_vectors.ndim != 2 or aspect_vectors.shape[1] != vec_arr.shape[1]:
        raise ValueError(f"В дампе {dump_path} не найдены aspect_vectors:{project_id} размерности {vec_arr.shape[1]}")

    meta_info = {
        "source": "backup_dump",
        "backup_dump_path": str(dump_path),
        "backup_dump_sha256": _sha256_file(dump_path),
        "project_topic": proj_row.get("topic", ""),
        "project_aspects": kv_models.get("aspects", []),
        "embed_model": (kv_models.get("llm_runtime") or {}).get("embed_model") or kv_models.get("embed_sig") or "bge-m3:latest",
        "llm_model": (kv_models.get("llm_runtime") or {}).get("llm_model") or "qwen/qwen3.8-27b",
        "excluded_rows": excluded_rows,
        "total_project_clusters_for_rank_window": len(all_proj_clusters),
    }
    return kept_rows, vec_arr, aspect_vectors, meta_info


def save_frozen_bundle(out_dir: Path, rows: list[dict], vectors: np.ndarray, aspect_vectors: np.ndarray, meta_info: dict) -> dict:
    """Сохраняет самодостаточный замороженный срез данных и эмбеддингов для 100% воспроизводимого перезапуска."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rows_path = out_dir / "frozen_dataset_179.jsonl"
    emb_path = out_dir / "frozen_embeddings_179.npz"
    meta_path = out_dir / "frozen_bundle_meta.json"
    rows_path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
        encoding="utf-8",
    )
    np.savez_compressed(emb_path, vectors=vectors.astype(np.float32), aspect_vectors=aspect_vectors.astype(np.float32))
    bundle_info = {
        **meta_info,
        "frozen_dataset_file": rows_path.name,
        "frozen_dataset_sha256": _sha256_file(rows_path),
        "frozen_embeddings_file": emb_path.name,
        "frozen_embeddings_sha256": _sha256_file(emb_path),
    }
    meta_path.write_text(json.dumps(bundle_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return bundle_info


def load_frozen_bundle(bundle_dir: Path) -> tuple[list[dict], np.ndarray, np.ndarray, dict]:
    rows_path = bundle_dir / "frozen_dataset_179.jsonl"
    emb_path = bundle_dir / "frozen_embeddings_179.npz"
    meta_path = bundle_dir / "frozen_bundle_meta.json"
    rows = [json.loads(line) for line in rows_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    npz = np.load(emb_path)
    vectors = np.asarray(npz["vectors"], dtype=np.float32)
    aspect_vectors = np.asarray(npz["aspect_vectors"], dtype=np.float32)
    meta_info = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    meta_info["frozen_dataset_sha256"] = _sha256_file(rows_path)
    meta_info["frozen_embeddings_sha256"] = _sha256_file(emb_path)
    return rows, vectors, aspect_vectors, meta_info


def expanding_group_splits(rows: list[dict], n_splits: int = 5) -> list[dict]:
    """Расширяющееся временное окно с группировкой по event_group (без пересечения связанных сюжетов)."""
    groups: dict[str, list[int]] = defaultdict(list)
    for idx, row in enumerate(rows):
        gkey = str(row.get("event_group") or row.get("group_id") or row.get("cluster_id") or f"row:{idx}")
        groups[gkey].append(idx)

    def _group_sort_key(item: tuple[str, list[int]]) -> tuple[str, float, int]:
        _, indices = item
        ts = min((str(rows[i].get("published_at") or rows[i].get("created_at") or "") for i in indices), default="")
        neg_hours = max((-float(rows[i].get("hours_ago") or 0.0) for i in indices), default=0.0)
        return (ts, neg_hours, min(indices))

    ordered_groups = sorted(groups.items(), key=_group_sort_key)
    total_groups = len(ordered_groups)
    actual_splits = min(max(2, n_splits), max(2, total_groups // 4))
    block_size = max(1, total_groups // (actual_splits + 1))
    warmup_groups = total_groups - actual_splits * block_size
    folds = []
    for k in range(actual_splits):
        cut_start = warmup_groups + k * block_size
        cut_end = cut_start + block_size if k < actual_splits - 1 else total_groups
        train_grp = ordered_groups[:cut_start]
        val_grp = ordered_groups[cut_start:cut_end]
        train_ids = [i for _, g_ids in train_grp for i in g_ids]
        val_ids = [i for _, g_ids in val_grp for i in g_ids]
        train_gkeys = {g for g, _ in train_grp}
        val_gkeys = {g for g, _ in val_grp}
        assert not (train_gkeys & val_gkeys), "Пересечение event_group между train и val запрещено"
        folds.append({
            "fold": k + 1,
            "train_indices": train_ids,
            "val_indices": val_ids,
            "train_groups": train_gkeys,
            "val_groups": val_gkeys,
        })
    return folds


async def enrich_rows_from_db(rows: list[dict], project_id: int = 1) -> tuple[str, str, np.ndarray | None]:
    """Подгружает clusters.score, clusters.interest, score_breakdown.topic_fit, items.source_id и тему из живой БД (только при --use-live-db)."""
    cids = [int(r["cluster_id"]) for r in rows if isinstance(r.get("cluster_id"), int)]
    if not cids:
        return "", "", None
    try:
        from app import db

        await db.open_pool()
        try:
            proj = await db.fetchone(
                "SELECT topic, interest_criteria, topic_embedding FROM projects WHERE id = %s",
                (project_id,),
            )
            db_rows = await db.fetchall(
                """SELECT c.id, c.score, c.interest, c.interest_model, c.created_at, c.score_breakdown, c.item_count,
                          (SELECT i.source_id FROM items i WHERE i.cluster_id = c.id
                           ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1) AS source_id,
                          ARRAY(
                              SELECT w.interest
                              FROM clusters w
                              WHERE w.project_id = c.project_id
                                AND w.interest IS NOT NULL
                                AND w.interest_model = COALESCE(c.interest_model, 'llm')
                                AND w.created_at <= c.created_at
                                AND w.created_at >= c.created_at - INTERVAL '72 hours'
                              ORDER BY w.created_at DESC, w.id DESC
                              LIMIT 100
                          ) AS rank_window
                   FROM clusters c
                   WHERE c.id = ANY(%s)""",
                (cids,),
            )
        finally:
            await db.close_pool()
    except Exception:
        return "", "", None
    by_id = {int(r["id"]): r for r in db_rows}
    for row in rows:
        cid = row.get("cluster_id")
        if isinstance(cid, int) and cid in by_id:
            db_row = by_id[cid]
            if db_row["score"] is not None and row.get("nws_score") in {None, ""}:
                row["nws_score"] = float(db_row["score"])
            if db_row["interest"] is not None and row.get("llm_score") in {None, ""}:
                row["llm_score"] = float(db_row["interest"])
                row["interest_model"] = str(db_row["interest_model"] or "llm")
            if db_row.get("rank_window"):
                row["db_rank_window"] = [float(x) for x in db_row["rank_window"] if x is not None]
            if db_row.get("source_id") is not None and row.get("source_id") is None:
                row["source_id"] = int(db_row["source_id"])
            tf = taste_model._extract_topic_fit(db_row.get("score_breakdown"))
            if tf is not None and not row.get("topic_fit_explicit"):
                row["topic_fit"] = tf
                row["topic_fit_explicit"] = True
    if not proj:
        return "", "", None
    topic_emb = np.asarray(proj["topic_embedding"], dtype=np.float32) if proj["topic_embedding"] is not None else None
    return str(proj["topic"] or ""), str(proj["interest_criteria"] or ""), topic_emb


def synthetic_data(seed: int) -> tuple[list[dict], np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    rows = []
    vectors = []
    for group in range(120):
        label = group % 2
        reference = group % 10 == 0
        kind = ("reference_channel" if label else "reference_weak") if reference else (
            "editor_approved" if label else "editor_rejected"
        )
        center = rng.normal(0, 0.65, 32)
        center[0] += 2.4 if label else -2.4
        center[1] += 0.8 if label else -0.3
        for duplicate in range(2):
            index = group * 2 + duplicate
            hours = (119 - group) * 2 + duplicate * 0.1
            rows.append({
                "title": f"Синтетический пример {index}", "label": label, "source_kind": kind,
                "hours_ago": hours, "created_at": f"2026-01-01T{group // 6:02d}:{(group % 6) * 10:02d}:00+00:00",
                "published_at": f"2026-01-01T{group // 6:02d}:{(group % 6) * 10:02d}:00+00:00",
                "cluster_id": None if reference else f"synthetic:{group}", "group_id": f"synthetic:{group}",
                "event_group": f"synthetic:{group}",
                "source_count": 1 + (group % 7 if label else group % 3), "recent_items": group % 5 if label else group % 2,
                "topic_fit": min(1.0, max(0.0, 0.62 + 0.22 * label + float(rng.normal(0, 0.12)))),
                "source_id": 1 + (group % 5),
                "sample_weight": 0.8 if kind == "reference_weak" else 1.0,
                "topic": "синтетическая тема", "interest_criteria": "синтетическая тема",
            })
            vectors.append(center + rng.normal(0, 0.10 if duplicate else 0.18, 32))
    topic = np.zeros(32, dtype=np.float32)
    topic[1] = 1.0
    return rows, np.asarray(vectors, dtype=np.float32), topic


async def embed_real(rows: list[dict], topic: str, criteria: str, provider_name: str | None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if provider_name:
        os.environ["LLM_PROVIDER"] = provider_name
    from app.providers import get_provider

    provider = get_provider()
    embeddings = await provider.embed([row["title"] for row in rows] + [topic, criteria])
    vectors = np.asarray(embeddings[:-2], dtype=np.float32)
    if vectors.ndim != 2 or len(vectors) != len(rows) or not vectors.shape[1]:
        raise ValueError("Провайдер вернул некорректную матрицу эмбеддингов")
    return vectors, np.asarray(embeddings[-2], dtype=np.float32), np.asarray(embeddings[-1], dtype=np.float32)


def grouped_temporal_split(rows: list[dict], test_frac: float) -> tuple[list[int], list[int]]:
    groups: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        groups[str(row.get("event_group") or row["cluster_id"] or row.get("group_id") or f"row:{index}")].append(index)
    ordered = sorted(groups.values(), key=lambda ids: max(-rows[i]["hours_ago"] for i in ids))
    target = len(rows) * test_frac
    candidates = []
    for cut in range(1, len(ordered)):
        train = [i for group in ordered[:cut] for i in group]
        test = [i for group in ordered[cut:] for i in group]
        if len({rows[i]["label"] for i in train}) == 2 and len({rows[i]["label"] for i in test}) == 2:
            candidates.append((abs(len(test) - target), cut, train, test))
    if not candidates:
        raise ValueError("Не удалось разделить группы так, чтобы в train и test были оба класса")
    _, _, train, test = min(candidates, key=lambda item: (item[0], item[1]))
    return sorted(train), sorted(test)


def feature_row(row: dict, vector: np.ndarray, criteria: np.ndarray) -> dict:
    scale, promo = anchor_features(row["title"])
    denominator = max(float(np.linalg.norm(vector) * np.linalg.norm(criteria)), 1e-12)
    return {
        "title": row["title"], "recent_published_sim": float(row.get("recent_published_sim") or 0),
        "coverage": scoring.coverage(int(row["source_count"])), "velocity": scoring.velocity(int(row["recent_items"])),
        "topic_fit": float(row["topic_fit"]), "source_perf": float(row.get("source_perf") or 1.0),
        "criteria_fit": max(0.0, float(vector @ criteria / denominator)), "anchor": max(0.0, scale - promo),
    }


def make_bank(rows: list[dict], vectors: np.ndarray) -> dict:
    return {}


def model_scores(state: dict, bank: dict, rows: list[dict], vectors: np.ndarray, features: list[dict]) -> np.ndarray:
    raw = [taste_model.linear_score(state, v) for v in vectors]
    win = state.get("window_z") or [float(x) for x in raw if x is not None]
    return np.asarray([float(taste_model.taste_percentile(s, win) or 5.0) for s in raw], dtype=float)


def nws_scores(rows: list[dict]) -> np.ndarray:
    values = []
    for row in rows:
        if row.get("nws_score") not in {None, ""}:
            raw = float(row["nws_score"])
            values.append(10.0 * raw if raw <= 1.0 else raw)
            continue
        features = {
            "coverage": scoring.coverage(int(row["source_count"])), "authority": 0.5,
            "freshness": scoring.freshness(float(row["hours_ago"]), 12), "velocity": scoring.velocity(int(row["recent_items"])),
            "topic_fit": float(row["topic_fit"]),
        }
        values.append(10 * scoring.nws(features, {})[0])
    return np.asarray(values, dtype=float)


def topic_scores(vectors: np.ndarray, topic: np.ndarray) -> np.ndarray:
    unit = vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)
    if topic.ndim == 2:
        t_unit = topic / np.maximum(np.linalg.norm(topic, axis=1, keepdims=True), 1e-12)
        return 10.0 * np.maximum(0.0, (unit @ t_unit.T).max(axis=1))
    topic_unit = topic / max(float(np.linalg.norm(topic)), 1e-12)
    return 10.0 * np.maximum(0.0, unit @ topic_unit)


def pr_curve(y: np.ndarray, scores: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    recall, precision = taste_model._pr_points(np.asarray(y, dtype=int), np.asarray(scores, dtype=float))
    return recall, precision


def confusion_at_threshold(y: np.ndarray, scores: np.ndarray, threshold: float) -> dict:
    y_arr = np.asarray(y, dtype=int)
    s_arr = np.asarray(scores, dtype=float)
    sel = s_arr >= threshold
    tp = int(((sel) & (y_arr == 1)).sum())
    fp = int(((sel) & (y_arr == 0)).sum())
    fn = int(((~sel) & (y_arr == 1)).sum())
    tn = int(((~sel) & (y_arr == 0)).sum())
    n_pos = max(1, tp + fn)
    n_neg = max(1, fp + tn)
    return {
        "threshold": round(float(threshold), 4),
        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "precision": float(tp / (tp + fp)) if (tp + fp) > 0 else 0.0,
        "recall": float(tp / n_pos),
        "fpr": float(fp / n_neg),
        "coverage": float((tp + fp) / max(1, len(y_arr))),
    }


def compute_calibration(y: np.ndarray, probs: np.ndarray, n_bins: int = 5) -> dict:
    """Считает Brier score, Log Loss, ECE и бины reliability diagram."""
    y_arr = np.asarray(y, dtype=float)
    p_raw = np.asarray(probs, dtype=float)
    p = np.clip(p_raw, 1e-6, 1.0 - 1e-6)
    brier = float(np.mean((p - y_arr) ** 2))
    logloss = float(-np.mean(y_arr * np.log(p) + (1.0 - y_arr) * np.log(1.0 - p)))

    def _bins(edges: np.ndarray) -> tuple[float, list[dict]]:
        ece = 0.0
        rows_out = []
        n = len(y_arr)
        for i in range(len(edges) - 1):
            lo, hi = float(edges[i]), float(edges[i + 1])
            if i < len(edges) - 2:
                m = (p >= lo) & (p < hi)
            else:
                m = (p >= lo) & (p <= hi)
            cnt = int(m.sum())
            if cnt > 0:
                mp = float(p[m].mean())
                emp = float(y_arr[m].mean())
                ece += (cnt / n) * abs(emp - mp)
                rows_out.append({
                    "bin_low": round(lo, 4),
                    "bin_high": round(hi, 4),
                    "count": cnt,
                    "mean_pred": round(mp, 4),
                    "empirical_rate": round(emp, 4),
                })
        return float(ece), rows_out

    ew_edges = np.linspace(0.0, 1.0, n_bins + 1)
    ece_ew, bins_ew = _bins(ew_edges)
    q_edges = np.unique(np.quantile(p, np.linspace(0.0, 1.0, n_bins + 1)))
    if len(q_edges) >= 2:
        ece_q, bins_q = _bins(q_edges)
    else:
        ece_q, bins_q = ece_ew, bins_ew

    return {
        "brier_score": round(brier, 6),
        "log_loss": round(logloss, 6),
        "ece": round(ece_ew, 6),
        "ece_quantile": round(ece_q, 6),
        "mean_predicted_prob": round(float(p.mean()), 6),
        "observed_positive_rate": round(float(y_arr.mean()), 6),
        "bins_equal_width": bins_ew,
        "bins_quantile": bins_q,
    }


def make_paired_bootstrap_indices(
    y: np.ndarray,
    rows: list[dict] | None = None,
    *,
    rounds: int = BOOTSTRAP_ROUNDS,
    seed: int = 42,
) -> list[np.ndarray]:
    """Стратифицированный блочный (по event_group) бутстреп с едиными индексами для всех методов."""
    y_arr = np.asarray(y, dtype=int)
    groups: dict[str, list[int]] = defaultdict(list)
    if rows is not None:
        for i, r in enumerate(rows):
            gk = str(r.get("event_group") or r.get("group_id") or r.get("cluster_id") or f"row:{i}")
            groups[gk].append(i)
    else:
        for i in range(len(y_arr)):
            groups[f"row:{i}"].append(i)

    pos_groups = [idxs for idxs in groups.values() if any(y_arr[i] == 1 for i in idxs)]
    neg_groups = [idxs for idxs in groups.values() if all(y_arr[i] == 0 for i in idxs)]
    rng = np.random.default_rng(seed)
    boot_list: list[np.ndarray] = []
    for _ in range(rounds):
        if pos_groups and neg_groups:
            sel_pos = rng.integers(0, len(pos_groups), len(pos_groups))
            sel_neg = rng.integers(0, len(neg_groups), len(neg_groups))
            idx = [i for g in sel_pos for i in pos_groups[int(g)]] + [i for g in sel_neg for i in neg_groups[int(g)]]
            boot_list.append(np.asarray(idx, dtype=int))
        else:
            boot_list.append(rng.integers(0, len(y_arr), len(y_arr)))
    return boot_list


def point_metrics(y: np.ndarray, scores: np.ndarray, same_threshold: float, operating_threshold: float | None = None) -> dict:
    y_arr = np.asarray(y, dtype=int)
    s_arr = np.asarray(scores, dtype=float)
    selected = s_arr >= 8.0
    same = s_arr >= same_threshold
    negatives = max(1, int((y_arr == 0).sum()))
    positives = max(1, int((y_arr == 1).sum()))
    probs = np.clip(s_arr / 10.0, 1e-6, 1.0 - 1e-6)
    ap = average_precision(y_arr, s_arr)
    out = {
        "pr_auc": ap,
        "average_precision": ap,
        "pr_auc_trapezoid": pr_auc_trapezoid(y_arr, s_arr),
        "roc_auc": roc_auc(y_arr, s_arr),
        "precision_at_5": precision_at_k(y_arr, s_arr, 5),
        "precision_at_10": precision_at_k(y_arr, s_arr, 10),
        "precision_at_8": float(y_arr[selected].mean()) if selected.any() else 0.0,
        "recall_at_8": float((selected & (y_arr == 1)).sum()) / positives,
        "fpr_at_8": float((selected & (y_arr == 0)).sum()) / negatives,
        "coverage_at_8": float(selected.mean()),
        "precision_same_coverage": float(y_arr[same].mean()) if same.any() else 0.0,
        "recall_same_coverage": float((same & (y_arr == 1)).sum()) / positives,
        "fpr_same_coverage": float((same & (y_arr == 0)).sum()) / negatives,
        "coverage_same": float(same.mean()),
        "brier_score": float(np.mean((probs - y_arr) ** 2)),
        "log_loss": float(-np.mean(y_arr * np.log(probs) + (1.0 - y_arr) * np.log(1.0 - probs))),
    }
    if operating_threshold is not None:
        op = s_arr >= operating_threshold
        out["precision_operating"] = float(y_arr[op].mean()) if op.any() else 0.0
        out["recall_operating"] = float((op & (y_arr == 1)).sum()) / positives
        out["fpr_operating"] = float((op & (y_arr == 0)).sum()) / negatives
        out["coverage_operating"] = float(op.mean())
    return out


def evaluate_with_bootstrap(
    y: np.ndarray,
    scores: np.ndarray,
    same_threshold: float,
    seed: int,
    *,
    boot_indices: list[np.ndarray] | None = None,
    rows: list[dict] | None = None,
    operating_threshold: float | None = None,
) -> tuple[dict, dict, dict[str, np.ndarray]]:
    """Оценка метрик и 95% ДИ на заданных (парных) индексах стратифицированного группового бутстрепа."""
    y_arr = np.asarray(y, dtype=int)
    s_arr = np.asarray(scores, dtype=float)
    if boot_indices is None:
        boot_indices = make_paired_bootstrap_indices(y_arr, rows=rows, rounds=BOOTSTRAP_ROUNDS, seed=seed)

    point = point_metrics(y_arr, s_arr, same_threshold, operating_threshold=operating_threshold)
    metric_names = list(point.keys())
    samples: dict[str, list[float]] = {name: [] for name in metric_names}
    grid = np.linspace(0, 1, 41)
    curves = []

    for indices in boot_indices:
        sampled_y = y_arr[indices]
        if len(np.unique(sampled_y)) < 2:
            continue
        sampled_s = s_arr[indices]
        values = point_metrics(sampled_y, sampled_s, same_threshold, operating_threshold=operating_threshold)
        for name in metric_names:
            samples[name].append(values[name])
        recall, precision = pr_curve(sampled_y, sampled_s)
        curves.append(np.interp(grid, recall, precision))

    result = {name: float(value) for name, value in point.items()}
    result["ci95"] = {
        name: [float(v) for v in np.percentile(vals, [2.5, 97.5])] if vals else [0.0, 0.0]
        for name, vals in samples.items()
    }
    result["n_test"] = int(len(y_arr))
    result["prevalence_baseline"] = prevalence_baseline(y_arr)
    result["same_coverage_threshold"] = float(same_threshold)
    result["confusion_at_8"] = confusion_at_threshold(y_arr, s_arr, 8.0)
    result["confusion_same_coverage"] = confusion_at_threshold(y_arr, s_arr, same_threshold)
    if operating_threshold is not None:
        result["operating_threshold"] = float(operating_threshold)
        result["confusion_operating"] = confusion_at_threshold(y_arr, s_arr, operating_threshold)
    result["calibration"] = compute_calibration(y_arr, s_arr / 10.0)

    curve = {
        "recall": grid.tolist(),
        "ci_low": np.percentile(curves, 2.5, axis=0).tolist(),
        "ci_high": np.percentile(curves, 97.5, axis=0).tolist(),
    } if curves else {}
    recall, precision = pr_curve(y_arr, s_arr)
    curve.update({"curve_recall": recall.tolist(), "curve_precision": precision.tolist()})
    boot_arrays = {name: np.asarray(vals, dtype=float) for name, vals in samples.items()}
    return result, curve, boot_arrays


def compute_paired_delta(
    ref_point: dict,
    ref_boot: dict[str, np.ndarray],
    other_point: dict,
    other_boot: dict[str, np.ndarray],
    *,
    ref_label: str = "logreg_stack_v2",
) -> dict:
    """Вычисляет парные разности (ref − other) и 95% ДИ по идентичным бутстреп-выборкам."""
    out: dict = {"reference": ref_label}
    for key, out_key in (
        ("average_precision", "delta_ap"),
        ("roc_auc", "delta_roc_auc"),
        ("precision_at_5", "delta_p5"),
        ("precision_at_10", "delta_p10"),
        ("brier_score", "delta_brier"),
    ):
        pt = float(ref_point[key] - other_point[key])
        rb = ref_boot.get(key)
        ob = other_boot.get(key)
        if rb is not None and ob is not None and len(rb) == len(ob) and len(rb) > 0:
            diff = rb - ob
            ci = [float(v) for v in np.percentile(diff, [2.5, 97.5])]
            p_two = float(2.0 * min(np.mean(diff <= 0.0), np.mean(diff >= 0.0)))
            p_two = min(1.0, p_two)
        else:
            ci = [0.0, 0.0]
            p_two = 1.0
        out[out_key] = round(pt, 6)
        out[f"{out_key}_ci95"] = [round(ci[0], 6), round(ci[1], 6)]
        out[f"{out_key}_p_boot"] = round(p_two, 4)
    return out


def coverage_threshold(train_scores: np.ndarray, coverage: float) -> float:
    count = int(round(coverage * len(train_scores)))
    ordered = np.sort(train_scores)[::-1]
    if count <= 0:
        return float(ordered[0] + 1e-9)
    return float(ordered[min(count, len(ordered)) - 1])


def load_llm_scores(path: Path, rows: list[dict]) -> np.ndarray:
    source = [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    if len(source) == len(rows) and all("score" in row and "title" not in row for row in source):
        return np.asarray([min(10.0, max(0.0, float(row["score"]))) for row in source])
    by_title: dict[str, deque] = defaultdict(deque)
    for row in source:
        by_title[str(row.get("title") or "")].append(float(row["score"]))
    scores = []
    for row in rows:
        if not by_title[row["title"]]:
            raise ValueError(f"В {path} нет LLM-оценки для заголовка {row['title']!r}")
        scores.append(min(10.0, max(0.0, by_title[row["title"]].popleft())))
    return np.asarray(scores)


async def run_llm(rows: list[dict], topic: str, criteria: str, provider_name: str | None) -> np.ndarray:
    if provider_name:
        os.environ["LLM_PROVIDER"] = provider_name
    from app.providers import get_provider

    provider = get_provider()
    if not getattr(provider, "supports_chat", False):
        raise ValueError("Выбранный provider не поддерживает chat; LLM-бейзлайн остаётся н/д")
    project = {"id": 0, "topic": topic, "interest_criteria": criteria}
    scores = []
    for row in rows:
        cluster = {"title": row["title"], "mode": "news", "item_count": max(1, int(row["source_count"]))}
        items = [{"kind": "article", "source": "", "title": row["title"], "text": row["title"]}]
        system, prompt = interest.rating_prompt(project, cluster, items)
        raw = await provider.chat(system, prompt, max_tokens=80, temperature=0.1, project_id=0)
        parsed = interest.parse_rating(raw)
        if parsed is None:
            raise ValueError(f"LLM не вернула числовую оценку для {row['title']!r}")
        scores.append(parsed[0])
    return np.asarray(scores)


def _median_bootstrap_ci(values: list[float], rounds: int = 1000, seed: int = 42) -> list[float]:
    arr = np.asarray(values, dtype=float)
    rng = np.random.default_rng(seed)
    meds = [float(np.median(arr[rng.integers(0, len(arr), len(arr))])) for _ in range(rounds)]
    return [float(v) for v in np.percentile(meds, [2.5, 97.5])]


def measure_resources(state: dict, bank: dict, rows: list[dict], vectors: np.ndarray, features: list[dict]) -> dict:
    """Измерение ресурсов линейного скоринга (для режима --synthetic без --final)."""
    latencies = []
    window = state.get("window_z") or [0.0] * 20
    tracemalloc.start()
    for run in range(LATENCY_RUNS):
        index = run % len(rows)
        started = time.perf_counter_ns()
        z = taste_model.linear_score(state, vectors[index])
        taste_model.taste_percentile(z, window)
        latencies.append((time.perf_counter_ns() - started) / 1_000_000)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    med_ci = _median_bootstrap_ci(latencies)
    return {
        "latency_median_ms": float(np.median(latencies)),
        "latency_p50_ms": float(np.percentile(latencies, 50)),
        "latency_p95_ms": float(np.percentile(latencies, 95)),
        "latency_p99_ms": float(np.percentile(latencies, 99)),
        "latency_ci95": med_ci,
        "rss_peak_mb": peak / (1024 * 1024),
        "tracemalloc_peak_mb": peak / (1024 * 1024),
        "bank_bytes": 0,
        "state_bytes": serialized_state_size(state),
    }


def measure_full_taste_resources(
    state: dict,
    test_rows: list[dict],
    test_vectors: np.ndarray,
    bank_rows: list[dict],
    bank_vectors: np.ndarray,
    *,
    runs: int = LATENCY_RUNS,
    seed: int = 42,
) -> dict:
    """Измеряет ПОЛНЫЙ конвейер predict_taste_scores() (L2-нормализация, z_lin, kNN-банк, мета-признаки, is_ad, мета-модель)."""
    b_vecs = taste_model.l2_normalize(bank_vectors)
    pos_mask = np.asarray([int(r.get("label", -1)) == 1 for r in bank_rows], dtype=bool)
    neg_mask = np.asarray([int(r.get("label", -1)) == 0 for r in bank_rows], dtype=bool)
    pos_vecs = b_vecs[pos_mask]
    neg_vecs = b_vecs[neg_mask]
    pos_ids = [r.get("cluster_id") for r, m in zip(bank_rows, pos_mask) if m]
    neg_ids = [r.get("cluster_id") for r, m in zip(bank_rows, neg_mask) if m]

    q_ids = [r.get("cluster_id") for r in test_rows]
    s_ids = [r.get("source_id") for r in test_rows]
    t_fits = [r.get("topic_fit") for r in test_rows]
    s_cnts = [taste_model._extract_source_count(r) for r in test_rows]
    titles = [str(r.get("title") or "") for r in test_rows]

    def _call_one(i: int):
        return taste_model.predict_taste_scores(
            state,
            test_vectors[i : i + 1],
            pos_vecs=pos_vecs,
            neg_vecs=neg_vecs,
            query_ids=[q_ids[i]],
            pos_ids=pos_ids,
            neg_ids=neg_ids,
            source_ids=[s_ids[i]],
            topic_fits=[t_fits[i]],
            source_counts=[s_cnts[i]],
            titles=[titles[i]],
        )

    # Холодный запуск (первый вызов)
    t_cold0 = time.perf_counter_ns()
    _call_one(0)
    cold_single_ms = (time.perf_counter_ns() - t_cold0) / 1_000_000.0

    # Прогрев (20 вызовов)
    for w_i in range(20):
        _call_one(w_i % len(test_rows))

    # Прогретые одиночные вызовы (runs = 1000) БЕЗ tracemalloc (чистая задержка без накладных расходов профилировщика)
    latencies: list[float] = []
    for run in range(runs):
        i = run % len(test_rows)
        t0 = time.perf_counter_ns()
        _call_one(i)
        latencies.append((time.perf_counter_ns() - t0) / 1_000_000.0)

    # Отдельный проход измерения пикового прироста Python-аллокаций (tracemalloc) вне замера времени
    tracemalloc.start()
    for run in range(min(200, runs)):
        _call_one(run % len(test_rows))
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    # Прогретый пакетный вызов на весь test (53 сюжета за 1 вызов; 5 прогревочных прогонов)
    for _ in range(5):
        taste_model.predict_taste_scores(
            state, test_vectors, pos_vecs=pos_vecs, neg_vecs=neg_vecs,
            query_ids=q_ids, pos_ids=pos_ids, neg_ids=neg_ids,
            source_ids=s_ids, topic_fits=t_fits, source_counts=s_cnts, titles=titles,
        )
    batch_latencies: list[float] = []
    for _ in range(200):
        t0 = time.perf_counter_ns()
        taste_model.predict_taste_scores(
            state,
            test_vectors,
            pos_vecs=pos_vecs,
            neg_vecs=neg_vecs,
            query_ids=q_ids,
            pos_ids=pos_ids,
            neg_ids=neg_ids,
            source_ids=s_ids,
            topic_fits=t_fits,
            source_counts=s_cnts,
            titles=titles,
        )
        batch_latencies.append((time.perf_counter_ns() - t0) / 1_000_000.0)

    # Масштабирование задержки по размеру kNN-банка (реальный банк + до MAX_KNN_BANK=2000)
    rng = np.random.default_rng(seed)
    dim = int(b_vecs.shape[1])
    scaling = []
    for target_n in (len(bank_rows), 500, 1000, taste_model.MAX_KNN_BANK):
        if target_n == len(bank_rows):
            pv, nv, pids, nids = pos_vecs, neg_vecs, pos_ids, neg_ids
        else:
            n_p = max(1, int(round(target_n * float(pos_mask.mean()))))
            n_n = max(1, target_n - n_p)
            pv = taste_model.l2_normalize(rng.normal(size=(n_p, dim)))
            nv = taste_model.l2_normalize(rng.normal(size=(n_n, dim)))
            pids = list(range(100_000, 100_000 + n_p))
            nids = list(range(200_000, 200_000 + n_n))
        sc_lats = []
        for r_i in range(200):
            idx = r_i % len(test_rows)
            t0 = time.perf_counter_ns()
            taste_model.predict_taste_scores(
                state,
                test_vectors[idx : idx + 1],
                pos_vecs=pv,
                neg_vecs=nv,
                query_ids=[q_ids[idx]],
                pos_ids=pids,
                neg_ids=nids,
                source_ids=[s_ids[idx]],
                topic_fits=[t_fits[idx]],
                source_counts=[s_cnts[idx]],
                titles=[titles[idx]],
            )
            sc_lats.append((time.perf_counter_ns() - t0) / 1_000_000.0)
        scaling.append({
            "bank_size": int(len(pv) + len(nv)),
            "n_pos": int(len(pv)),
            "n_neg": int(len(nv)),
            "bank_bytes_float32": int((len(pv) + len(nv)) * dim * 4),
            "bank_bytes_float64": int((len(pv) + len(nv)) * dim * 8),
            "p50_ms": round(float(np.percentile(sc_lats, 50)), 4),
            "p95_ms": round(float(np.percentile(sc_lats, 95)), 4),
            "p99_ms": round(float(np.percentile(sc_lats, 99)), 4),
        })

    p50_ci = _median_bootstrap_ci(latencies, rounds=1000, seed=seed)
    bank_bytes_f32 = int((len(pos_vecs) + len(neg_vecs)) * dim * 4)
    bank_bytes_f64 = int((len(pos_vecs) + len(neg_vecs)) * dim * 8)
    state_sz = serialized_state_size(state)
    batch_p50 = float(np.percentile(batch_latencies, 50))
    return {
        "measured_function": "taste_model.predict_taste_scores() [full: L2 norm + z_lin + kNN + build_meta_features + is_ad + score_meta_proba + guard]",
        "hardware_env": _hardware_env(),
        "knn_bank_size": int(len(pos_vecs) + len(neg_vecs)),
        "knn_bank_pos": int(len(pos_vecs)),
        "knn_bank_neg": int(len(neg_vecs)),
        "embedding_dim": dim,
        "cold_single_ms": round(float(cold_single_ms), 4),
        "warm_runs": int(runs),
        "latency_median_ms": round(float(np.median(latencies)), 4),
        "latency_p50_ms": round(float(np.percentile(latencies, 50)), 4),
        "latency_p95_ms": round(float(np.percentile(latencies, 95)), 4),
        "latency_p99_ms": round(float(np.percentile(latencies, 99)), 4),
        "latency_mean_ms": round(float(np.mean(latencies)), 4),
        "latency_min_ms": round(float(np.min(latencies)), 4),
        "latency_max_ms": round(float(np.max(latencies)), 4),
        "latency_p50_ci95_ms": [round(p50_ci[0], 4), round(p50_ci[1], 4)],
        "latency_ci95": [round(p50_ci[0], 4), round(p50_ci[1], 4)],
        "warm_batch_n": int(len(test_rows)),
        "warm_batch_p50_ms": round(batch_p50, 4),
        "warm_batch_p95_ms": round(float(np.percentile(batch_latencies, 95)), 4),
        "warm_batch_per_item_ms": round(batch_p50 / max(1, len(test_rows)), 4),
        "tracemalloc_peak_mb": round(peak_bytes / (1024 * 1024), 4),
        "rss_peak_mb": round(peak_bytes / (1024 * 1024), 4),
        "process_rss_mb": _process_rss_mb(),
        "state_bytes": int(state_sz),
        "bank_bytes_float32": bank_bytes_f32,
        "bank_bytes_float64": bank_bytes_f64,
        "knn_bank_scaling": scaling,
    }


def predict_unshrunk_meta_scores(
    state: dict,
    vectors: np.ndarray,
    rows: list[dict],
    bank_rows: list[dict],
    bank_vectors: np.ndarray,
) -> np.ndarray | None:
    """Вычисляет сырые калиброванные вероятности 10 * P(approved | x) до сжатия предохранителем."""
    if not isinstance(state.get("meta_model"), dict) or not state["meta_model"].get("w"):
        return None
    weights = state.get("w") or state.get("w_taste")
    w = np.asarray(weights, dtype=np.float64)
    vecs = taste_model.l2_normalize(np.asarray(vectors, dtype=np.float64))
    b_vecs = taste_model.l2_normalize(np.asarray(bank_vectors, dtype=np.float64))
    pos_mask = np.asarray([int(r.get("label", -1)) == 1 for r in bank_rows], dtype=bool)
    neg_mask = np.asarray([int(r.get("label", -1)) == 0 for r in bank_rows], dtype=bool)
    pos_vecs = b_vecs[pos_mask]
    neg_vecs = b_vecs[neg_mask]
    pos_ids = [r.get("cluster_id") for r, m in zip(bank_rows, pos_mask) if m]
    neg_ids = [r.get("cluster_id") for r, m in zip(bank_rows, neg_mask) if m]
    z_lin = vecs @ w + float(state.get("b", 0.0))
    top3_p, top3_n = taste_model._knn_pair(
        vecs, pos_vecs, neg_vecs,
        query_ids=[r.get("cluster_id") for r in rows], pos_ids=pos_ids, neg_ids=neg_ids,
    )
    sb = state.get("source_bonuses") or {}
    sp = np.asarray(
        [float(sb.get(str(r.get("source_id")), 0.0)) if r.get("source_id") is not None else 0.0 for r in rows],
        dtype=np.float64,
    )
    meta_x = taste_model.build_meta_features(
        z_lin, top3_p, top3_n, sp,
        [r.get("topic_fit") for r in rows],
        [taste_model._extract_source_count(r) for r in rows],
        [str(r.get("title") or r.get("hook_text") or "") for r in rows],
    )
    return taste_model.score_meta_proba(state, meta_x)


def compute_hybrid_series(
    rows: list[dict],
    vectors: np.ndarray,
    state: dict,
    *,
    bank_rows: list[dict] | None = None,
    bank_vectors: np.ndarray | None = None,
    force_blend: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """Вычисляет оценки taste_model и hybrid в хронологическом порядке (единая функция с продакшеном)."""
    order = sorted(
        range(len(rows)),
        key=lambda i: (str(rows[i].get("published_at") or rows[i].get("created_at") or ""), -float(rows[i].get("hours_ago") or 0.0), i),
    )
    meta_scores: np.ndarray | None = None
    if isinstance(state.get("meta_model"), dict) and state["meta_model"].get("w") and bank_rows is not None and bank_vectors is not None:
        b_vecs = taste_model.l2_normalize(bank_vectors)
        pos_mask = np.asarray([int(r.get("label", -1)) == 1 for r in bank_rows], dtype=bool)
        neg_mask = np.asarray([int(r.get("label", -1)) == 0 for r in bank_rows], dtype=bool)
        pos_vecs = b_vecs[pos_mask]
        neg_vecs = b_vecs[neg_mask]
        pos_ids = [r.get("cluster_id") for r, m in zip(bank_rows, pos_mask) if m]
        neg_ids = [r.get("cluster_id") for r, m in zip(bank_rows, neg_mask) if m]
        meta_scores = taste_model.predict_taste_scores(
            state,
            vectors,
            pos_vecs=pos_vecs,
            neg_vecs=neg_vecs,
            query_ids=[r.get("cluster_id") for r in rows],
            pos_ids=pos_ids,
            neg_ids=neg_ids,
            source_ids=[r.get("source_id") if r.get("source_id") is not None else (r.get("meta") or {}).get("source_id") for r in rows],
            topic_fits=[r.get("topic_fit") if r.get("topic_fit") is not None else (r.get("meta") or {}).get("topic_fit") for r in rows],
            source_counts=[taste_model._extract_source_count(r) for r in rows],
            titles=[str(r.get("title") or r.get("hook_text") or "") for r in rows],
        )

    taste_raw_all = [taste_model.linear_score(state, vectors[i]) for i in range(len(rows))]
    taste_scores = np.zeros(len(rows), dtype=float)
    hybrid_scores = np.zeros(len(rows), dtype=float)

    history_hours: list[float] = []
    history_llm: list[float] = []
    history_taste: list[float] = []
    blend_w = float(state.get("blend_weight", taste_model.DEFAULT_BLEND_WEIGHT))

    for idx in order:
        row = rows[idx]
        cur_hours = float(row.get("hours_ago") or 0.0)
        raw_llm = float(row.get("llm_score") if row.get("llm_score") not in {None, ""} else 5.0)
        raw_t = taste_raw_all[idx]

        win_llm = [
            history_llm[j]
            for j in range(len(history_hours))
            if abs(history_hours[j] - cur_hours) <= interest.RANK_WINDOW_HOURS
        ][-interest.RANK_WINDOW_LIMIT:]
        win_taste = [
            history_taste[j]
            for j in range(len(history_hours))
            if abs(history_hours[j] - cur_hours) <= interest.RANK_WINDOW_HOURS
        ][-interest.RANK_WINDOW_LIMIT:]

        db_win = row.get("db_rank_window") or []
        effective_llm_win = db_win if len(db_win) >= len(win_llm) else (win_llm + [raw_llm])
        rank_score = interest.compute_rank_score(raw_llm, effective_llm_win)
        if meta_scores is not None:
            t_score = float(meta_scores[idx])
            taste_scores[idx] = t_score
            if force_blend:
                hybrid_scores[idx] = round(blend_w * rank_score + (1.0 - blend_w) * t_score, 4)
            else:
                hybrid_scores[idx] = taste_model.blend_hybrid_score(rank_score, t_score, state)
        else:
            t_pct = taste_model.taste_percentile(raw_t, win_taste + ([raw_t] if raw_t is not None else []))
            taste_scores[idx] = float(t_pct) if t_pct is not None else (float(raw_t) if raw_t is not None else 5.0)
            if force_blend and t_pct is not None:
                hybrid_scores[idx] = round(blend_w * rank_score + (1.0 - blend_w) * t_pct, 4)
            else:
                hybrid_scores[idx] = taste_model.blend_hybrid_score(rank_score, t_pct, state)

        history_hours.append(cur_hours)
        history_llm.append(raw_llm)
        if raw_t is not None:
            history_taste.append(float(raw_t))

    return taste_scores, hybrid_scores


def illustrative_cases(state: dict, bank: dict, rows: list[dict], vectors: np.ndarray,
                       features: list[dict], synthetic: bool, seed: int) -> list[dict]:
    cases = []
    window = state.get("window_z") or [0.0] * 20
    for position, name in enumerate(CASE_NAMES):
        matches = [i for i, row in enumerate(rows) if name.casefold() in row["title"].casefold()]
        if matches:
            index = matches[0]
            vector = vectors[index]
        elif synthetic:
            rng = np.random.default_rng(seed + 1000 + position)
            vector = rng.normal(0, 1, vectors.shape[1]).astype(np.float32)
            vector[0] = 2.0 if position in {0, 1, 4} else -2.0
        else:
            cases.append({"name": name, "score": None})
            continue
        z = taste_model.linear_score(state, vector)
        score = taste_model.taste_percentile(z, window) if z is not None else None
        cases.append({"name": name, "score": float(score) if score is not None else None})
    return cases


def make_figures(report: dict, y: np.ndarray, scores: dict[str, np.ndarray], curves: dict[str, dict],
                 state: dict, out: Path, synthetic: bool) -> bool:
    """Строит обязательные рисунки 8–11 (fig1..fig4) из единого замороженного прогона."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("Графики пропущены: установите matplotlib командой pip install -r backend/requirements-dev.txt")
        return False

    plt.rcParams.update({
        "font.family": "DejaVu Serif",
        "font.size": 10,
        "axes.grid": True,
        "grid.alpha": 0.25,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "figure.constrained_layout.use": True,
    })
    available = [name for name in scores if name in report["methods"]]

    def mark(figure):
        if synthetic:
            figure.suptitle("ДЕМО, синтетические данные — не результат эксперимента",
                            color="#8B0000", fontsize=11)

    # ---------- Рисунок 8 (fig1_distributions.png): распределения позитивов и негативов, включая logreg_stack_v2 ----------
    if "logreg_stack_v2" in available:
        dist_methods = [m for m in ("logreg_stack_v2", "taste_model", "hybrid", "llm") if m in available]
        n_rows = 2 if len(dist_methods) > 2 else 1
        n_cols = 2 if len(dist_methods) > 1 else 1
        fig, axes = plt.subplots(n_rows, n_cols, figsize=(11, 4.0 * n_rows), squeeze=False)
        flat_axes = axes.ravel()
        for ax, name in zip(flat_axes, dist_methods):
            sc = scores[name]
            bins = np.linspace(0, 10, 21)
            ax.hist(sc[y == 0], bins=bins, alpha=0.55, label=f"Отклонено (n={int((y == 0).sum())})",
                    color="#7F8C8D", edgecolor="white", hatch="..")
            ax.hist(sc[y == 1], bins=bins, alpha=0.72, label=f"Одобрено (n={int((y == 1).sum())})",
                    color=COLORS[name], edgecolor="white", hatch="//")
            op_th = report["methods"][name].get("operating_threshold")
            if op_th is not None:
                ax.axvline(op_th, color="#8B0000", linestyle="--", linewidth=1.2, label=f"Порог (dev 15%): {op_th:.2f}")
            ap_val = report["methods"][name]["pr_auc"]
            roc_val = report["methods"][name]["roc_auc"]
            ax.set_title(f"{METHOD_LABELS[name]}\nAP = {ap_val:.3f}, ROC-AUC = {roc_val:.3f}", fontsize=10)
            ax.set_xlabel("Оценка модели (шкала 0–10)")
            ax.set_ylabel("Число сюжетов")
            ax.set_xlim(0, 10)
            ax.legend(fontsize=8, frameon=True)
        for ax in flat_axes[len(dist_methods):]:
            ax.axis("off")
        fig.suptitle("Распределения оценок одобренных и отклонённых сюжетов на отложенной выборке (test, n = 53)", fontsize=11)
    else:
        distribution_methods = (["hybrid"] if "hybrid" in available else ["proposed"]) + (["llm"] if "llm" in available else [])
        fig, axes = plt.subplots(len(distribution_methods), 1, figsize=(9, 4 * len(distribution_methods)), squeeze=False)
        for axis, name in zip(axes[:, 0], distribution_methods):
            for label, title, hatch in ((1, "Позитивы", "//"), (0, "Негативы", "..")):
                axis.hist(scores[name][y == label], bins=np.linspace(0, 10, 21), alpha=0.55, label=title,
                          color=COLORS[name], hatch=hatch, edgecolor="white")
            axis.set(title=METHOD_LABELS[name], xlabel="Оценка интересности", ylabel="Число сюжетов", xlim=(0, 10))
            axis.legend()
    mark(fig)
    fig.savefig(out / "fig1_distributions.png", dpi=300)
    plt.close(fig)

    # ---------- Рисунок 9 (fig2_pr_curves.png): PR-кривые ВСЕХ методов на одинаковых строках + prevalence baseline ----------
    fig, axis = plt.subplots(figsize=(8.6, 6.2))
    prev = prevalence_baseline(y)
    for name in available:
        if name == "prevalence":
            continue
        curve = curves[name]
        lw = 2.4 if name in {"logreg_stack_v2", "proposed"} else 1.5
        ap = report["methods"][name]["pr_auc"]
        ci = report["methods"][name]["ci95"]["pr_auc"]
        axis.step(
            curve["curve_recall"],
            curve["curve_precision"],
            where="post",
            linestyle=DASHES[name],
            color=COLORS[name],
            linewidth=lw,
            label=f"{METHOD_LABELS[name]} (AP = {ap:.3f} [{ci[0]:.2f}..{ci[1]:.2f}])",
        )
        if name in {"logreg_stack_v2", "proposed"} and curve.get("ci_low"):
            axis.fill_between(curve["recall"], curve["ci_low"], curve["ci_high"], color=COLORS[name], alpha=0.12)
    axis.axhline(prev, color="#555555", linestyle=":", linewidth=1.4,
                 label=f"Базовый уровень (доля позитивов = {prev:.3f})")
    axis.set(
        title="Кривые Precision–Recall на отложенной выборке test (n = 53, 10 позитивов)",
        xlabel="Полнота (Recall)",
        ylabel="Точность (Precision)",
        xlim=(0.0, 1.0),
        ylim=(0.0, 1.04),
    )
    axis.legend(fontsize=8.2, loc="upper right", frameon=True)
    mark(fig)
    fig.savefig(out / "fig2_pr_curves.png", dpi=300)
    plt.close(fig)

    # ---------- Рисунок 10 (fig3_threshold_curves.png): 3 панели — Precision, FPR и Coverage/Recall от порога ----------
    fig, axes = plt.subplots(1, 3, figsize=(14.5, 4.6))
    thresholds = np.linspace(0, 10, 201)
    plot_methods = [m for m in available if m != "prevalence"]
    neg_cnt = max(1, int((y == 0).sum()))
    pos_cnt = max(1, int((y == 1).sum()))
    for name in plot_methods:
        sc = scores[name]
        prec_vals, fpr_vals, cov_vals, rec_vals = [], [], [], []
        for th in thresholds:
            sel = sc >= th
            prec_vals.append(float(y[sel].mean()) if sel.any() else np.nan)
            fpr_vals.append(float((sel & (y == 0)).sum()) / neg_cnt)
            cov_vals.append(float(sel.mean()))
            rec_vals.append(float((sel & (y == 1)).sum()) / pos_cnt)
        lw = 2.3 if name in {"logreg_stack_v2", "proposed"} else 1.4
        axes[0].plot(thresholds, prec_vals, DASHES[name], color=COLORS[name], linewidth=lw, label=METHOD_LABELS[name])
        axes[1].plot(thresholds, fpr_vals, DASHES[name], color=COLORS[name], linewidth=lw, label=METHOD_LABELS[name])
        axes[2].plot(thresholds, cov_vals, DASHES[name], color=COLORS[name], linewidth=lw, label=f"{METHOD_LABELS[name]} (охват)")
        if name in {"logreg_stack_v2", "proposed"}:
            axes[2].plot(thresholds, rec_vals, linestyle=":", color="#111111", linewidth=2.0,
                         label="logreg_stack_v2 (полнота / Recall)")
    axes[0].axhline(prev, color="#7F7F7F", linestyle=":", linewidth=1.0)
    axes[0].set(title="Точность (Precision) от порога", xlabel="Порог оценки (0–10)", ylabel="Precision", xlim=(0, 10), ylim=(0, 1.04))
    axes[1].set(title="Доля ложных срабатываний (FPR) от порога", xlabel="Порог оценки (0–10)", ylabel="FPR", xlim=(0, 10), ylim=(0, 1.04))
    axes[2].set(title="Охват и полнота (Coverage / Recall)", xlabel="Порог оценки (0–10)", ylabel="Доля сюжетов", xlim=(0, 10), ylim=(0, 1.04))
    axes[0].legend(fontsize=7.5, loc="lower right", frameon=True)
    axes[2].legend(fontsize=7.2, loc="upper right", frameon=True)
    fig.suptitle("Операционные характеристики моделей в зависимости от порога отбора (test, n = 53)", fontsize=11)
    mark(fig)
    fig.savefig(out / "fig3_threshold_curves.png", dpi=300)
    plt.close(fig)

    # ---------- Рисунок 11 (fig4_explanations.png): вклад признаков logreg_stack_v2 (веса и LOO ΔAP с 95% ДИ) ----------
    fig, axes = plt.subplots(1, 2, figsize=(14.2, 5.5))
    meta = state.get("meta_model") if isinstance(state, dict) else None
    loo = report.get("ablation_loo") or {}
    if isinstance(meta, dict) and meta.get("w") and loo:
        feats = list(meta["features"])
        w_vals = np.asarray(meta["w"], dtype=float)
        # Левая панель: стандартизованные коэффициенты мета-классификатора 2-го уровня
        order_w = np.argsort(np.abs(w_vals))
        y_pos = np.arange(len(feats))
        bar_colors = ["#1B4F72" if w_vals[i] >= 0 else "#C0392B" for i in order_w]
        axes[0].barh(y_pos, w_vals[order_w], color=bar_colors, alpha=0.85, edgecolor="white")
        axes[0].axvline(0, color="black", linewidth=0.9)
        axes[0].set_yticks(y_pos, [FEATURE_RU_LABELS.get(feats[i], feats[i]) for i in order_w], fontsize=8.8)
        for pos_i, fi in enumerate(order_w):
            v = w_vals[fi]
            ha = "left" if v >= 0 else "right"
            offset = 0.025 if v >= 0 else -0.025
            axes[0].text(v + offset, pos_i, f"{v:+.3f}", va="center", ha=ha, fontsize=8.4)
        axes[0].set_title("Стандартизованные веса 2-го уровня", fontsize=10)
        axes[0].set_xlabel("Коэффициент мета-классификатора")
        axes[0].set_xlim(min(-0.6, float(w_vals.min()) - 0.25), max(1.15, float(w_vals.max()) + 0.25))

        # Правая панель: изменение AP (ΔAP = AP_full − AP_without_feature) при исключении признака (LOO) с 95% ДИ
        loo_items = [
            ("knn_all", "Без kNN (top3_pos + margin)", loo.get("loo_no_knn_all")),
            ("knn_margin", "Без knn_margin", loo.get("loo_no_knn_margin")),
            ("top3_pos", "Без top3_pos", loo.get("loo_no_top3_pos")),
            ("source_prior", "Без source_prior", loo.get("loo_no_source_prior")),
            ("log_sources", "Без log_sources", loo.get("loo_no_log_sources")),
            ("topic_fit", "Без topic_fit", loo.get("loo_no_topic_fit")),
            ("z_lin", "Без z_lin", loo.get("loo_no_z_lin")),
            ("ad_flag", "Без ad_flag (0 сраб.)", loo.get("loo_no_ad_flag")),
        ]
        loo_items = [(k, lbl, d) for k, lbl, d in loo_items if d is not None]
        y_l = np.arange(len(loo_items))
        deltas = [d["delta_vs_full_stack"]["delta_ap"] for _, _, d in loo_items]
        ci_lo = [d["delta_vs_full_stack"]["delta_ap_ci95"][0] for _, _, d in loo_items]
        ci_hi = [d["delta_vs_full_stack"]["delta_ap_ci95"][1] for _, _, d in loo_items]
        err_low = [max(0.0, d - lo) for d, lo in zip(deltas, ci_lo)]
        err_hi = [max(0.0, hi - d) for d, hi in zip(deltas, ci_hi)]
        pt_colors = ["#1B4F72" if d > 0 else ("#7F8C8D" if abs(d) < 1e-6 else "#C0392B") for d in deltas]
        axes[1].axvline(0, color="black", linestyle="--", linewidth=0.9)
        axes[1].errorbar(deltas, y_l, xerr=[err_low, err_hi], fmt="o", color="#1B4F72",
                         ecolor="#5D6D7E", elinewidth=1.4, capsize=3.5, markersize=6)
        for yi, (d, c) in enumerate(zip(deltas, pt_colors)):
            axes[1].scatter([d], [yi], color=c, s=42, zorder=4)
            axes[1].text(ci_hi[yi] + 0.015, yi, f"{d:+.3f}", va="center", fontsize=8.4)
        axes[1].set_yticks(y_l, [lbl for _, lbl, _ in loo_items], fontsize=8.8)
        axes[1].invert_yaxis()
        axes[1].set_title("Leave-one-out абляция (ΔAP, 95% ДИ)", fontsize=10)
        axes[1].set_xlabel("ΔAP = AP(full) − AP(без признака)\n(> 0 — признак полезен)")
        axes[1].set_xlim(min(-0.25, min(ci_lo) - 0.06), max(0.35, max(ci_hi) + 0.18))
        fig.suptitle("Интерпретация признаков финальной модели logreg_stack_v2", fontsize=11)
    else:
        # Фолбэк для синтетического режима без LOO
        w_blend = float(state.get("blend_weight", 0.7))
        contributions = np.asarray([w_blend, 1.0 - w_blend])
        names = ["LLM перцентиль (rank_score)", "Модель вкуса"]
        axes[0].barh(names, contributions, color="#666666")
        axes[0].set(title="Компоненты оценки", xlabel="Вес", xlim=(0, 1.05))
        axes[1].axis("off")
    mark(fig)
    fig.savefig(out / "fig4_explanations.png", dpi=300, bbox_inches="tight")
    plt.close(fig)
    return True


def print_table(methods: dict) -> None:
    print(f"{'Метод':<34} {'PR-AUC':>7} {'ROC':>7} {'P@5':>6} {'P@10':>6} {'FPR@8':>7} {'Cov@8':>7} {'Brier':>7}")
    for name, values in methods.items():
        if values.get("status") == "н/д":
            print(f"{METHOD_LABELS.get(name, name):<34} {'н/д':>7}")
            continue
        print(
            f"{METHOD_LABELS.get(name, name):<34} {values['pr_auc']:>7.3f} {values['roc_auc']:>7.3f} "
            f"{values['precision_at_5']:>6.3f} {values['precision_at_10']:>6.3f} "
            f"{values['fpr_at_8']:>7.3f} {values['coverage_at_8']:>7.3f} {values['brier_score']:>7.4f}"
        )


def print_baselines_table(methods: dict, positive_rate: float, n_eval: int, n_dev: int) -> None:
    print(f"Оценка кросс-валидацией по расширяющемуся окну на dev (n_dev={n_dev}, n_val_oof={n_eval}, доля позитивов={positive_rate:.4f}):")
    print(f"{'Метод':<28} {'ROC-AUC (95% ДИ)':<24} {'AP (95% ДИ)':<24} {'P@5':>7} {'P@10':>7} {'Покрытие':>10}")
    for name in ("topic", "nws", "llm"):
        values = methods.get(name) or {}
        if values.get("status") == "н/д":
            print(f"{METHOD_LABELS[name]:<28} {'н/д':<24}")
            continue
        roc_ci = values["ci95"]["roc_auc"]
        pr_ci = values["ci95"]["pr_auc"]
        roc_str = f"{values['roc_auc']:.3f} [{roc_ci[0]:.3f}..{roc_ci[1]:.3f}]"
        pr_str = f"{values['pr_auc']:.3f} [{pr_ci[0]:.3f}..{pr_ci[1]:.3f}]"
        cov = f"{values.get('coverage_count', n_eval)}/{values.get('total_count', n_eval)}"
        print(f"{METHOD_LABELS[name]:<28} {roc_str:<24} {pr_str:<24} "
              f"{values['precision_at_5']:>7.3f} {values['precision_at_10']:>7.3f} {cov:>10}")


async def run_baselines(args: argparse.Namespace) -> None:
    """Шаг 1: оценка трёх бейзлайнов (topic, NWS, LLM) только на dev с расширяющимся окном по event_group."""
    if args.synthetic:
        all_rows, all_vectors, topic_vec = synthetic_data(args.seed)
        for idx, r in enumerate(all_rows):
            r["split"] = "dev" if idx < int(len(all_rows) * 0.7) else "test"
            r["event_group"] = str(r.get("group_id") or f"grp:{idx // 2}")
        db_topic = db_criteria = "синтетическая тема"
    elif args.frozen_bundle:
        all_rows, all_vectors, topic_vec, binfo = load_frozen_bundle(args.frozen_bundle)
        db_topic = binfo.get("project_topic", "")
        db_criteria = ""
    elif args.backup_dump:
        raw_rows = read_rows(args.data)
        all_rows, all_vectors, topic_vec, binfo = load_from_backup_dump(raw_rows, args.backup_dump, args.project_id)
        db_topic = binfo.get("project_topic", "")
        db_criteria = ""
    else:
        all_rows = read_rows(args.data)
        db_topic, db_criteria, db_topic_vec = (
            await enrich_rows_from_db(all_rows, args.project_id) if args.use_live_db else ("", "", None)
        )
        topic_text = args.topic or db_topic or next((str(row.get("topic") or "") for row in all_rows if row.get("topic")), "")
        if not topic_text and db_topic_vec is None:
            raise ValueError("Для topic baseline укажите --topic, поле topic в данных или --backup-dump")
        criteria_text = db_criteria or next((str(row.get("interest_criteria") or "") for row in all_rows if row.get("interest_criteria")), "")
        all_vectors, emb_topic, _ = await embed_real(all_rows, topic_text or "новости", criteria_text or topic_text or "новости", args.provider)
        topic_vec = db_topic_vec if db_topic_vec is not None and db_topic_vec.shape == emb_topic.shape else emb_topic

    has_splits = any(r.get("split") in {"dev", "test"} for r in all_rows)
    if has_splits:
        dev_mask = [r.get("split") == "dev" for r in all_rows]
        test_cids = {r["cluster_id"] for r in all_rows if r.get("split") == "test" and r.get("cluster_id") is not None}
    else:
        dev_mask = [True] * len(all_rows)
        test_cids = set()

    dev_indices = [i for i, keep in enumerate(dev_mask) if keep]
    dev_rows = [all_rows[i] for i in dev_indices]
    dev_vectors = all_vectors[dev_indices]
    assert not ({r["cluster_id"] for r in dev_rows if r.get("cluster_id") is not None} & test_cids), "Утечка cluster_id между dev и test"
    if len(dev_rows) < 20:
        raise ValueError("В выборке dev должно быть не менее 20 строк")

    folds = expanding_group_splits(dev_rows, n_splits=5)
    oof_indices = [i for fold in folds for i in fold["val_indices"]]
    y_dev = np.asarray([r["label"] for r in dev_rows], dtype=int)
    y_oof = y_dev[oof_indices]

    raw_scores: dict[str, np.ndarray] = {
        "topic": topic_scores(dev_vectors, topic_vec),
        "nws": nws_scores(dev_rows),
    }
    if args.llm_scores:
        llm_all = load_llm_scores(args.llm_scores, all_rows)
        for idx, d_idx in enumerate(dev_indices):
            dev_rows[idx]["llm_score"] = float(llm_all[d_idx])
    elif args.run_llm:
        llm_dev = await run_llm(dev_rows, db_topic or "новости", db_criteria or "новости", args.provider)
        for idx, val in enumerate(llm_dev):
            dev_rows[idx]["llm_score"] = float(val)

    llm_present = [i for i, r in enumerate(dev_rows) if r.get("llm_score") not in {None, ""}]
    if llm_present:
        raw_scores["llm"] = np.asarray(
            [float(r["llm_score"]) if r.get("llm_score") not in {None, ""} else np.nan for r in dev_rows],
            dtype=float,
        )

    boot_oof = make_paired_bootstrap_indices(y_oof, rows=[dev_rows[i] for i in oof_indices], seed=args.seed + 100)
    boot_full = make_paired_bootstrap_indices(y_dev, rows=dev_rows, seed=args.seed + 200)

    methods_oof: dict[str, dict] = {}
    methods_full: dict[str, dict] = {}
    for name in ("topic", "nws", "llm"):
        if name not in raw_scores:
            methods_oof[name] = {"status": "н/д", "reason": "Нет реальных LLM-оценок"}
            methods_full[name] = {"status": "н/д", "reason": "Нет реальных LLM-оценок"}
            continue
        vec = raw_scores[name]
        valid_full = [i for i in range(len(dev_rows)) if not np.isnan(vec[i])]
        valid_oof = [i for i in oof_indices if not np.isnan(vec[i])]
        if len(valid_oof) < 10 or len(np.unique(y_dev[valid_oof])) < 2:
            methods_oof[name] = {"status": "н/д", "reason": "Недостаточно покрытых примеров на dev"}
            continue

        oof_boot = boot_oof if len(valid_oof) == len(oof_indices) else None
        oof_res, _, _ = evaluate_with_bootstrap(y_dev[valid_oof], vec[valid_oof], 8.0, args.seed + 100, boot_indices=oof_boot)
        fold_rocs, fold_prs = [], []
        for fold in folds:
            f_idx = [i for i in fold["val_indices"] if not np.isnan(vec[i])]
            if f_idx and len(np.unique(y_dev[f_idx])) == 2:
                fold_rocs.append(roc_auc(y_dev[f_idx], vec[f_idx]))
                fold_prs.append(average_precision(y_dev[f_idx], vec[f_idx]))
        oof_res["fold_mean_roc_auc"] = float(np.mean(fold_rocs)) if fold_rocs else None
        oof_res["fold_mean_pr_auc"] = float(np.mean(fold_prs)) if fold_prs else None
        oof_res["coverage_count"] = len(valid_oof)
        oof_res["total_count"] = len(oof_indices)
        oof_res["coverage_ratio"] = round(len(valid_oof) / max(1, len(oof_indices)), 4)
        oof_res["positive_rate"] = round(float(y_dev[valid_oof].mean()), 4)
        methods_oof[name] = oof_res

        full_boot = boot_full if len(valid_full) == len(dev_rows) else None
        full_res, _, _ = evaluate_with_bootstrap(y_dev[valid_full], vec[valid_full], 8.0, args.seed + 200, boot_indices=full_boot)
        full_res["coverage_count"] = len(valid_full)
        full_res["total_count"] = len(dev_rows)
        full_res["coverage_ratio"] = round(len(valid_full) / max(1, len(dev_rows)), 4)
        full_res["positive_rate"] = round(float(y_dev[valid_full].mean()), 4)
        methods_full[name] = full_res

    report = {
        "evaluation_type": "оценка кросс-валидацией по расширяющемуся окну (только dev, test не использовался)",
        "parameters": {
            "data": args.data,
            "synthetic": args.synthetic,
            "seed": args.seed,
            "bootstrap_rounds": BOOTSTRAP_ROUNDS,
            "n_splits": len(folds),
            "split": "expanding temporal window on dev grouped by event_group; test strictly excluded",
            "bootstrap": "stratified event-grouped paired bootstrap (identical resampled indices across methods)",
        },
        "n_dev": len(dev_rows),
        "n_dev_positives": int(y_dev.sum()),
        "dev_positive_rate": round(float(y_dev.mean()), 4),
        "n_oof": len(oof_indices),
        "n_oof_positives": int(y_oof.sum()),
        "oof_positive_rate": round(float(y_oof.mean()), 4),
        "methods": methods_oof,
        "methods_dev_full": methods_full,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    out_file = args.out / "baselines_dev.json"
    out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print_baselines_table(methods_oof, float(y_oof.mean()), len(oof_indices), len(dev_rows))
    print(f"\nПо всей выборке dev (n={len(dev_rows)}, позитивов={int(y_dev.sum())}, доля={y_dev.mean():.4f}):")
    print_baselines_table(methods_full, float(y_dev.mean()), len(dev_rows), len(dev_rows))
    print(f"Метрики бейзлайнов на dev сохранены: {out_file}")


async def run_final(args: argparse.Namespace) -> None:
    """Единый замороженный финальный прогон: обучение на dev, парная оценка всех методов, калибровка, абляция, ресурсы и графики."""
    provenance: dict = {"git": _git_info(), "hardware_env": _hardware_env()}
    if args.synthetic:
        all_rows, all_vectors, topic_vec = synthetic_data(args.seed)
        rng = np.random.default_rng(args.seed + 77)
        for idx, r in enumerate(all_rows):
            r["split"] = "dev" if idx < int(len(all_rows) * 0.7) else "test"
            r["event_group"] = str(r.get("group_id") or f"grp:{idx // 2}")
            r["llm_score"] = min(10.0, max(1.0, 4.5 + 3.0 * int(r["label"]) + float(rng.normal(0, 1.2))))
        db_topic = db_criteria = "синтетическая тема"
        provenance["source"] = "synthetic"
        print(DEMO_WARNING)
    elif args.frozen_bundle:
        all_rows, all_vectors, topic_vec, binfo = load_frozen_bundle(args.frozen_bundle)
        db_topic = binfo.get("project_topic", "")
        db_criteria = ""
        provenance.update(binfo)
    elif args.backup_dump:
        csv_path = Path(args.data)
        raw_rows = read_rows(args.data)
        all_rows, all_vectors, topic_vec, binfo = load_from_backup_dump(raw_rows, args.backup_dump, args.project_id)
        db_topic = binfo.get("project_topic", "")
        db_criteria = ""
        binfo["csv_path"] = str(csv_path)
        binfo["csv_sha256"] = _sha256_file(csv_path)
        bundle_info = save_frozen_bundle(args.out, all_rows, all_vectors, topic_vec, binfo)
        provenance.update(bundle_info)
    else:
        csv_path = Path(args.data)
        all_rows = read_rows(args.data)
        provenance["source"] = "csv_live_db" if args.use_live_db else "csv_self_contained"
        provenance["csv_path"] = str(csv_path)
        provenance["csv_sha256"] = _sha256_file(csv_path)
        db_topic, db_criteria, db_topic_vec = (
            await enrich_rows_from_db(all_rows, args.project_id) if args.use_live_db else ("", "", None)
        )
        topic_text = args.topic or db_topic or next((str(row.get("topic") or "") for row in all_rows if row.get("topic")), "")
        if not topic_text and db_topic_vec is None:
            raise ValueError("Для topic baseline укажите --topic, поле topic в данных или --backup-dump")
        criteria_text = db_criteria or next((str(row.get("interest_criteria") or "") for row in all_rows if row.get("interest_criteria")), "")
        all_vectors, emb_topic, _ = await embed_real(all_rows, topic_text or "новости", criteria_text or topic_text or "новости", args.provider)
        topic_vec = db_topic_vec if db_topic_vec is not None and db_topic_vec.shape == emb_topic.shape else emb_topic

    has_splits = any(r.get("split") in {"dev", "test"} for r in all_rows)
    if has_splits:
        dev_indices = [i for i, r in enumerate(all_rows) if r.get("split") == "dev"]
        test_indices = [i for i, r in enumerate(all_rows) if r.get("split") == "test"]
    else:
        dev_indices, test_indices = grouped_temporal_split(all_rows, args.test_frac)

    dev_rows = [all_rows[i] for i in dev_indices]
    test_rows = [all_rows[i] for i in test_indices]
    dev_vectors = all_vectors[dev_indices]
    test_vectors = all_vectors[test_indices]

    taste_model.assert_no_leakage(dev_rows, test_rows)
    if len(dev_rows) < 20 or len(test_rows) < 20:
        raise ValueError("В выборках dev и test должно быть не менее 20 строк в каждой")

    if args.llm_scores:
        llm_all = load_llm_scores(args.llm_scores, all_rows)
        for i, val in enumerate(llm_all):
            all_rows[i]["llm_score"] = float(val)
    elif args.run_llm:
        llm_all = await run_llm(all_rows, db_topic or "новости", db_criteria or "новости", args.provider)
        for i, val in enumerate(llm_all):
            all_rows[i]["llm_score"] = float(val)

    # Запись метаданных разбиения и покрытия признаков в provenance
    dev_dates = sorted(str(r.get("published_at") or r.get("created_at") or "") for r in dev_rows)
    test_dates = sorted(str(r.get("published_at") or r.get("created_at") or "") for r in test_rows)
    dev_groups = {str(r.get("event_group") or r.get("cluster_id") or i) for i, r in enumerate(dev_rows)}
    test_groups = {str(r.get("event_group") or r.get("cluster_id") or i) for i, r in enumerate(test_rows)}
    dev_cids = {r.get("cluster_id") for r in dev_rows if r.get("cluster_id") is not None}
    test_cids = {r.get("cluster_id") for r in test_rows if r.get("cluster_id") is not None}
    provenance["splits"] = {
        "dev": {
            "n": len(dev_rows),
            "n_pos": int(sum(r["label"] for r in dev_rows)),
            "n_neg": int(sum(1 - r["label"] for r in dev_rows)),
            "prevalence": round(float(np.mean([r["label"] for r in dev_rows])), 4),
            "n_event_groups": len(dev_groups),
            "date_min": dev_dates[0] if dev_dates else None,
            "date_max": dev_dates[-1] if dev_dates else None,
        },
        "test": {
            "n": len(test_rows),
            "n_pos": int(sum(r["label"] for r in test_rows)),
            "n_neg": int(sum(1 - r["label"] for r in test_rows)),
            "prevalence": round(float(np.mean([r["label"] for r in test_rows])), 4),
            "n_event_groups": len(test_groups),
            "date_min": test_dates[0] if test_dates else None,
            "date_max": test_dates[-1] if test_dates else None,
        },
        "overlap_cluster_ids": len(dev_cids & test_cids),
        "overlap_event_groups": len(dev_groups & test_groups),
    }
    provenance["feature_coverage"] = {
        "source_id_dev": sum(1 for r in dev_rows if r.get("source_id") is not None),
        "source_id_test": sum(1 for r in test_rows if r.get("source_id") is not None),
        "topic_fit_explicit_dev": sum(1 for r in dev_rows if r.get("topic_fit_explicit")),
        "topic_fit_explicit_test": sum(1 for r in test_rows if r.get("topic_fit_explicit")),
        "nws_explicit_dev": sum(1 for r in dev_rows if r.get("nws_score") not in {None, ""}),
        "nws_explicit_test": sum(1 for r in test_rows if r.get("nws_score") not in {None, ""}),
        "llm_explicit_dev": sum(1 for r in dev_rows if r.get("llm_score") not in {None, ""}),
        "llm_explicit_test": sum(1 for r in test_rows if r.get("llm_score") not in {None, ""}),
    }

    # Обучение модели вкуса СТРОГО на dev
    dev_llm_scores = {
        i: float(r["llm_score"])
        for i, r in enumerate(dev_rows)
        if r.get("llm_score") not in {None, ""}
    }
    state = taste_model.fit_taste_model(dev_rows, dev_vectors, llm_scores=dev_llm_scores or None, seed=args.seed)

    combined_rows = dev_rows + test_rows
    combined_vectors = np.vstack([dev_vectors, test_vectors])
    n_dev = len(dev_rows)

    # 1. Финальная локальная модель (logreg_stack_v2)
    v2_all, _ = compute_hybrid_series(
        combined_rows, combined_vectors, state,
        bank_rows=dev_rows, bank_vectors=dev_vectors,
    )
    v2_unshrunk_test = predict_unshrunk_meta_scores(state, test_vectors, test_rows, dev_rows, dev_vectors)

    # 2. Прежняя локальная модель (taste_model: 1-й уровень + скользящий перцентиль) и прежний гибрид (LLM + перцентиль)
    state_v1 = dict(state)
    state_v1["meta_model"] = None
    state_v1["model_type"] = "logreg_l2"
    v1_all, hybrid_v1_all = compute_hybrid_series(
        combined_rows, combined_vectors, state_v1,
        force_blend=True,
    )

    train_scores_map: dict[str, np.ndarray] = {
        "logreg_stack_v2": v2_all[:n_dev],
        "taste_model": v1_all[:n_dev],
        "hybrid": hybrid_v1_all[:n_dev],
        "nws": nws_scores(dev_rows),
        "topic": topic_scores(dev_vectors, topic_vec),
        "prevalence": np.full(n_dev, 10.0 * float(np.mean([r["label"] for r in dev_rows])), dtype=float),
    }
    test_scores_map: dict[str, np.ndarray] = {
        "logreg_stack_v2": v2_all[n_dev:],
        "taste_model": v1_all[n_dev:],
        "hybrid": hybrid_v1_all[n_dev:],
        "nws": nws_scores(test_rows),
        "topic": topic_scores(test_vectors, topic_vec),
        "prevalence": np.full(len(test_rows), 10.0 * float(np.mean([r["label"] for r in dev_rows])), dtype=float),
    }
    if all(r.get("llm_score") not in {None, ""} for r in test_rows):
        train_scores_map["llm"] = np.asarray(
            [float(r["llm_score"]) if r.get("llm_score") not in {None, ""} else 5.0 for r in dev_rows],
            dtype=float,
        )
        test_scores_map["llm"] = np.asarray([float(r["llm_score"]) for r in test_rows], dtype=float)

    y_dev = np.asarray([r["label"] for r in dev_rows], dtype=int)
    y_test = np.asarray([r["label"] for r in test_rows], dtype=int)
    hybrid_train_cov = float((train_scores_map["hybrid"] >= 8.0).mean())
    target_op_cov = 0.15  # целевой бюджет отбора (верхние 15% потока на dev)

    # ЕДИНЫЕ парные бутстреп-индексы для ВСЕХ методов и ВСЕХ абляций!
    paired_boot_idx = make_paired_bootstrap_indices(y_test, rows=test_rows, rounds=BOOTSTRAP_ROUNDS, seed=args.seed)

    methods: dict[str, dict] = {}
    curves: dict[str, dict] = {}
    scores_out: dict[str, np.ndarray] = {}
    boot_map: dict[str, dict[str, np.ndarray]] = {}
    method_order = ("logreg_stack_v2", "taste_model", "hybrid", "llm", "nws", "topic", "prevalence")

    for name in method_order:
        if name not in test_scores_map:
            methods[name] = {"status": "н/д", "reason": "Нет реальных LLM-оценок"}
            continue
        same_thresh = 8.0 if name == "hybrid" else coverage_threshold(train_scores_map[name], hybrid_train_cov)
        op_thresh = coverage_threshold(train_scores_map[name], target_op_cov)
        scores_out[name] = test_scores_map[name]
        res, curve, boot_arrs = evaluate_with_bootstrap(
            y_test,
            test_scores_map[name],
            same_thresh,
            args.seed,
            boot_indices=paired_boot_idx,
            operating_threshold=op_thresh,
        )
        if name in {"logreg_stack_v2", "hybrid", "taste_model"}:
            res["stage"] = state["stage"]
            res["blend_weight"] = state["blend_weight"]
            res["C"] = state.get("C")
            res["thresholds_allowed"] = interest.thresholds_allowed(state)
            res["state_bytes"] = serialized_state_size(state)
        methods[name] = res
        curves[name] = curve
        boot_map[name] = boot_arrs

    # Парные разности относительно logreg_stack_v2 (идентичные бутстреп-индексы)
    ref_m = methods["logreg_stack_v2"]
    ref_b = boot_map["logreg_stack_v2"]
    for name in method_order:
        if name in boot_map:
            methods[name]["delta_vs_logreg_stack_v2"] = compute_paired_delta(
                ref_m, ref_b, methods[name], boot_map[name], ref_label="logreg_stack_v2"
            )

    # Полный бенчмарк ресурсов predict_taste_scores()
    full_resources = measure_full_taste_resources(
        state, test_rows, test_vectors, dev_rows, dev_vectors,
        runs=LATENCY_RUNS, seed=args.seed,
    )
    methods["logreg_stack_v2"].update({
        "latency_median_ms": full_resources["latency_median_ms"],
        "latency_p50_ms": full_resources["latency_p50_ms"],
        "latency_p95_ms": full_resources["latency_p95_ms"],
        "latency_p99_ms": full_resources["latency_p99_ms"],
        "latency_ci95": full_resources["latency_p50_ci95_ms"],
        "rss_peak_mb": full_resources["tracemalloc_peak_mb"],
        "tracemalloc_peak_mb": full_resources["tracemalloc_peak_mb"],
        "process_rss_mb": full_resources["process_rss_mb"],
        "state_bytes": full_resources["state_bytes"],
        "bank_bytes_float32": full_resources["bank_bytes_float32"],
    })

    # Калибровка (включая сырые вероятности logreg_stack_v2 до сжатия предохранителем и априорный бейзлайн)
    calibration_summary: dict[str, dict] = {
        "logreg_stack_v2_prod": compute_calibration(y_test, test_scores_map["logreg_stack_v2"] / 10.0),
        "prior_baseline": compute_calibration(y_test, np.full(len(y_test), float(y_dev.mean()))),
    }
    if v2_unshrunk_test is not None:
        calibration_summary["logreg_stack_v2_unshrunk"] = compute_calibration(y_test, v2_unshrunk_test / 10.0)
    for m_name in ("taste_model", "hybrid", "llm", "nws", "topic"):
        if m_name in test_scores_map:
            calibration_summary[m_name] = compute_calibration(y_test, test_scores_map[m_name] / 10.0)

    # Последовательная и Leave-One-Out абляция с парными Δ vs full_stack (и метриками dev/OOF!)
    seq_configs = (
        ("logreg_only", ("z_lin",)),
        ("logreg_knn", ("z_lin", "top3_pos", "knn_margin")),
        ("logreg_knn_meta", ("z_lin", "top3_pos", "knn_margin", "source_prior", "topic_fit", "log_sources")),
        ("full_stack", taste_model.META_FEATURE_NAMES),
    )
    loo_configs = (
        ("loo_no_z_lin", tuple(f for f in taste_model.META_FEATURE_NAMES if f != "z_lin")),
        ("loo_no_top3_pos", tuple(f for f in taste_model.META_FEATURE_NAMES if f != "top3_pos")),
        ("loo_no_knn_margin", tuple(f for f in taste_model.META_FEATURE_NAMES if f != "knn_margin")),
        ("loo_no_knn_all", tuple(f for f in taste_model.META_FEATURE_NAMES if f not in {"top3_pos", "knn_margin"})),
        ("loo_no_source_prior", tuple(f for f in taste_model.META_FEATURE_NAMES if f != "source_prior")),
        ("loo_no_topic_fit", tuple(f for f in taste_model.META_FEATURE_NAMES if f != "topic_fit")),
        ("loo_no_log_sources", tuple(f for f in taste_model.META_FEATURE_NAMES if f != "log_sources")),
        ("loo_no_ad_flag", tuple(f for f in taste_model.META_FEATURE_NAMES if f != "ad_flag")),
    )

    def _eval_ablation_suite(configs) -> tuple[dict[str, dict], dict[str, dict[str, np.ndarray]]]:
        res_map: dict[str, dict] = {}
        b_map: dict[str, dict[str, np.ndarray]] = {}
        for ab_name, ab_cols in configs:
            ab_state = taste_model.fit_taste_model(
                dev_rows, dev_vectors, llm_scores=dev_llm_scores or None,
                meta_feature_subset=ab_cols, seed=args.seed,
            )
            ab_all, _ = compute_hybrid_series(
                combined_rows, combined_vectors, ab_state,
                bank_rows=dev_rows, bank_vectors=dev_vectors,
            )
            ab_same_th = coverage_threshold(ab_all[:n_dev], hybrid_train_cov)
            ab_op_th = coverage_threshold(ab_all[:n_dev], target_op_cov)
            ab_res, _, ab_boot = evaluate_with_bootstrap(
                y_test, ab_all[n_dev:], ab_same_th, args.seed,
                boot_indices=paired_boot_idx, operating_threshold=ab_op_th,
            )
            ab_cv = (ab_state.get("metrics") or {}).get("cv") or {}
            ab_res["active_features"] = list(ab_cols)
            ab_res["dev_oof"] = {
                "cv_ap": ab_cv.get("pr_auc"),
                "cv_roc_auc": ab_cv.get("roc_auc"),
                "cv_roc_auc_ci95": ab_cv.get("roc_auc_ci"),
                "fold_mean_roc_auc": ab_cv.get("fold_mean_roc_auc"),
                "fold_mean_pr_auc": ab_cv.get("fold_mean_pr_auc"),
            }
            res_map[ab_name] = ab_res
            b_map[ab_name] = ab_boot
        return res_map, b_map

    ablation_seq, ab_seq_boot = _eval_ablation_suite(seq_configs)
    ablation_loo, ab_loo_boot = _eval_ablation_suite(loo_configs)
    full_ab_res = ablation_seq["full_stack"]
    full_ab_boot = ab_seq_boot["full_stack"]
    for ab_name in ablation_seq:
        ablation_seq[ab_name]["delta_vs_full_stack"] = compute_paired_delta(
            full_ab_res, full_ab_boot, ablation_seq[ab_name], ab_seq_boot[ab_name], ref_label="full_stack"
        )
    for ab_name in ablation_loo:
        ablation_loo[ab_name]["delta_vs_full_stack"] = compute_paired_delta(
            full_ab_res, full_ab_boot, ablation_loo[ab_name], ab_loo_boot[ab_name], ref_label="full_stack"
        )

    # Анализ ошибок (топ ложных срабатываний и ложных пропусков logreg_stack_v2 на test)
    v2_test = test_scores_map["logreg_stack_v2"]
    neg_order = sorted([i for i in range(len(test_rows)) if y_test[i] == 0], key=lambda i: -v2_test[i])
    pos_order = sorted([i for i in range(len(test_rows)) if y_test[i] == 1], key=lambda i: v2_test[i])
    error_analysis = {
        "top_false_positives": [
            {
                "cluster_id": test_rows[i].get("cluster_id"),
                "title": test_rows[i]["title"],
                "score_v2": round(float(v2_test[i]), 4),
                "score_llm": round(float(test_scores_map["llm"][i]), 4) if "llm" in test_scores_map else None,
                "source_count": int(test_rows[i]["source_count"]),
                "topic_fit": round(float(test_rows[i]["topic_fit"]), 4),
                "notes": test_rows[i].get("notes", ""),
            }
            for i in neg_order[:5]
        ],
        "hardest_false_negatives": [
            {
                "cluster_id": test_rows[i].get("cluster_id"),
                "title": test_rows[i]["title"],
                "score_v2": round(float(v2_test[i]), 4),
                "score_llm": round(float(test_scores_map["llm"][i]), 4) if "llm" in test_scores_map else None,
                "source_count": int(test_rows[i]["source_count"]),
                "topic_fit": round(float(test_rows[i]["topic_fit"]), 4),
                "notes": test_rows[i].get("notes", ""),
            }
            for i in pos_order[:5]
        ],
    }

    scored_cases = []
    for name in CASE_NAMES:
        matches = [i for i, r in enumerate(combined_rows) if name.casefold() in r["title"].casefold()]
        if matches:
            scored_cases.append({"name": name, "score": float(v2_all[matches[0]])})
        else:
            scored_cases.append({"name": name, "score": None})

    # Экспорт поэлементных предсказаний на test
    args.out.mkdir(parents=True, exist_ok=True)
    per_item_rows = []
    for i, r in enumerate(test_rows):
        rec = {
            "cluster_id": r.get("cluster_id"),
            "published_at": r.get("published_at"),
            "event_group": r.get("event_group"),
            "title": r["title"],
            "label": int(r["label"]),
            "source_count": int(r["source_count"]),
            "source_id": r.get("source_id"),
            "topic_fit": round(float(r["topic_fit"]), 4),
            "logreg_stack_v2": round(float(test_scores_map["logreg_stack_v2"][i]), 4),
            "logreg_stack_v2_unshrunk": round(float(v2_unshrunk_test[i]), 4) if v2_unshrunk_test is not None else None,
            "taste_model": round(float(test_scores_map["taste_model"][i]), 4),
            "hybrid": round(float(test_scores_map["hybrid"][i]), 4),
            "llm": round(float(test_scores_map["llm"][i]), 4) if "llm" in test_scores_map else None,
            "nws": round(float(test_scores_map["nws"][i]), 4),
            "topic": round(float(test_scores_map["topic"][i]), 4),
        }
        per_item_rows.append(rec)
    pred_csv = args.out / "per_item_predictions.csv"
    with pred_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(per_item_rows[0].keys()))
        writer.writeheader()
        writer.writerows(per_item_rows)

    cv_info = (state.get("metrics") or {}).get("cv") or {}
    meta_weights = (
        dict(zip(state["meta_model"]["features"], state["meta_model"]["w"]))
        if isinstance(state.get("meta_model"), dict) and state["meta_model"].get("w")
        else {}
    )
    report = {
        "evaluation_type": "отложенная выборка test (единый замороженный воспроизводимый прогон, модель зафиксирована на dev)",
        "provenance": provenance,
        "parameters": {
            "data": args.data,
            "backup_dump": str(args.backup_dump) if args.backup_dump else None,
            "frozen_bundle": str(args.frozen_bundle) if args.frozen_bundle else None,
            "use_live_db": bool(args.use_live_db),
            "synthetic": args.synthetic,
            "seed": args.seed,
            "bootstrap_rounds": BOOTSTRAP_ROUNDS,
            "bootstrap_method": "stratified event-grouped paired bootstrap (identical resampled indices across all methods & ablations)",
            "latency_runs": LATENCY_RUNS,
            "split": "strict temporal holdout (dev -> test) without cluster_id or event_group overlap",
            "operating_target_coverage_dev": target_op_cov,
            "metrics_definition": "AP = tie-aware step-function Average Precision (== sklearn average_precision_score); pr_auc_trapezoid reported separately; P@K = tie-aware expected precision@K",
        },
        "warning": DEMO_WARNING if args.synthetic else None,
        "n_rows": len(combined_rows),
        "n_train": len(dev_rows),
        "n_train_positives": int(y_dev.sum()),
        "train_positive_rate": round(float(y_dev.mean()), 4),
        "n_test": len(test_rows),
        "n_test_positives": int(y_test.sum()),
        "test_positive_rate": round(float(y_test.mean()), 4),
        "hybrid_train_coverage_at_8": hybrid_train_cov,
        "taste_model_dev_cv": {
            "stage": state["stage"],
            "model_type": state.get("model_type"),
            "C": state.get("C"),
            "blend_weight": state["blend_weight"],
            "cv_roc_auc": cv_info.get("roc_auc"),
            "cv_roc_auc_ci95": cv_info.get("roc_auc_ci"),
            "cv_pr_auc": cv_info.get("pr_auc"),
            "cv_pr_auc_ci95": cv_info.get("pr_auc_ci"),
            "fold_mean_roc_auc": cv_info.get("fold_mean_roc_auc"),
            "fold_mean_pr_auc": cv_info.get("fold_mean_pr_auc"),
            "n_folds": cv_info.get("n_folds"),
            "thresholds_allowed": interest.thresholds_allowed(state),
            "safety_fuse_triggered": bool((cv_info.get("roc_auc_ci") or [1.0])[0] <= 0.5),
            "meta_feature_weights": meta_weights,
            "state_bytes": serialized_state_size(state),
        },
        "resource_benchmark_full_predict_taste_scores": full_resources,
        "memory_measurement": "tracemalloc_peak_mb — пиковый прирост Python-аллокаций; process_rss_mb — рабочий набор процесса ОС",
        "methods": methods,
        "calibration": calibration_summary,
        "ablation": ablation_seq,
        "ablation_loo": ablation_loo,
        "error_analysis": error_analysis,
        "per_item_predictions_file": pred_csv.name,
        "illustrative_cases": scored_cases,
        "case_note": "Именованные кейсы только иллюстрируют ось решения.",
    }
    (args.out / "metrics.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"Отложенная выборка test: dev={len(dev_rows)} (позитивов={int(y_dev.sum())}), "
          f"test={len(test_rows)} (позитивов={int(y_test.sum())}, доля={y_test.mean():.4f}).")
    print_table(methods)
    print("\nПоследовательная абляция (test, парная ΔAP относительно full_stack):")
    print(f"{'Конфигурация':<20} {'CV_ROC':>7} {'AP':>7} {'ROC':>7} {'P@5':>6} {'P@10':>6} {'ΔAP (full-cfg)':>22}")
    for ab_name, ab_res in ablation_seq.items():
        d = ab_res["delta_vs_full_stack"]
        d_str = f"{d['delta_ap']:+.3f} [{d['delta_ap_ci95'][0]:+.3f},{d['delta_ap_ci95'][1]:+.3f}]"
        cv_r = ab_res["dev_oof"].get("cv_roc_auc") or 0.0
        print(f"{ab_name:<20} {cv_r:7.3f} {ab_res['pr_auc']:7.3f} {ab_res['roc_auc']:7.3f} "
              f"{ab_res['precision_at_5']:6.3f} {ab_res['precision_at_10']:6.3f} {d_str:>22}")
    print("\nLeave-one-out абляция (test, ΔAP = AP_full − AP_without):")
    for ab_name, ab_res in ablation_loo.items():
        d = ab_res["delta_vs_full_stack"]
        d_str = f"{d['delta_ap']:+.3f} [{d['delta_ap_ci95'][0]:+.3f},{d['delta_ap_ci95'][1]:+.3f}]"
        print(f"  {ab_name:<22} AP={ab_res['pr_auc']:.3f} ROC={ab_res['roc_auc']:.3f} ΔAP={d_str}")
    if not args.no_figures:
        if make_figures(report, y_test, scores_out, curves, state, args.out, args.synthetic):
            print(f"Графики сохранены в {args.out}")
    print(f"Метрики сохранены: {args.out / 'metrics.json'}")


async def run(args: argparse.Namespace) -> None:
    if getattr(args, "baselines", False):
        await run_baselines(args)
        return
    if getattr(args, "final", False):
        await run_final(args)
        return
    if not 0.05 <= args.test_frac <= 0.5:
        raise ValueError("--test-frac должен быть от 0.05 до 0.5")
    if args.synthetic:
        rows, vectors, topic = synthetic_data(args.seed)
        criteria = topic.copy()
        topic_text = criteria_text = "синтетическая тема"
        labeled_test_count = 0
        print(DEMO_WARNING)
    else:
        rows = read_rows(args.data)
        labeled_rows = read_rows(str(args.labeled_test)) if args.labeled_test else []
        labeled_test_count = len(labeled_rows)
        if labeled_rows:
            test_cids = {r["cluster_id"] for r in labeled_rows if r.get("cluster_id") is not None}
            test_titles = {r["title"].casefold() for r in labeled_rows}
            newest_test_hours = max(float(r["hours_ago"]) for r in labeled_rows)
            rows = [
                r for r in rows
                if (r.get("cluster_id") is None or r["cluster_id"] not in test_cids)
                and r["title"].casefold() not in test_titles
                and (r["source_kind"].startswith("reference_") or float(r["hours_ago"]) >= newest_test_hours)
            ] + labeled_rows
        topic_text = args.topic or next((str(row.get("topic") or "") for row in rows if row.get("topic")), "")
        if not topic_text:
            raise ValueError("Для topic baseline укажите --topic или поле topic в данных")
        criteria_text = next((str(row.get("interest_criteria") or "") for row in rows if row.get("interest_criteria")), "")
        vectors, topic, criteria = await embed_real(rows, topic_text, criteria_text or topic_text, args.provider)
    features = [feature_row(row, vectors[i], criteria) for i, row in enumerate(rows)]
    case_indices = {i for i, row in enumerate(rows) if any(name.casefold() in row["title"].casefold() for name in CASE_NAMES)}
    if labeled_test_count:
        split_at = len(rows) - labeled_test_count
        train_ids = [i for i in range(split_at) if i not in case_indices]
        test_ids = [i for i in range(split_at, len(rows)) if i not in case_indices]
        if len(test_ids) < 20:
            raise ValueError("В размеченном тестовом наборе после фильтра кейсов должно быть не менее 20 строк")
    else:
        metric_indices = [i for i in range(len(rows)) if i not in case_indices and rows[i]["source_kind"] not in {"stream_unlabeled", "auto_published"}]
        metric_rows = [rows[i] for i in metric_indices]
        if len(metric_rows) < 20:
            raise ValueError("После исключения PU-примеров и иллюстративных кейсов осталось менее 20 строк")
        train_local, test_local = grouped_temporal_split(metric_rows, args.test_frac)
        train_ids = [metric_indices[i] for i in train_local]
        test_ids = [metric_indices[i] for i in test_local]
        oldest_train = min(rows[i]["hours_ago"] for i in train_ids)
        train_ids += [i for i in range(len(rows)) if i not in case_indices and rows[i]["source_kind"] in {"stream_unlabeled", "auto_published"}
                      and rows[i]["hours_ago"] >= oldest_train]
    train_rows = [rows[i] for i in train_ids]
    test_rows = [rows[i] for i in test_ids]
    train_vectors, test_vectors = vectors[train_ids], vectors[test_ids]
    train_features = [features[i] for i in train_ids]
    test_features = [features[i] for i in test_ids]
    bank = make_bank(train_rows, train_vectors)
    y_test = np.asarray([row["label"] for row in test_rows], dtype=int)
    scores: dict[str, np.ndarray] = {}
    curves: dict[str, dict] = {}
    methods: dict[str, dict] = {}
    states: dict[str, dict] = {}
    boot_idx = make_paired_bootstrap_indices(y_test, rows=test_rows, rounds=BOOTSTRAP_ROUNDS, seed=args.seed)

    variants = [("proposed", None)]
    for name, _ in variants:
        state = taste_model.fit_taste_model(train_rows, train_vectors, seed=args.seed)
        states[name] = state
        train_score = model_scores(state, bank, train_rows, train_vectors, train_features)
        test_score = model_scores(state, bank, test_rows, test_vectors, test_features)
        scores[name] = test_score
        methods[name], curves[name], _ = evaluate_with_bootstrap(y_test, test_score, 8.0, args.seed, boot_indices=boot_idx)
        methods[name]["stage"] = state["stage"]
        if name == "proposed":
            proposed_train_coverage = float((train_score >= 8).mean())
            methods[name].update(measure_resources(state, bank, test_rows, test_vectors, test_features))

    baseline_train = {"nws": nws_scores(train_rows), "topic": topic_scores(train_vectors, topic)}
    baseline_test = {"nws": nws_scores(test_rows), "topic": topic_scores(test_vectors, topic)}
    llm_scores = None
    if args.llm_scores:
        llm_scores = load_llm_scores(args.llm_scores, rows)
    elif args.run_llm:
        llm_scores = await run_llm(rows, topic_text, criteria_text or topic_text, args.provider)
    elif all(rows[i].get("llm_score") not in {None, ""} for i in test_ids):
        llm_test = np.asarray([float(rows[i]["llm_score"]) for i in test_ids], dtype=float)
        llm_train = np.asarray(
            [float(rows[i]["llm_score"]) if rows[i].get("llm_score") not in {None, ""} else float(np.median(llm_test)) for i in train_ids],
            dtype=float,
        )
        baseline_train["llm"] = llm_train
        baseline_test["llm"] = llm_test
    if llm_scores is not None:
        baseline_train["llm"] = llm_scores[train_ids]
        baseline_test["llm"] = llm_scores[test_ids]
    for name in ("nws", "topic", "llm"):
        if name not in baseline_test:
            methods[name] = {"status": "н/д", "reason": "Нет реальных LLM-оценок; используйте --llm-scores или --run-llm"}
            continue
        threshold = coverage_threshold(baseline_train[name], proposed_train_coverage)
        scores[name] = baseline_test[name]
        methods[name], curves[name], _ = evaluate_with_bootstrap(y_test, scores[name], threshold, args.seed, boot_indices=boot_idx)

    report = {
        "parameters": {
            "data": args.data, "synthetic": args.synthetic, "test_frac": args.test_frac, "seed": args.seed,
            "ablate": args.ablate, "bootstrap_rounds": BOOTSTRAP_ROUNDS, "latency_runs": LATENCY_RUNS,
            "split": "grouped temporal by cluster_id; thresholds fitted on train only", "provider": args.provider,
        },
        "warning": DEMO_WARNING if args.synthetic else None,
        "n_rows": len(rows), "n_train": len(train_rows), "n_test": len(test_rows),
        "proposed_train_coverage_at_8": proposed_train_coverage,
        "memory_measurement": "rss_peak_mb — пиковый прирост Python-аллокаций по tracemalloc, не RSS всего процесса",
        "methods": methods, "illustrative_cases": [],
        "case_note": "Именованные кейсы только иллюстрируют ось решения; они исключены из train, test и агрегированных метрик.",
    }
    report["illustrative_cases"] = illustrative_cases(states["proposed"], bank, rows, vectors, features, args.synthetic, args.seed)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "metrics.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"Групповое временное разбиение: train={len(train_rows)}, test={len(test_rows)}; дубли одного cluster_id не пересекаются.")
    print("Именованные кейсы — только иллюстрация; в обучение, подбор порогов и метрики не входят.")
    print_table(methods)
    if not args.no_figures:
        if make_figures(report, y_test, scores, curves, states["proposed"], args.out, args.synthetic):
            print(f"Графики сохранены в {args.out}")
    print(f"Метрики сохранены: {args.out / 'metrics.json'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=False)
    source.add_argument("--data", help="CSV/JSONL с title, label, source_kind и признаками; «-» для stdin")
    source.add_argument("--synthetic", action="store_true", help="детерминированный демонстрационный набор")
    parser.add_argument("--backup-dump", type=Path, help="замороженный SQL-дамп PostgreSQL (.sql.gz) для самодостаточного воспроизведения")
    parser.add_argument("--frozen-bundle", type=Path, help="каталог с frozen_dataset_179.jsonl и frozen_embeddings_179.npz")
    parser.add_argument("--use-live-db", action="store_true", help="явно разрешить догрузку признаков из живой БД (по умолчанию выключено)")
    parser.add_argument("--baselines", action="store_true", help="Шаг 1: оценка бейзлайнов (topic, NWS, LLM) только на dev")
    parser.add_argument("--final", action="store_true", help="Шаг 5: однократная финальная оценка на отложенном test")
    parser.add_argument("--project-id", type=int, default=1, help="ID проекта в БД/дампе для подгрузки темы и оценок")
    parser.add_argument("--test-frac", type=float, default=0.2)
    parser.add_argument("--labeled-test", type=Path, help="размеченный вручную тестовый JSONL/CSV")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=Path("docs/thesis_figures"))
    parser.add_argument("--ablate", nargs="*", choices=["anchor", "knn", "taste_only"], default=[])
    llm = parser.add_mutually_exclusive_group()
    llm.add_argument("--llm-scores", type=Path, help="JSONL с реальными оценками LLM: title и score")
    llm.add_argument("--run-llm", action="store_true", help="выполнить реальные вызовы текущего промпта interest.py")
    parser.add_argument("--provider", help="переопределить LLM_PROVIDER для эмбеддингов и --run-llm")
    parser.add_argument("--topic", help="тема проекта, если её нет в данных")
    parser.add_argument("--no-figures", action="store_true", help="не строить PNG и не импортировать matplotlib")
    args = parser.parse_args()
    if not args.data and not args.synthetic and not args.frozen_bundle:
        default_csv = Path("sample_data/labeling_project1_labeled.csv")
        if (args.baselines or args.final) and default_csv.is_file():
            args.data = str(default_csv)
        else:
            parser.error("Укажите --data, --frozen-bundle или --synthetic")
    try:
        asyncio.run(run(args))
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Ошибка оценки: {exc}") from exc


if __name__ == "__main__":
    main()
