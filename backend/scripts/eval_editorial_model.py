"""Отложенная оценка локальной редакционной модели на numpy, без scikit-learn.

  python backend/scripts/eval_editorial_model.py --synthetic --out docs/thesis_figures
  python backend/scripts/eval_editorial_model.py --data editorial.jsonl --out docs/thesis_figures

Для реальных данных эмбеддинги создаёт выбранный provider. LLM-бейзлайн доступен только через --llm-scores
или явный --run-llm; без оценок он обозначается «н/д». Синтетический прогон не измеряет качество на реальных данных.
"""
import argparse
import asyncio
import csv
import io
import json
import os
import sys
import time
import tracemalloc
from collections import defaultdict, deque
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.pipeline.editorial_model import FEATURE_NAMES, anchor_features, score_features, serialized_state_size, train_model  # noqa: E402
from app.pipeline.editorial_model import FEATURE_LABELS, average_precision, roc_auc  # noqa: E402
from app.pipeline import interest, scoring, taste_model  # noqa: E402

BOOTSTRAP_ROUNDS = 1000
LATENCY_RUNS = 1000
CASE_NAMES = ("Gemini 4", "Canva", "Opera", "Qwen 4.8", "my-list", "ai-bro", "OpenClaw")
SOURCE_KINDS = {
    "reference_channel", "reference_ad", "reference_weak", "editor_approved", "editor_rejected",
    "stream_unlabeled", "auto_published",
}
METHOD_LABELS = {
    "proposed": "Предложенная модель", "anchor": "Без anchor", "knn": "Без kNN", "taste_only": "Только этап A",
    "hybrid": "Гибридный отбор (hybrid)", "taste_model": "Модель вкуса (LogReg)",
    "nws": "NWS (clusters.score)", "topic": "Косинус с темой", "llm": "LLM-судья (clusters.interest)",
}
COLORS = {
    "proposed": "#222222", "anchor": "#0072B2", "knn": "#D55E00", "taste_only": "#009E73",
    "hybrid": "#D71921", "taste_model": "#009E73",
    "nws": "#CC79A7", "topic": "#56B4E9", "llm": "#E69F00",
}
DASHES = {
    "proposed": "-", "anchor": "--", "knn": "-.", "taste_only": ":",
    "hybrid": "-", "taste_model": "--", "nws": "--", "topic": "-.", "llm": ":",
}
DEMO_WARNING = "СИНТЕТИЧЕСКИЙ демо-прогон — не реальная оценка качества"


def _number(row: dict, key: str, default: float) -> float:
    try:
        return float(str(row.get(key, default)).replace(",", "."))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Поле {key} должно быть числом: {row.get(key)!r}") from exc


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
        rows.append({
            **row,
            "title": str(row["title"]).strip(),
            "label": int(row["label"]),
            "source_kind": kind,
            "hours_ago": _number(row, "hours_ago", 0),
            "source_count": max(0, int(_number(row, "source_count", 1))),
            "recent_items": max(0, int(_number(row, "recent_items", 0))),
            "topic_fit": min(1.0, max(0.0, _number(row, "topic_fit", 0.5))),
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
    """Подгружает реальные clusters.score (NWS), clusters.interest (LLM) и тему проекта из БД, если она доступна."""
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
                """SELECT c.id, c.score, c.interest, c.interest_model, c.created_at,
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
                "cluster_id": None if reference else f"synthetic:{group}", "group_id": f"synthetic:{group}",
                "source_count": 1 + (group % 7 if label else group % 3), "recent_items": group % 5 if label else group % 2,
                "topic_fit": min(1.0, max(0.0, 0.62 + 0.22 * label + float(rng.normal(0, 0.12)))),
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
        groups[str(row["cluster_id"] or row.get("group_id") or f"row:{index}")].append(index)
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
    return {
        "vectors": np.asarray(vectors, dtype=np.float32), "labels": [row["label"] for row in rows],
        "source_kinds": [row["source_kind"] for row in rows], "hooks": [row["title"] for row in rows],
        "cluster_ids": [row["cluster_id"] for row in rows],
    }


def model_scores(state: dict, bank: dict, rows: list[dict], vectors: np.ndarray, features: list[dict]) -> np.ndarray:
    return np.asarray([score_features(state, bank, vectors[i], features[i])[0] for i in range(len(rows))], dtype=float)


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
    topic_unit = topic / max(float(np.linalg.norm(topic)), 1e-12)
    return 10 * np.maximum(0.0, unit @ topic_unit)


def pr_curve(y: np.ndarray, scores: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    positives = int(y.sum())
    if not positives:
        return np.asarray([0.0, 1.0]), np.asarray([1.0, 0.0])
    order = np.argsort(-scores, kind="stable")
    sorted_scores = scores[order]
    sorted_y = y[order]
    ends = np.flatnonzero(np.r_[sorted_scores[1:] != sorted_scores[:-1], True])
    hits = np.cumsum(sorted_y)[ends]
    recall = hits / positives
    precision = hits / (ends + 1)
    return np.r_[0.0, recall], np.r_[1.0, precision]


def point_metrics(y: np.ndarray, scores: np.ndarray, same_threshold: float) -> dict:
    selected = scores >= 8
    same = scores >= same_threshold
    order = np.argsort(-scores, kind="stable")
    negatives = max(1, int((y == 0).sum()))
    return {
        "pr_auc": average_precision(y, scores), "roc_auc": roc_auc(y, scores),
        "precision_at_5": float(y[order[:5]].mean()), "precision_at_10": float(y[order[:10]].mean()),
        "precision_at_8": float(y[selected].mean()) if selected.any() else 0.0,
        "fpr_at_8": float((selected & (y == 0)).sum()) / negatives,
        "fpr_same_coverage": float((same & (y == 0)).sum()) / negatives,
        "coverage_at_8": float(selected.mean()), "coverage_same": float(same.mean()),
    }


def evaluate_with_bootstrap(y: np.ndarray, scores: np.ndarray, same_threshold: float, seed: int) -> tuple[dict, dict]:
    metric_names = list(point_metrics(y, scores, same_threshold))
    samples = {name: [] for name in metric_names}
    grid = np.linspace(0, 1, 41)
    curves = []
    rng = np.random.default_rng(seed)
    for _ in range(BOOTSTRAP_ROUNDS):
        indices = rng.integers(0, len(y), len(y))
        sampled_y = y[indices]
        if len(np.unique(sampled_y)) < 2:
            continue
        values = point_metrics(sampled_y, scores[indices], same_threshold)
        for name in metric_names:
            samples[name].append(values[name])
        recall, precision = pr_curve(sampled_y, scores[indices])
        curves.append(np.interp(grid, recall, precision))
    point = point_metrics(y, scores, same_threshold)
    result = {name: float(value) for name, value in point.items()}
    result["ci95"] = {
        name: [float(value) for value in np.percentile(values, [2.5, 97.5])] if values else [0.0, 0.0]
        for name, values in samples.items()
    }
    result["n_test"] = len(y)
    result["same_coverage_threshold"] = float(same_threshold)
    curve = {"recall": grid.tolist(), "ci_low": np.percentile(curves, 2.5, axis=0).tolist(),
             "ci_high": np.percentile(curves, 97.5, axis=0).tolist()} if curves else {}
    recall, precision = pr_curve(y, scores)
    curve.update({"curve_recall": recall.tolist(), "curve_precision": precision.tolist()})
    return result, curve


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


def measure_resources(state: dict, bank: dict, rows: list[dict], vectors: np.ndarray, features: list[dict]) -> dict:
    latencies = []
    tracemalloc.start()
    for run in range(LATENCY_RUNS):
        index = run % len(rows)
        started = time.perf_counter_ns()
        score_features(state, bank, vectors[index], features[index])
        latencies.append((time.perf_counter_ns() - started) / 1_000_000)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "latency_median_ms": float(np.median(latencies)),
        "latency_ci95": [float(value) for value in np.percentile(latencies, [2.5, 97.5])],
        "rss_peak_mb": peak / (1024 * 1024), "tracemalloc_peak_mb": peak / (1024 * 1024),
        "bank_bytes": int(np.asarray(bank["vectors"], dtype=np.float32).nbytes), "state_bytes": serialized_state_size(state),
    }


def illustrative_cases(state: dict, bank: dict, rows: list[dict], vectors: np.ndarray,
                       features: list[dict], synthetic: bool, seed: int) -> list[dict]:
    cases = []
    for position, name in enumerate(CASE_NAMES):
        matches = [i for i, row in enumerate(rows) if name.casefold() in row["title"].casefold()]
        if matches:
            index = matches[0]
            vector, feats = vectors[index], features[index]
        elif synthetic:
            rng = np.random.default_rng(seed + 1000 + position)
            vector = rng.normal(0, 1, vectors.shape[1]).astype(np.float32)
            vector[0] = 2.0 if position in {0, 1, 4} else -2.0
            row = {"title": name, "source_count": 2, "recent_items": 1, "topic_fit": 0.6}
            feats = feature_row(row, vector, np.asarray(state.get("criteria_vector") or vector))
        else:
            cases.append({"name": name, "score": None})
            continue
        score, _ = score_features(state, bank, vector, feats)
        cases.append({"name": name, "score": float(score)})
    return cases


def make_figures(report: dict, y: np.ndarray, scores: dict[str, np.ndarray], curves: dict[str, dict],
                 state: dict, out: Path, synthetic: bool) -> bool:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("Графики пропущены: установите matplotlib командой pip install -r backend/requirements-dev.txt")
        return False
    plt.rcParams.update({"font.family": "serif", "font.size": 10, "axes.grid": True, "grid.alpha": 0.25,
                         "figure.constrained_layout.use": True})
    available = [name for name in scores if name in report["methods"]]

    def mark(figure):
        if synthetic:
            figure.suptitle("ДЕМО, синтетические данные — не результат эксперимента",
                            color="#8B0000", fontsize=11)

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

    fig, axis = plt.subplots(figsize=(8, 6))
    for name in available:
        curve = curves[name]
        axis.plot(curve["curve_recall"], curve["curve_precision"], DASHES[name], color=COLORS[name],
                  label=f"{METHOD_LABELS[name]} (AP={report['methods'][name]['pr_auc']:.3f})")
        if curve.get("ci_low"):
            axis.fill_between(curve["recall"], curve["ci_low"], curve["ci_high"], color=COLORS[name], alpha=0.10)
    axis.set(title="Precision–Recall на отложенной выборке (95% ДИ)", xlabel="Полнота", ylabel="Чистота",
             xlim=(0, 1), ylim=(0, 1.02))
    axis.legend(fontsize=8)
    mark(fig)
    fig.savefig(out / "fig2_pr_curves.png", dpi=300)
    plt.close(fig)

    fig, axes = plt.subplots(1, 2, figsize=(12, 5))
    thresholds = np.linspace(0, 10, 101)
    for name in available:
        precision = []
        coverage = []
        for threshold in thresholds:
            selected = scores[name] >= threshold
            precision.append(float(y[selected].mean()) if selected.any() else 0.0)
            coverage.append(float(selected.mean()))
        axes[0].plot(thresholds, precision, DASHES[name], color=COLORS[name], label=METHOD_LABELS[name])
        axes[1].plot(thresholds, coverage, DASHES[name], color=COLORS[name], label=METHOD_LABELS[name])
    axes[0].set(title="Чистота от порога", xlabel="Порог автопубликации", ylabel="Precision", ylim=(0, 1.02))
    axes[1].set(title="Охват от порога", xlabel="Порог автопубликации", ylabel="Доля сюжетов", ylim=(0, 1.02))
    axes[0].legend(fontsize=8)
    mark(fig)
    fig.savefig(out / "fig3_threshold_curves.png", dpi=300)
    plt.close(fig)

    fig, axes = plt.subplots(1, 2, figsize=(14, 6), gridspec_kw={"width_ratios": [1.25, 1]})
    if state.get("model_type") == "logreg_l2":
        w_blend = float(state.get("blend_weight", 0.7))
        contributions = np.asarray([w_blend, 1.0 - w_blend])
        names = ["LLM перцентиль (rank_score)", "Модель вкуса (LogReg taste_pct)"]
        order = np.argsort(np.abs(contributions))
        axes[0].barh([names[i] for i in order], contributions[order], color="#666666")
        axes[0].axvline(0, color="black", linewidth=0.7)
        axes[0].set(title="Веса компонент гибридной оценки", xlabel="Доля в итоговой оценке", xlim=(0, 1.05))
    else:
        if state.get("stage_b_weights"):
            contributions = np.asarray(state["stage_b_weights"]) * np.asarray(state["feature_scale"])
            names = list(FEATURE_NAMES)
        else:
            contributions = np.asarray([1.0, 2.0])
            names = ["taste", "contrast_margin"]
        order = np.argsort(np.abs(contributions))
        axes[0].barh([FEATURE_LABELS.get(names[i], names[i]) for i in order], contributions[order], color="#666666")
        axes[0].axvline(0, color="black", linewidth=0.7)
        axes[0].set(title="Вклад признаков: вес × разброс", xlabel="Стандартизованный вклад")
    axes[0].grid(axis="x", alpha=0.25)
    scored_cases = [case for case in report["illustrative_cases"] if case["score"] is not None]
    if scored_cases:
        positions = np.arange(len(scored_cases))
        values = [case["score"] for case in scored_cases]
        axes[1].scatter(values, positions, c="#222222", zorder=3)
        for position, case in zip(positions, scored_cases):
            axes[1].text(case["score"] + 0.15, position, f"{case['score']:.2f}", va="center", fontsize=9)
        axes[1].set_yticks(positions, [case["name"] for case in scored_cases])
    axes[1].set(title="Кейсы — только иллюстрация, вне метрик", xlabel="Оценка модели", xlim=(0, 11))
    axes[1].axvline(8, color="#8B0000", linestyle="--", linewidth=1)
    mark(fig)
    fig.savefig(out / "fig4_explanations.png", dpi=300)
    plt.close(fig)
    return True


def print_table(methods: dict) -> None:
    print(f"{'Метод':<24} {'PR-AUC':>8} {'ROC-AUC':>8} {'P@5':>7} {'P@10':>7} {'FPR@8':>8} {'FPR~охват':>11}")
    for name, values in methods.items():
        if values.get("status") == "н/д":
            print(f"{METHOD_LABELS[name]:<24} {'н/д':>8}")
            continue
        print(f"{METHOD_LABELS[name]:<24} {values['pr_auc']:>8.3f} {values['roc_auc']:>8.3f} "
              f"{values['precision_at_5']:>7.3f} {values['precision_at_10']:>7.3f} "
              f"{values['fpr_at_8']:>8.3f} {values['fpr_same_coverage']:>11.3f}")


def print_baselines_table(methods: dict, positive_rate: float, n_eval: int, n_dev: int) -> None:
    print(f"Оценка кросс-валидацией по расширяющемуся окну на dev (n_dev={n_dev}, n_val_oof={n_eval}, доля позитивов={positive_rate:.4f}):")
    print(f"{'Метод':<24} {'ROC-AUC (95% ДИ)':<24} {'PR-AUC (95% ДИ)':<24} {'P@5':>7} {'P@10':>7} {'Покрытие':>10}")
    for name in ("topic", "nws", "llm"):
        values = methods.get(name) or {}
        if values.get("status") == "н/д":
            print(f"{METHOD_LABELS[name]:<24} {'н/д':<24}")
            continue
        roc_ci = values["ci95"]["roc_auc"]
        pr_ci = values["ci95"]["pr_auc"]
        roc_str = f"{values['roc_auc']:.3f} [{roc_ci[0]:.3f}..{roc_ci[1]:.3f}]"
        pr_str = f"{values['pr_auc']:.3f} [{pr_ci[0]:.3f}..{pr_ci[1]:.3f}]"
        cov = f"{values.get('coverage_count', n_eval)}/{values.get('total_count', n_eval)}"
        print(f"{METHOD_LABELS[name]:<24} {roc_str:<24} {pr_str:<24} "
              f"{values['precision_at_5']:>7.3f} {values['precision_at_10']:>7.3f} {cov:>10}")


async def run_baselines(args: argparse.Namespace) -> None:
    """Шаг 1: оценка трёх бейзлайнов (topic, NWS, LLM) только на dev с расширяющимся окном по event_group."""
    if args.synthetic:
        all_rows, all_vectors, topic_vec = synthetic_data(args.seed)
        for idx, r in enumerate(all_rows):
            r["split"] = "dev" if idx < int(len(all_rows) * 0.7) else "test"
            r["event_group"] = str(r.get("group_id") or f"grp:{idx // 2}")
        db_topic = db_criteria = "синтетическая тема"
    else:
        all_rows = read_rows(args.data)
        db_topic, db_criteria, db_topic_vec = await enrich_rows_from_db(all_rows, args.project_id)
        topic_text = args.topic or db_topic or next((str(row.get("topic") or "") for row in all_rows if row.get("topic")), "")
        if not topic_text and db_topic_vec is None:
            raise ValueError("Для topic baseline укажите --topic, поле topic в данных или доступ к БД проекта")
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

    methods_oof: dict[str, dict] = {}
    methods_full: dict[str, dict] = {}
    for offset, name in enumerate(("topic", "nws", "llm")):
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

        oof_res, _ = evaluate_with_bootstrap(y_dev[valid_oof], vec[valid_oof], 8.0, args.seed + 100 + offset)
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

        full_res, _ = evaluate_with_bootstrap(y_dev[valid_full], vec[valid_full], 8.0, args.seed + 200 + offset)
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


def measure_taste_resources(state: dict, vectors: np.ndarray, raw_llm: np.ndarray) -> dict:
    """Измеряет задержку и память для вызова линейной модели вкуса и гибридного смешения на numpy."""
    latencies = []
    window_raw = [float(x) for x in raw_llm[:100]]
    window_taste = [float(taste_model.linear_score(state, vectors[i % len(vectors)]) or 0.0) for i in range(min(100, len(vectors)))]
    tracemalloc.start()
    for run in range(LATENCY_RUNS):
        idx = run % len(vectors)
        raw_val = float(raw_llm[idx])
        started = time.perf_counter_ns()
        r_score = interest.compute_rank_score(raw_val, window_raw)
        t_raw = taste_model.linear_score(state, vectors[idx])
        t_pct = taste_model.taste_percentile(t_raw, window_taste)
        taste_model.blend_hybrid_score(r_score, t_pct, state)
        latencies.append((time.perf_counter_ns() - started) / 1_000_000)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {
        "latency_median_ms": float(np.median(latencies)),
        "latency_ci95": [float(value) for value in np.percentile(latencies, [2.5, 97.5])],
        "rss_peak_mb": peak / (1024 * 1024),
        "tracemalloc_peak_mb": peak / (1024 * 1024),
        "state_bytes": serialized_state_size(state),
    }


def compute_hybrid_series(rows: list[dict], vectors: np.ndarray, state: dict) -> tuple[np.ndarray, np.ndarray]:
    """Вычисляет оценки taste_model и hybrid в хронологическом порядке со скользящим окном 72ч (до 100 кластеров)."""
    order = sorted(
        range(len(rows)),
        key=lambda i: (str(rows[i].get("published_at") or rows[i].get("created_at") or ""), -float(rows[i].get("hours_ago") or 0.0), i),
    )
    taste_raw_all = [taste_model.linear_score(state, vectors[i]) for i in range(len(rows))]
    taste_scores = np.zeros(len(rows), dtype=float)
    hybrid_scores = np.zeros(len(rows), dtype=float)

    history_hours: list[float] = []
    history_llm: list[float] = []
    history_taste: list[float] = []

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
        t_pct = taste_model.taste_percentile(raw_t, win_taste + ([raw_t] if raw_t is not None else []))

        taste_scores[idx] = float(t_pct) if t_pct is not None else (float(raw_t) if raw_t is not None else 5.0)
        hybrid_scores[idx] = taste_model.blend_hybrid_score(rank_score, t_pct, state)

        history_hours.append(cur_hours)
        history_llm.append(raw_llm)
        if raw_t is not None:
            history_taste.append(float(raw_t))

    return taste_scores, hybrid_scores


async def run_final(args: argparse.Namespace) -> None:
    """Шаг 5: обучение на всём dev и ровно один прогон на отложенном test (53 сюжета)."""
    if args.synthetic:
        all_rows, all_vectors, topic_vec = synthetic_data(args.seed)
        rng = np.random.default_rng(args.seed + 77)
        for idx, r in enumerate(all_rows):
            r["split"] = "dev" if idx < int(len(all_rows) * 0.7) else "test"
            r["event_group"] = str(r.get("group_id") or f"grp:{idx // 2}")
            r["llm_score"] = min(10.0, max(1.0, 4.5 + 3.0 * int(r["label"]) + float(rng.normal(0, 1.2))))
        db_topic = db_criteria = "синтетическая тема"
        print(DEMO_WARNING)
    else:
        all_rows = read_rows(args.data)
        db_topic, db_criteria, db_topic_vec = await enrich_rows_from_db(all_rows, args.project_id)
        topic_text = args.topic or db_topic or next((str(row.get("topic") or "") for row in all_rows if row.get("topic")), "")
        if not topic_text and db_topic_vec is None:
            raise ValueError("Для topic baseline укажите --topic, поле topic в данных или доступ к БД проекта")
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

    # Обучение модели вкуса СТРОГО на dev
    dev_llm_scores = {
        i: float(r["llm_score"])
        for i, r in enumerate(dev_rows)
        if r.get("llm_score") not in {None, ""}
    }
    state = taste_model.fit_taste_model(dev_rows, dev_vectors, llm_scores=dev_llm_scores or None, seed=args.seed)

    combined_rows = dev_rows + test_rows
    combined_vectors = np.vstack([dev_vectors, test_vectors])
    taste_all, hybrid_all = compute_hybrid_series(combined_rows, combined_vectors, state)

    n_dev = len(dev_rows)
    train_scores_map: dict[str, np.ndarray] = {
        "hybrid": hybrid_all[:n_dev],
        "taste_model": taste_all[:n_dev],
        "nws": nws_scores(dev_rows),
        "topic": topic_scores(dev_vectors, topic_vec),
    }
    test_scores_map: dict[str, np.ndarray] = {
        "hybrid": hybrid_all[n_dev:],
        "taste_model": taste_all[n_dev:],
        "nws": nws_scores(test_rows),
        "topic": topic_scores(test_vectors, topic_vec),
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

    methods: dict[str, dict] = {}
    curves: dict[str, dict] = {}
    scores_out: dict[str, np.ndarray] = {}
    method_order = ("hybrid", "llm", "taste_model", "nws", "topic")
    for offset, name in enumerate(method_order):
        if name not in test_scores_map:
            methods[name] = {"status": "н/д", "reason": "Нет реальных LLM-оценок"}
            continue
        same_thresh = 8.0 if name == "hybrid" else coverage_threshold(train_scores_map[name], hybrid_train_cov)
        scores_out[name] = test_scores_map[name]
        res, curve = evaluate_with_bootstrap(y_test, test_scores_map[name], same_thresh, args.seed + 300 + offset)
        if name in {"hybrid", "taste_model"}:
            res["stage"] = state["stage"]
            res["blend_weight"] = state["blend_weight"]
            res["C"] = state.get("C")
            res["thresholds_allowed"] = interest.thresholds_allowed(state)
        if name == "hybrid":
            raw_test_llm = test_scores_map.get("llm", np.full(len(test_rows), 5.0))
            res.update(measure_taste_resources(state, test_vectors, raw_test_llm))
        methods[name] = res
        curves[name] = curve

    scored_cases = []
    for name in CASE_NAMES:
        matches = [i for i, r in enumerate(combined_rows) if name.casefold() in r["title"].casefold()]
        if matches:
            scored_cases.append({"name": name, "score": float(hybrid_all[matches[0]])})
        else:
            scored_cases.append({"name": name, "score": None})

    cv_info = (state.get("metrics") or {}).get("cv") or {}
    report = {
        "evaluation_type": "отложенная выборка test (однократный финальный прогон, модель зафиксирована на dev)",
        "parameters": {
            "data": args.data,
            "synthetic": args.synthetic,
            "seed": args.seed,
            "bootstrap_rounds": BOOTSTRAP_ROUNDS,
            "latency_runs": LATENCY_RUNS,
            "split": "strict temporal holdout (dev -> test) without cluster_id or event_group overlap",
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
            "C": state.get("C"),
            "blend_weight": state["blend_weight"],
            "cv_roc_auc": cv_info.get("roc_auc"),
            "cv_roc_auc_ci95": cv_info.get("roc_auc_ci"),
            "cv_pr_auc": cv_info.get("pr_auc"),
            "cv_pr_auc_ci95": cv_info.get("pr_auc_ci"),
            "thresholds_allowed": interest.thresholds_allowed(state),
            "state_bytes": serialized_state_size(state),
        },
        "memory_measurement": "rss_peak_mb — пиковый прирост Python-аллокаций по tracemalloc, не RSS всего процесса",
        "methods": methods,
        "illustrative_cases": scored_cases,
        "case_note": "Именованные кейсы только иллюстрируют ось решения.",
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "metrics.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(f"Отложенная выборка test: dev={len(dev_rows)} (позитивов={int(y_dev.sum())}), "
          f"test={len(test_rows)} (позитивов={int(y_test.sum())}, доля={y_test.mean():.4f}).")
    print_table(methods)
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

    variants = [("proposed", None)] + [(name, name) for name in args.ablate]
    for offset, (name, ablation) in enumerate(variants):
        feature_rows = {
            local: dict(train_features[local]) for local, row in enumerate(train_rows)
            if not row["source_kind"].startswith("reference_") or row.get("cluster_id") is not None
        }
        state = train_model(train_rows, train_vectors, feature_rows, criteria, ablate=ablation)
        states[name] = state
        train_score = model_scores(state, bank, train_rows, train_vectors, train_features)
        test_score = model_scores(state, bank, test_rows, test_vectors, test_features)
        scores[name] = test_score
        methods[name], curves[name] = evaluate_with_bootstrap(y_test, test_score, 8.0, args.seed + offset)
        methods[name]["stage"] = state["stage"]
        if name == "proposed":
            proposed_train_coverage = float((train_score >= 8).mean())
            methods[name].update(measure_resources(state, bank, test_rows, test_vectors, test_features))

    baseline_train = {
        "nws": nws_scores(train_rows), "topic": topic_scores(train_vectors, topic),
    }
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
    for offset, name in enumerate(("nws", "topic", "llm")):
        if name not in baseline_test:
            methods[name] = {"status": "н/д", "reason": "Нет реальных LLM-оценок; используйте --llm-scores или --run-llm"}
            continue
        threshold = coverage_threshold(baseline_train[name], proposed_train_coverage)
        scores[name] = baseline_test[name]
        methods[name], curves[name] = evaluate_with_bootstrap(y_test, scores[name], threshold, args.seed + 20 + offset)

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
    parser.add_argument("--baselines", action="store_true", help="Шаг 1: оценка бейзлайнов (topic, NWS, LLM) только на dev")
    parser.add_argument("--final", action="store_true", help="Шаг 5: однократная финальная оценка на отложенном test")
    parser.add_argument("--project-id", type=int, default=1, help="ID проекта в БД для подгрузки темы и оценок")
    parser.add_argument("--test-frac", type=float, default=0.2)
    parser.add_argument("--labeled-test", type=Path, help="размеченный вручную тестовый JSONL/CSV (обучение только на более ранних данных)")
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
    if not args.data and not args.synthetic:
        default_csv = Path("sample_data/labeling_project1_labeled.csv")
        if (args.baselines or args.final) and default_csv.is_file():
            args.data = str(default_csv)
        else:
            parser.error("Укажите --data или --synthetic")
    try:
        asyncio.run(run(args))
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Ошибка оценки: {exc}") from exc


if __name__ == "__main__":
    main()
