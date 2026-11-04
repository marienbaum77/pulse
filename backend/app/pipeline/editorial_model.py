"""Локальная редакционная модель: эталонные посты, решения редактора и замкнутая математика без генеративной модели.

Ограничения сигналов (P2):
- auto_published (публикации без approved_by) отключён по умолчанию: он частично имитирует отбор LLM/эвристик.
  При явном включении (include_auto_published=True или EDITORIAL_INCLUDE_AUTO_PUBLISHED=1) попадает только в этап A
  с малым весом 0.35 и никогда не входит в gold, калибровку или тест.
- Сигнал «пропущен при выборе» (бывший PR-4) не используется: при автопубликации пропущенные сюжеты отражают
  решение LLM-судьи, а не независимый выбор человека.
"""
import asyncio
import json
import logging
import math
import os
import re
from datetime import datetime

import numpy as np
from psycopg.types.json import Jsonb

from .. import db, jobs
from ..providers import get_provider
from ..textutil import utcnow
from . import ingest, scoring, stats
from .connectors import telegram

log = logging.getLogger("pulse.editorial")
FEATURE_NAMES = (
    "taste", "sim_pos_top3", "sim_neg_top3", "contrast_margin", "recent_published_sim",
    "coverage", "velocity", "topic_fit", "source_perf", "anchor", "criteria_fit",
)
FEATURE_LABELS = {
    "taste": "вкус эталона", "sim_pos_top3": "сходство с позитивами", "sim_neg_top3": "сходство с негативами",
    "contrast_margin": "контраст примеров", "recent_published_sim": "повтор публикации", "coverage": "охват",
    "velocity": "скорость", "topic_fit": "близость к теме", "source_perf": "результативность источника",
    "anchor": "масштаб события", "criteria_fit": "критерии канала",
}
NEGATIVE_KINDS = frozenset({"reference_ad", "reference_weak", "editor_rejected"})
SOURCE_PRIORITY = {"stream_unlabeled": 0, "auto_published": 1, "reference_weak": 1, "reference_ad": 1,
                   "reference_channel": 1, "editor_rejected": 2, "editor_approved": 2}
DEFAULT_DUP_SIM = 0.80
DEFAULT_MATCH_SIM = 0.80
DEFAULT_NEG_MARGIN = 0.03
MAX_STATE_BYTES = 20_000
MAX_CHANNELS = 5
MAX_POSTS_PER_CHANNEL = 300
EMBED_BATCH = 64
MIN_CLASS_EXAMPLES = 5
_BANK_CACHE: dict[tuple[int, str], dict] = {}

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
    first = next((line.strip() for line in (text or "").splitlines() if line.strip()), "")
    first = _EMOJI.sub("", _MARKUP.sub("", _URL.sub("", first)))
    first = re.sub(r"\s+", " ", first).strip(" ,:;—–-|")
    if len(first) <= 140:
        return first
    cut = first[:140].rsplit(" ", 1)[0]
    return cut.rstrip(" ,:;—–-") + "…"


def is_ad(text: str) -> bool:
    return bool(_AD.search(text or ""))


def anchor_features(text: str) -> tuple[float, float]:
    scale = min(1.0, len(_SCALE.findall(text or "")) / 2)
    promo = 1.0 if _SELF_PROMO.search(text or "") else 0.0
    return scale, promo


def classify_reference_posts(posts: list[dict], now: datetime | None = None) -> list[dict]:
    now = now or utcnow()
    settled = [p for p in posts if p.get("views") is not None
               and (now - p["published_at"]).total_seconds() >= stats.SETTLED_HOURS * 3600]
    enough = len(settled) >= 60
    out = []
    for post in posts:
        text = post.get("text") or post.get("title") or ""
        hook = extract_hook_text(text)
        if not hook:
            continue
        meta = dict(post.get("meta") or {})
        if post.get("views") is not None:
            meta["views"] = post["views"]
        meta["published_at"] = post["published_at"].isoformat()
        row = {"hook_text": hook, "external_url": post.get("url"), "meta": meta}
        if is_ad(text):
            out.append({**row, "label": 0, "source_kind": "reference_ad", "sample_weight": 2.0})
            continue
        if post not in settled:
            continue
        if not enough:
            out.append({**row, "label": 1, "source_kind": "reference_channel", "sample_weight": 1.0})
            continue
        pos = settled.index(post)
        neighbors = [p["views"] for p in settled[max(0, pos - 10):pos + 11] if p is not post]
        if not neighbors:
            continue
        rel = post["views"] / max(float(np.median(neighbors)), 1.0)
        row["meta"]["relative"] = rel
        if rel >= 1.0:
            out.append({**row, "label": 1, "source_kind": "reference_channel", "sample_weight": min(2.5, max(1.0, rel))})
        elif rel <= 0.6:
            out.append({**row, "label": 0, "source_kind": "reference_weak", "sample_weight": 0.8})
    return out


def _weighted_mean(x: np.ndarray, weights: np.ndarray) -> np.ndarray:
    total = float(weights.sum())
    return np.average(x, axis=0, weights=weights) if total > 0 else np.zeros(x.shape[1], dtype=np.float64)


def fit_fisher(x, y, sample_weight=None, alpha: float = 0.2, pi: float = 0.3) -> tuple[np.ndarray, float]:
    x = np.asarray(x, dtype=np.float64)
    y = np.asarray(y, dtype=np.int8)
    weights = np.ones(len(y), dtype=np.float64) if sample_weight is None else np.asarray(sample_weight, dtype=np.float64)
    pos, neg = y == 1, y == 0
    if not pos.any() or not neg.any():
        return np.zeros(x.shape[1]), math.log(pi / (1 - pi))
    mu1, mu0 = _weighted_mean(x[pos], weights[pos]), _weighted_mean(x[neg], weights[neg])
    centered = np.vstack((x[pos] - mu1, x[neg] - mu0))
    within_weights = np.concatenate((weights[pos], weights[neg]))
    covariance = (centered * within_weights[:, None]).T @ centered / max(float(within_weights.sum()), 1e-12)
    d = x.shape[1]
    shrink = float(np.trace(covariance)) / max(d, 1)
    regularized = (1 - alpha) * covariance + alpha * shrink * np.eye(d)
    regularized += np.eye(d) * 1e-8
    try:
        w = np.linalg.solve(regularized, mu1 - mu0)
    except np.linalg.LinAlgError:
        w = np.linalg.pinv(regularized) @ (mu1 - mu0)
    b = -0.5 * float((mu1 + mu0) @ w) + math.log(pi / (1 - pi))
    return np.asarray(w, dtype=np.float32), float(b)


def _log_loss(y: np.ndarray, raw: np.ndarray) -> float:
    p = 1 / (1 + np.exp(-np.clip(raw, -30, 30)))
    return -float(np.mean(y * np.log(np.maximum(p, 1e-9)) + (1 - y) * np.log(np.maximum(1 - p, 1e-9))))


def _folds(y: np.ndarray, k: int = 5, seed: int = 17) -> list[np.ndarray]:
    rng = np.random.default_rng(seed)
    buckets = [[] for _ in range(k)]
    for label in (0, 1):
        indices = np.flatnonzero(y == label)
        rng.shuffle(indices)
        for n, idx in enumerate(indices):
            buckets[n % k].append(int(idx))
    return [np.asarray(sorted(bucket), dtype=int) for bucket in buckets if bucket]


def fit_taste(x, y, sample_weight=None, pi: float = 0.3, alphas=(0.05, 0.2, 0.5, 0.8, 1.0), seed: int = 17) -> dict:
    x = _normalize_rows(x).astype(np.float64)
    y = np.asarray(y, dtype=np.int8)
    weights = np.ones(len(y)) if sample_weight is None else np.asarray(sample_weight, dtype=np.float64)
    if len(np.unique(y)) < 2:
        w, b = fit_fisher(x, y, weights, pi=pi)
        return {"w": w, "b": b, "alpha": 1.0, "oof": np.full(len(y), b)}
    folds = _folds(y, min(5, max(1, min(int((y == 0).sum()), int((y == 1).sum())))), seed=seed)
    if not folds:
        w, b = fit_fisher(x, y, weights, pi=pi)
        return {"w": w, "b": b, "alpha": 1.0, "oof": np.full(len(y), b)}
    losses = {}
    for alpha in alphas:
        oof = np.zeros(len(y))
        for val in folds:
            train = np.setdiff1d(np.arange(len(y)), val)
            if len(np.unique(y[train])) < 2:
                oof[val] = math.log(pi / (1 - pi))
                continue
            w, b = fit_fisher(x[train], y[train], weights[train], alpha, pi)
            oof[val] = x[val] @ w + b
        losses[alpha] = _log_loss(y, oof)
    alpha = min(losses, key=losses.get)
    oof = np.zeros(len(y))
    for val in folds:
        train = np.setdiff1d(np.arange(len(y)), val)
        if len(np.unique(y[train])) < 2:
            oof[val] = math.log(pi / (1 - pi))
            continue
        w, b = fit_fisher(x[train], y[train], weights[train], alpha, pi)
        oof[val] = x[val] @ w + b
    w, b = fit_fisher(x, y, weights, alpha, pi)
    return {"w": w, "b": b, "alpha": alpha, "oof": oof}


def _sigmoid(value):
    return 1.0 / (1.0 + np.exp(-np.clip(value, -40, 40)))


def fit_logistic(x, y, sample_weight=None, l2: float = 5.0, max_iter: int = 40) -> np.ndarray:
    x = np.asarray(x, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    weights = np.ones(len(y)) if sample_weight is None else np.asarray(sample_weight, dtype=np.float64)
    design = np.column_stack((np.ones(len(x)), x))
    beta = np.zeros(design.shape[1])
    penalty = np.eye(design.shape[1]) * l2
    penalty[0, 0] = 0
    for _ in range(max_iter):
        p = _sigmoid(design @ beta)
        gradient = design.T @ (weights * (y - p)) - penalty @ beta
        variance = np.maximum(p * (1 - p), 1e-5) * weights
        hessian = (design * variance[:, None]).T @ design + penalty
        try:
            step = np.linalg.solve(hessian, gradient)
        except np.linalg.LinAlgError:
            break
        beta += step
        if float(np.max(np.abs(step))) < 1e-6:
            break
    return beta


def fit_platt(raw, y, sample_weight=None) -> tuple[float, float]:
    raw = np.asarray(raw, dtype=np.float64).reshape(-1, 1)
    if len(raw) == 0 or len(np.unique(y)) < 2:
        return 1.0, 0.0
    beta = fit_logistic(raw, y, sample_weight, l2=0.01)
    if float(beta[1]) <= 1e-3:
        return 1.0, 0.0
    return float(beta[1]), float(beta[0])


def choose_t8(probabilities, labels, gold_mask, min_precision: float = 0.90, min_hits: int = 10) -> float | None:
    p = np.asarray(probabilities, dtype=float)
    y = np.asarray(labels, dtype=int)
    gold = np.asarray(gold_mask, dtype=bool)
    candidates = sorted(set(float(v) for v in p[gold]))
    for threshold in candidates:
        selected = gold & (p >= threshold)
        hits = int(selected.sum())
        if hits >= min_hits and float(y[selected].mean()) >= min_precision:
            return threshold
    return None


def probability_to_score(probability: float, median: float, t8: float | None) -> float:
    p = min(1.0, max(0.0, float(probability)))
    middle = min(0.999, max(0.001, float(median)))
    points = [(0.0, 0.0), (middle, 5.0)]
    if t8 is not None and t8 > middle:
        points.append((min(0.9999, t8), 8.0))
    points.append((1.0, 10.0 if t8 is not None else 7.0))
    points = sorted(points)
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if p <= x1:
            return y0 + (p - x0) * (y1 - y0) / max(x1 - x0, 1e-9)
    return points[-1][1]


def loo_top3(bank_vectors, index: int, wanted: np.ndarray, cluster_ids=None) -> float:
    if not wanted.any():
        return 0.0
    vectors = _normalize_rows(bank_vectors)
    sims = vectors @ vectors[index]
    allowed = wanted.copy()
    allowed[index] = False
    if cluster_ids is not None and cluster_ids[index] is not None:
        allowed &= np.asarray([cid != cluster_ids[index] for cid in cluster_ids])
    values = sorted((float(sims[i]) for i in np.flatnonzero(allowed)), reverse=True)[:3]
    return float(np.mean(values)) if values else 0.0


def top3_similarity(bank_vectors, vec, wanted: np.ndarray, exclude: np.ndarray | None = None) -> tuple[float, int | None]:
    indices = np.flatnonzero(wanted)
    if exclude is not None:
        indices = indices[~exclude[indices]]
    if not len(indices):
        return 0.0, None
    unit = _unit(vec)
    if unit is None:
        return 0.0, None
    matrix = _normalize_rows(bank_vectors[indices])
    sims = matrix @ unit
    order = np.argsort(-sims)[:3]
    best = int(indices[int(order[0])])
    return float(np.mean(sims[order])), best


def average_precision(y, scores) -> float:
    y = np.asarray(y, dtype=int)
    order = np.argsort(-np.asarray(scores, dtype=float), kind="stable")
    positives = int(y.sum())
    if not positives:
        return 0.0
    hits = 0
    total = 0.0
    for rank, idx in enumerate(order, 1):
        if y[idx]:
            hits += 1
            total += hits / rank
    return total / positives


def roc_auc(y, scores) -> float:
    y = np.asarray(y, dtype=int)
    n_pos, n_neg = int(y.sum()), int((1 - y).sum())
    if not n_pos or not n_neg:
        return 0.0
    order = np.argsort(np.asarray(scores), kind="stable")
    ranks = np.empty(len(y), dtype=float)
    sorted_scores = np.asarray(scores)[order]
    start = 0
    while start < len(y):
        end = start + 1
        while end < len(y) and sorted_scores[end] == sorted_scores[start]:
            end += 1
        ranks[order[start:end]] = (start + 1 + end) / 2
        start = end
    return (float(ranks[y == 1].sum()) - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg)


def roc_auc_ci(y, scores, rounds: int = 1000, seed: int = 17) -> list[float] | None:
    y = np.asarray(y, dtype=int)
    scores = np.asarray(scores, dtype=float)
    if len(np.unique(y)) < 2:
        return None
    rng = np.random.default_rng(seed)
    values = []
    for _ in range(rounds):
        indices = rng.integers(0, len(y), len(y))
        if len(np.unique(y[indices])) == 2:
            values.append(roc_auc(y[indices], scores[indices]))
    return [float(v) for v in np.percentile(values, [2.5, 97.5])] if values else None


def precision_at_k(y, scores, k: int = 5) -> float:
    y = np.asarray(y, dtype=int)
    if not len(y) or k <= 0:
        return 0.0
    order = np.argsort(-np.asarray(scores, dtype=float), kind="stable")
    return float(y[order[:min(k, len(y))]].mean())


def bootstrap_metrics(y, scores, *, k: int = 5, selected_8=None, rounds: int = 1000, seed: int = 17) -> dict:
    y = np.asarray(y, dtype=int)
    scores = np.asarray(scores, dtype=float)
    sel8 = np.asarray(selected_8, dtype=bool) if selected_8 is not None else np.zeros(len(y), dtype=bool)
    pos_rate = float(y.mean()) if len(y) else None
    if len(y) < 20 or len(np.unique(y)) < 2:
        return {
            "metrics_status": "н/д, недостаточно данных",
            "pr_auc": None, "pr_auc_ci": None,
            "roc_auc": None, "roc_auc_ci": None,
            "positive_rate": pos_rate, "positive_rate_ci": None,
            "precision_at_k": None, "precision_at_k_ci": None,
            "precision_at_5": None, "precision_at_5_ci": None,
            "precision_at_10": None, "precision_at_10_ci": None,
            "precision_at_8": None, "precision_at_8_ci": None,
        }
    rng = np.random.default_rng(seed)
    pr_vals, roc_vals, pos_vals, pk_vals, p5_vals, p10_vals, p8_vals = [], [], [], [], [], [], []
    for _ in range(rounds):
        idx = rng.integers(0, len(y), len(y))
        sy, ss = y[idx], scores[idx]
        pos_vals.append(float(sy.mean()))
        pk_vals.append(precision_at_k(sy, ss, k))
        p5_vals.append(precision_at_k(sy, ss, 5))
        p10_vals.append(precision_at_k(sy, ss, 10))
        if len(np.unique(sy)) == 2:
            pr_vals.append(average_precision(sy, ss))
            roc_vals.append(roc_auc(sy, ss))
        if sel8.any():
            ssel = sel8[idx]
            if ssel.any():
                p8_vals.append(float(sy[ssel].mean()))

    def ci(vals: list[float]) -> list[float] | None:
        return [float(v) for v in np.percentile(vals, [2.5, 97.5])] if vals else None

    p8 = float(y[sel8].mean()) if sel8.any() else None
    return {
        "metrics_status": "ok",
        "pr_auc": average_precision(y, scores), "pr_auc_ci": ci(pr_vals),
        "roc_auc": roc_auc(y, scores), "roc_auc_ci": ci(roc_vals),
        "positive_rate": pos_rate, "positive_rate_ci": ci(pos_vals),
        "precision_at_k": precision_at_k(y, scores, k), "precision_at_k_ci": ci(pk_vals),
        "precision_at_5": precision_at_k(y, scores, 5), "precision_at_5_ci": ci(p5_vals),
        "precision_at_10": precision_at_k(y, scores, 10), "precision_at_10_ci": ci(p10_vals),
        "precision_at_8": p8, "precision_at_8_ci": ci(p8_vals) if p8 is not None else None,
    }


def _observed_at(example: dict) -> str:
    meta = example.get("meta") or {}
    return str(meta.get("decided_at") or meta.get("published_at") or example.get("decided_at") or example.get("created_at") or "")


def rolling_origin_splits(examples: list[dict], rows: list[int], gold_rows: list[int], max_folds: int = 5) -> list[dict]:
    def observed_at(idx: int) -> str:
        return _observed_at(examples[idx])

    groups: dict[object, list[int]] = {}
    for n in gold_rows:
        cid = examples[rows[n]].get("cluster_id")
        key = f"cid:{cid}" if cid is not None else f"row:{rows[n]}"
        groups.setdefault(key, []).append(n)
    ordered = sorted(groups.values(), key=lambda ns: (max(observed_at(rows[n]) for n in ns), max(rows[n] for n in ns)))
    if len(gold_rows) < 12 or len(ordered) < 4:
        return []
    init_groups = max(3, len(ordered) // 2)
    while init_groups < len(ordered):
        val_c = max(1, int(math.ceil(0.2 * init_groups)))
        train_r = [n for g in ordered[:max(0, init_groups - val_c)] for n in g]
        labels = [int(examples[rows[n]]["label"]) for n in train_r]
        if min(labels.count(1), labels.count(0)) >= MIN_CLASS_EXAMPLES:
            break
        init_groups += 1
    rem = ordered[init_groups:]
    if not rem:
        return []
    n_folds = min(max_folds, len(rem))
    edges = np.linspace(0, len(rem), n_folds + 1, dtype=int)
    folds = []
    for f in range(n_folds):
        history = ordered[:init_groups + int(edges[f])]
        test_g = rem[int(edges[f]):int(edges[f + 1])]
        val_count = max(1, int(math.ceil(0.2 * len(history))))
        if len(history) - val_count < 2 or not test_g:
            continue
        train_g = history[:-val_count]
        val_g = history[-val_count:]
        future_g = rem[int(edges[f]):]
        train_r = [n for g in train_g for n in g]
        val_r = [n for g in val_g for n in g]
        test_r = [n for g in test_g for n in g]
        future_r = [n for g in future_g for n in g]
        folds.append({
            "train_rows": train_r, "val_rows": val_r, "test_rows": test_r, "future_rows": future_r,
            "train_clusters": {examples[rows[n]].get("cluster_id") for n in train_r if examples[rows[n]].get("cluster_id") is not None},
            "val_clusters": {examples[rows[n]].get("cluster_id") for n in val_r if examples[rows[n]].get("cluster_id") is not None},
            "test_clusters": {examples[rows[n]].get("cluster_id") for n in test_r if examples[rows[n]].get("cluster_id") is not None},
        })
    return folds


def fallback_score(feats: dict) -> tuple[float, dict[str, float]]:
    anchor, promo = anchor_features(str(feats.get("title") or ""))
    values = {
        "topic_fit": float(feats.get("topic_fit", 0.5)),
        "coverage": float(feats.get("coverage", 0.0)),
        "anchor": float(feats.get("anchor", anchor)),
        "criteria_fit": float(feats.get("criteria_fit", 0.5)),
        "self_promo": promo,
    }
    score = 10 * (0.35 * values["topic_fit"] + 0.20 * values["coverage"] + 0.20 * values["anchor"]
                  + 0.25 * max(0.0, values["criteria_fit"]) - 0.35 * values["self_promo"])
    return min(6.5, max(0.0, score)), values


def score_features(state: dict, bank: dict, vec, feats: dict) -> tuple[float, dict[str, float]]:
    unit = _unit(vec)
    w_taste = np.asarray(state.get("w_taste") or [], dtype=np.float32)
    if state.get("stage") == "untrained" or unit is None or not len(w_taste) or unit.shape != w_taste.shape:
        return fallback_score(feats)
    ablation = state.get("ablation")
    matrix = np.asarray(bank.get("vectors", np.empty((0, len(unit)))), dtype=np.float32)
    labels = np.asarray(bank.get("labels") or [], dtype=int)
    kinds = np.asarray(bank.get("source_kinds") or [], dtype=object)
    valid = matrix.ndim == 2 and len(matrix) == len(labels) and matrix.shape[1] == len(unit)
    if valid and len(matrix) and ablation != "knn":
        pos_sim, pos_idx = top3_similarity(matrix, unit, labels == 1)
        neg_wanted = np.asarray([kind in NEGATIVE_KINDS for kind in kinds])
        neg_sim, neg_idx = top3_similarity(matrix, unit, neg_wanted)
    else:
        pos_sim = neg_sim = 0.0
        pos_idx = neg_idx = None
    taste_raw = float(unit @ w_taste + float(state.get("b", 0.0)))
    values = dict(feats)
    if ablation == "anchor":
        values["anchor"] = 0.0
    values.update({"taste": taste_raw, "sim_pos_top3": pos_sim, "sim_neg_top3": neg_sim,
                   "contrast_margin": pos_sim - neg_sim})
    if state.get("stage") == "AB" and state.get("stage_b_weights"):
        means = np.asarray(state["feature_mean"], dtype=float)
        scales = np.asarray(state["feature_scale"], dtype=float)
        coefficients = np.asarray(state["stage_b_weights"], dtype=float)
        row = np.asarray([float(values.get(name, 0.0)) for name in FEATURE_NAMES])
        standardized = (row - means) / np.maximum(scales, 1e-6)
        raw = float(state.get("stage_b_intercept", 0.0)) + float(standardized @ coefficients)
        contributions = {name: float(standardized[i] * coefficients[i]) for i, name in enumerate(FEATURE_NAMES)}
    else:
        raw = taste_raw + 2 * values["contrast_margin"]
        contributions = {"taste": taste_raw, "contrast_margin": 2 * values["contrast_margin"]}
    a, b = state.get("platt", [1.0, 0.0])
    probability = float(_sigmoid(float(a) * raw + float(b)))
    score = probability_to_score(probability, float(state.get("scale_median", 0.5)), state.get("t8"))
    if state.get("stage") != "AB" or state.get("t8") is None:
        score = min(score, 7.0)
    if neg_sim - pos_sim > float(state.get("NEG_MARGIN", DEFAULT_NEG_MARGIN)):
        score = min(score, 4.0)
    contributions.update({"_probability": probability, "_pos_idx": pos_idx, "_neg_idx": neg_idx,
                          "_pos_sim": pos_sim, "_neg_sim": neg_sim})
    return min(10.0, max(0.0, score)), contributions


def _compact_state(state: dict) -> dict:
    result = dict(state)
    for precision in (5, 4, 3, 2, 1):
        for key in ("w_taste", "criteria_vector"):
            if result.get(key) is not None:
                result[key] = [round(float(v), precision) for v in result[key]]
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) <= MAX_STATE_BYTES:
            return result
    raise ValueError("Состояние редакционной модели превышает 20 КБ")


def serialized_state_size(state: dict) -> int:
    return len(json.dumps(_compact_state(state), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def rolling_cv(examples: list[dict], x: np.ndarray, y: np.ndarray, weights: np.ndarray, valid_vec: np.ndarray,
               rows: list[int], gold_rows: list[int], *, pi: float = 0.3, seed: int = 17) -> dict:
    """Rolling-origin CV по решениям редактора: тест всегда позже обучения, один cluster_id не попадает в разные части.
    Оценивается скорер этапа A (вкус + контраст kNN); Platt подбирается на валидации каждого фолда."""
    def observed_at(idx: int) -> str:
        return _observed_at(examples[idx])

    folds = rolling_origin_splits(examples, rows, gold_rows)
    if not folds:
        return {"metrics_status": "н/д, недостаточно данных", "n_folds": 0, "n_test": 0, "scorer": "A"}
    neg_kind = np.asarray([e["source_kind"] in NEGATIVE_KINDS for e in examples])
    pooled_y: list[int] = []
    pooled_p: list[float] = []
    for fold in folds:
        held = {rows[n] for n in fold["val_rows"] + fold["future_rows"]}
        held_clusters = (fold["val_clusters"] | {examples[rows[n]].get("cluster_id") for n in fold["future_rows"]}) - {None}
        max_train_ts = max((observed_at(rows[n]) for n in fold["train_rows"]), default="")
        explicit_neg = sum(
            1 for idx, e in enumerate(examples)
            if valid_vec[idx] and idx not in held and e.get("cluster_id") not in held_clusters
            and int(y[idx]) == 0 and e["source_kind"] != "stream_unlabeled"
            and (not max_train_ts or observed_at(idx) <= max_train_ts)
        )
        fit_ids = [
            idx for idx, e in enumerate(examples)
            if valid_vec[idx] and idx not in held and e.get("cluster_id") not in held_clusters
            and (e["source_kind"] != "stream_unlabeled" or explicit_neg < 30)
            and (e["source_kind"] not in {"stream_unlabeled", "auto_published"} or not max_train_ts or observed_at(idx) <= max_train_ts)
        ]
        fy = y[fit_ids]
        train_gold_y = y[[rows[n] for n in fold["train_rows"]]]
        if (min(int((fy == 1).sum()), int((fy == 0).sum())) < MIN_CLASS_EXAMPLES
                or min(int((train_gold_y == 1).sum()), int((train_gold_y == 0).sum())) < MIN_CLASS_EXAMPLES):
            continue
        fx = x[fit_ids]
        taste = fit_taste(fx, fy, weights[fit_ids], pi=pi, seed=seed)
        fit_cids = [examples[i].get("cluster_id") for i in fit_ids]
        fit_raw = np.asarray([
            float(taste["oof"][pos_i]) + 2 * (
                loo_top3(fx, pos_i, fy == 1, fit_cids)
                - loo_top3(fx, pos_i, neg_kind[fit_ids], fit_cids)
            )
            for pos_i in range(len(fit_ids))
        ], dtype=np.float64)
        mu_r = float(fit_raw.mean()) if len(fit_raw) else 0.0
        std_r = max(float(fit_raw.std()), 1e-3) if len(fit_raw) else 1.0

        def raw(idx: int) -> float:
            pos, _ = top3_similarity(fx, x[idx], fy == 1)
            neg, _ = top3_similarity(fx, x[idx], neg_kind[fit_ids])
            r = float(x[idx] @ taste["w"] + taste["b"]) + 2 * (pos - neg)
            return (r - mu_r) / std_r

        test_idx = [rows[n] for n in fold["test_rows"]]
        pooled_p += [float(_sigmoid(raw(i))) for i in test_idx]
        pooled_y += [int(y[i]) for i in test_idx]
    result = bootstrap_metrics(np.asarray(pooled_y, dtype=int), np.asarray(pooled_p, dtype=float), seed=seed)
    result.update({"n_folds": len(folds), "n_test": len(pooled_y), "scorer": "A",
                   "split": "rolling-origin, grouped by cluster_id"})
    return result


def train_model(examples: list[dict], vectors, feature_rows: dict[int, dict], criteria_vector=None,
                *, dup_sim: float = DEFAULT_DUP_SIM, match_sim: float = DEFAULT_MATCH_SIM,
                neg_margin: float = DEFAULT_NEG_MARGIN, pi: float = 0.3, ablate: str | None = None,
                llm_scores: dict[int, float] | None = None) -> dict:
    if ablate not in {None, "anchor", "knn", "taste_only"}:
        raise ValueError(f"Неизвестный вариант ablation: {ablate}")
    x = _normalize_rows(vectors)
    y = np.asarray([int(e["label"]) for e in examples], dtype=np.int8)
    weights = np.asarray([float(e.get("sample_weight", 1.0)) for e in examples])
    kinds = [e["source_kind"] for e in examples]
    valid_vec = np.asarray([
        (e.get("meta") or {}).get("vector_source", "title") == "title"
        and not bool((e.get("meta") or {}).get("excluded"))
        for e in examples
    ], dtype=bool)
    reference_all = np.asarray([kind.startswith("reference_") and valid_vec[i] for i, kind in enumerate(kinds)], dtype=bool)
    gold_all = np.asarray([
        kind in {"editor_approved", "editor_rejected"} and valid_vec[i]
        for i, kind in enumerate(kinds)
    ], dtype=bool)
    human_gold_all = gold_all.copy()
    rows = [
        idx for idx in sorted(feature_rows)
        if valid_vec[idx] and not kinds[idx].startswith("reference_") and kinds[idx] != "auto_published"
    ]
    gold_rows = [n for n, idx in enumerate(rows) if gold_all[idx]]

    def observed_at(idx: int) -> str:
        return _observed_at(examples[idx])

    groups: dict[object, list[int]] = {}
    for n in gold_rows:
        key = examples[rows[n]].get("cluster_id") or f"row:{rows[n]}"
        groups.setdefault(key, []).append(n)
    ordered_groups = sorted(groups.values(), key=lambda ns: max(observed_at(rows[n]) for n in ns))
    val_rows: list[int] = []
    test_rows: list[int] = []
    if len(gold_rows) >= 12 and len(ordered_groups) >= 3:
        target = max(3, int(math.ceil(0.2 * len(gold_rows))))
        test_groups = []
        for group in reversed(ordered_groups):
            if test_groups and len(test_rows) >= target:
                break
            test_groups.append(group)
            test_rows.extend(group)
        val_groups = []
        for group in reversed(ordered_groups[:-len(test_groups)]):
            if val_groups and len(val_rows) >= target:
                break
            val_groups.append(group)
            val_rows.extend(group)
        if len(gold_rows) - len(test_rows) - len(val_rows) < 5:
            val_rows, test_rows = [], []
    heldout_examples = {rows[n] for n in val_rows + test_rows}
    heldout_clusters = {examples[idx].get("cluster_id") for idx in heldout_examples if examples[idx].get("cluster_id") is not None}
    train_gold_indices = [rows[n] for n in gold_rows if rows[n] not in heldout_examples]
    max_train_ts = max((observed_at(idx) for idx in train_gold_indices), default="")
    explicit_neg_fit = sum(
        1 for idx, example in enumerate(examples)
        if valid_vec[idx] and idx not in heldout_examples and example.get("cluster_id") not in heldout_clusters
        and int(y[idx]) == 0 and kinds[idx] != "stream_unlabeled"
        and (not max_train_ts or observed_at(idx) <= max_train_ts)
    )
    fit_example_ids = [
        idx for idx, example in enumerate(examples)
        if valid_vec[idx] and idx not in heldout_examples and example.get("cluster_id") not in heldout_clusters
        and (kinds[idx] != "stream_unlabeled" or explicit_neg_fit < 30)
        and (kinds[idx] not in {"stream_unlabeled", "auto_published"} or not max_train_ts or observed_at(idx) <= max_train_ts)
    ]
    fit_examples = np.asarray(fit_example_ids, dtype=int)
    fit_x, fit_y, fit_weights = x[fit_examples], y[fit_examples], weights[fit_examples]
    fit_kinds = np.asarray([kinds[idx] for idx in fit_example_ids])
    fit_cluster_ids = [examples[idx].get("cluster_id") for idx in fit_example_ids]
    fit_positions = {idx: pos for pos, idx in enumerate(fit_example_ids)}
    taste = fit_taste(fit_x, fit_y, fit_weights, pi=pi)
    fit_rows = [n for n, idx in enumerate(rows) if idx in fit_positions and idx in feature_rows]
    matrix = []
    for idx in rows:
        if ablate == "knn":
            pos = neg = 0.0
        elif idx in fit_positions:
            local = fit_positions[idx]
            pos = loo_top3(fit_x, local, fit_y == 1, fit_cluster_ids)
            neg = loo_top3(fit_x, local, np.asarray([kind in NEGATIVE_KINDS for kind in fit_kinds]), fit_cluster_ids)
        else:
            pos, _ = top3_similarity(fit_x, x[idx], fit_y == 1)
            neg, _ = top3_similarity(fit_x, x[idx], np.asarray([kind in NEGATIVE_KINDS for kind in fit_kinds]))
        taste_raw = float(taste["oof"][fit_positions[idx]]) if idx in fit_positions else float(x[idx] @ taste["w"] + taste["b"])
        values = dict(feature_rows.get(idx) or {})
        if ablate == "anchor":
            values["anchor"] = 0.0
        values.update({"taste": taste_raw, "sim_pos_top3": pos, "sim_neg_top3": neg, "contrast_margin": pos - neg})
        matrix.append([float(values.get(name, 0.0)) for name in FEATURE_NAMES])
    labeled = [n for n in fit_rows if examples[rows[n]]["source_kind"] != "stream_unlabeled"]
    n_pos = sum(int(y[rows[n]]) for n in labeled)
    n_neg = len(labeled) - n_pos
    trained = min(int((fit_y == 1).sum()), int((fit_y == 0).sum())) >= MIN_CLASS_EXAMPLES
    stage = "A_only" if trained else "untrained"
    means = np.zeros(len(FEATURE_NAMES))
    scales = np.ones(len(FEATURE_NAMES))
    coefficients = np.zeros(len(FEATURE_NAMES))
    intercept = 0.0
    full = np.asarray(matrix, dtype=np.float64)
    raw_all = full[:, 0] + 2 * full[:, 3] if matrix else np.asarray([])
    if matrix and labeled and n_pos >= 30 and n_neg >= 30 and ablate != "taste_only":
        stage = "AB"
        fit = full[labeled]
        means, scales = fit.mean(axis=0), fit.std(axis=0)
        scales = np.maximum(scales, 1e-3)
        design = (full - means) / scales
        fit_indices = np.asarray(rows)[labeled]
        beta = fit_logistic(design[labeled], y[fit_indices], weights[fit_indices], l2=8.0)
        intercept, coefficients = float(beta[0]), beta[1:]
        raw_all = intercept + design @ coefficients
    platt_a, platt_b, t8 = 1.0, 0.0, None
    median = float(np.median(_sigmoid(raw_all[fit_rows]))) if fit_rows else 0.5
    if val_rows:
        val_indices = np.asarray(rows)[val_rows]
        val_raw = np.asarray(raw_all)[val_rows]
        platt_a, platt_b = fit_platt(val_raw, y[val_indices], weights[val_indices])
        val_p = _sigmoid(platt_a * val_raw + platt_b)
        if stage == "AB":
            t8 = choose_t8(val_p, y[val_indices], np.ones(len(val_rows), dtype=bool))
    precision = precision_ci = pr_auc = auc = auc_ci = positive_rate = None
    if test_rows:
        test_indices = np.asarray(rows)[test_rows]
        test_y = y[test_indices]
        test_p = _sigmoid(platt_a * np.asarray(raw_all)[test_rows] + platt_b)
        selected = test_p >= t8 if stage == "AB" and t8 is not None else np.zeros(len(test_p), dtype=bool)
        precision = float(test_y[selected].mean()) if selected.any() else None
        hits = int(selected.sum())
        if hits:
            z = 1.96
            denominator = 1 + z * z / hits
            centre = (precision + z * z / (2 * hits)) / denominator
            margin = z * math.sqrt(precision * (1 - precision) / hits + z * z / (4 * hits * hits)) / denominator
            precision_ci = [max(0.0, centre - margin), min(1.0, centre + margin)]
        pr_auc = average_precision(test_y, test_p) if test_y.any() else None
        auc = roc_auc(test_y, test_p) if len(np.unique(test_y)) == 2 else None
        auc_ci = roc_auc_ci(test_y, test_p)
        positive_rate = float(test_y.mean())
    metrics = {"pr_auc": pr_auc, "roc_auc": auc, "roc_auc_ci": auc_ci,
               "positive_rate": positive_rate, "precision_at_8": precision, "precision_at_8_ci": precision_ci,
               "n_pos": int((y[valid_vec] == 1).sum()), "n_neg": int((y[valid_vec] == 0).sum()),
               "n_gold": int(gold_all.sum()), "n_gold_human": int(human_gold_all.sum()),
               "n_human_gold": int(human_gold_all.sum()), "n_reference": int(reference_all.sum()),
               "n_vector_title": int(valid_vec.sum()), "n_fit_pos": n_pos, "n_fit_neg": n_neg,
               "n_val": len(val_rows), "n_test": len(test_rows), "n_compared": 0,
               "paired_roc_auc": None, "paired_roc_auc_ci": None, "llm_roc_auc": None, "llm_roc_auc_ci": None}
    if len(test_rows) < 20:
        # Меньше 20 строк в отложенной выборке — точечные метрики не показываем, только счётчики.
        metrics.update({"pr_auc": None, "roc_auc": None, "roc_auc_ci": None, "precision_at_8": None,
                        "precision_at_8_ci": None, "metrics_status": "н/д, недостаточно данных"})
    else:
        metrics["metrics_status"] = "ok"
    metrics["cv"] = rolling_cv(examples, x, y, weights, valid_vec, rows, gold_rows, pi=pi)
    compared = [(n, pos) for pos, n in enumerate(test_rows) if llm_scores and llm_scores.get(rows[n]) is not None]
    if compared:
        positions = [pos for _, pos in compared]
        indices = np.asarray(rows)[[n for n, _ in compared]]
        paired_y = y[indices]
        paired_p = test_p[positions]
        llm = np.asarray([float(llm_scores[idx]) for idx in indices])
        enough_classes = min(int((paired_y == 1).sum()), int((paired_y == 0).sum())) >= MIN_CLASS_EXAMPLES
        metrics.update({"n_compared": len(compared),
                        "paired_roc_auc": roc_auc(paired_y, paired_p) if enough_classes else None,
                        "paired_roc_auc_ci": roc_auc_ci(paired_y, paired_p) if enough_classes else None,
                        "llm_roc_auc": roc_auc(paired_y, llm) if enough_classes else None,
                        "llm_roc_auc_ci": roc_auc_ci(paired_y, llm) if enough_classes else None})
    top = sorted(({"name": name, "weight": round(float(coefficients[i] * scales[i]), 5)}
                  for i, name in enumerate(FEATURE_NAMES)), key=lambda r: -abs(r["weight"]))[:6]
    state = {
        "version": "", "trained_at": "", "dim": int(x.shape[1]), "stage": stage, "ablation": ablate,
        "w_taste": taste["w"].tolist(), "b": float(taste["b"]), "alpha": float(taste["alpha"]), "pi": pi,
        "stage_b_weights": coefficients.tolist() if stage == "AB" else [],
        "stage_b_intercept": intercept, "feature_mean": means.tolist(), "feature_scale": scales.tolist(),
        "platt": [platt_a, platt_b], "t8": t8, "scale_median": median,
        "DUP_SIM": dup_sim, "MATCH_SIM": match_sim, "NEG_MARGIN": neg_margin,
        "criteria_vector": _unit(criteria_vector).tolist() if _unit(criteria_vector) is not None else [],
        "metrics": metrics,
        "top_features": top,
    }
    return _compact_state(state)


async def _cluster_vectors(cluster_ids: list[int], *, embed_titles: bool = True) -> dict[int, dict]:
    if not cluster_ids:
        return {}
    clusters = await db.fetchall(
        "SELECT c.id, c.project_id, c.title, c.centroid, c.source_count, c.item_count, c.last_seen, c.interest, "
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
        if vectors:
            out[row["id"]] = {**row, "vector": _unit(np.mean(vectors, axis=0)), "vector_source": "title"}
        else:
            out[row["id"]] = {**row, "vector": None, "vector_source": "missing"}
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
        "WHERE CASE editorial_examples.source_kind "
        "WHEN 'editor_approved' THEN 2 WHEN 'editor_rejected' THEN 2 WHEN 'stream_unlabeled' THEN 0 ELSE 1 END <= %s",
        (project_id, example["label"], example["source_kind"], example["hook_text"], vector,
         example.get("sample_weight", 1.0), example.get("cluster_id"), example.get("external_url"),
         Jsonb(example.get("meta") or {}), SOURCE_PRIORITY[example["source_kind"]]),
    )


async def _reference_examples(channel: str) -> list[dict]:
    url = f"https://t.me/s/{channel}"
    posts: dict[str, dict] = {}
    for _ in range(30):
        response = await ingest.http_get(url, {"User-Agent": ingest.BROWSER_UA})
        response.raise_for_status()
        page = telegram.parse_channel_page(response.text, channel)
        if not page:
            break
        for post in page:
            views = (post.get("meta") or {}).get("views")
            post["views"] = views
            posts[post["url"]] = post
        if len(posts) >= MAX_POSTS_PER_CHANNEL:
            break
        oldest = min(int(p["url"].rsplit("/", 1)[1]) for p in page)
        url = f"https://t.me/s/{channel}?before={oldest}"
        await asyncio.sleep(0.35)
    newest = sorted(posts.values(), key=lambda p: p["published_at"], reverse=True)[:MAX_POSTS_PER_CHANNEL]
    return classify_reference_posts(sorted(newest, key=lambda p: p["published_at"]))


async def sync_examples(project_id: int, *, include_auto_published: bool | None = None) -> dict:
    project = await db.fetchone("SELECT * FROM projects WHERE id = %s", (project_id,))
    if not project:
        return {"reference": 0, "editor": 0, "stream": 0, "auto_published": 0}
    if include_auto_published is None:
        include_auto_published = os.getenv("EDITORIAL_INCLUDE_AUTO_PUBLISHED", "").lower() in {"1", "true", "yes"}
    provider = get_provider()
    reference_count = 0
    channels = []
    for value in (project.get("reference_tg_channels") or [])[:MAX_CHANNELS]:
        try:
            channels.append(telegram.normalize_channel(value))
        except ValueError as e:
            log.info("project %s reference channel skipped: %s", project_id, e)
    for channel in channels:
        try:
            examples = await _reference_examples(channel)
            for start in range(0, len(examples), EMBED_BATCH):
                batch = examples[start:start + EMBED_BATCH]
                vectors = await provider.embed([e["hook_text"] for e in batch], project_id=project_id)
                for example, vector in zip(batch, vectors):
                    meta = dict(example.get("meta") or {})
                    unit = _unit(vector)
                    meta["vector_source"] = "title" if unit is not None else "missing"
                    if unit is None:
                        meta["excluded"] = True
                    example["meta"] = meta
                    await _upsert_example(project_id, example, unit)
            reference_count += len(examples)
        except Exception as e:
            log.info("reference channel %s not synchronized: %s", channel, e)
    await db.execute(
        "DELETE FROM editorial_examples e WHERE e.project_id = %s "
        "AND e.source_kind IN ('editor_approved', 'editor_rejected') "
        "AND COALESCE(e.meta->>'manual_label', '') <> 'true' AND NOT EXISTS ("
        "SELECT 1 FROM drafts d WHERE d.id = NULLIF(e.meta->>'draft_id', '')::bigint "
        "AND d.project_id = e.project_id AND NOT d.instant AND ("
        "(e.source_kind = 'editor_rejected' AND d.status = 'rejected') OR "
        "(e.source_kind = 'editor_approved' AND d.approved_by IS NOT NULL AND EXISTS ("
        "SELECT 1 FROM publications p WHERE p.draft_id = d.id AND p.status = 'sent'))))",
        (project_id,),
    )
    rejected = await db.fetchall(
        "SELECT id, cluster_ids, COALESCE(updated_at, created_at) AS decided_at, created_at FROM drafts "
        "WHERE project_id = %s AND status = 'rejected' AND NOT instant AND cardinality(cluster_ids) > 0",
        (project_id,),
    )
    approved = await db.fetchall(
        "SELECT d.id, d.cluster_ids, COALESCE(MAX(p.sent_at), d.updated_at, d.created_at) AS decided_at, d.created_at "
        "FROM drafts d JOIN publications p ON p.draft_id = d.id "
        "WHERE d.project_id = %s AND p.status = 'sent' AND d.approved_by IS NOT NULL AND NOT d.instant "
        "AND cardinality(d.cluster_ids) > 0 GROUP BY d.id, d.cluster_ids, d.updated_at, d.created_at",
        (project_id,),
    )
    relatives = {p["draft_id"]: p["relative"] for p in await stats.settled_posts(project_id)}
    manual_rows = await db.fetchall(
        "SELECT cluster_id FROM editorial_examples WHERE project_id = %s "
        "AND COALESCE(meta->>'manual_label', '') = 'true' AND cluster_id IS NOT NULL",
        (project_id,),
    )
    manual_cids = {int(r["cluster_id"]) for r in manual_rows}
    decisions = [("editor_rejected", row, 3.0) for row in rejected if row["cluster_ids"][0] not in manual_cids]
    decisions += [
        ("editor_approved", row, 3.0 * min(1.5, max(0.5, relatives.get(row["id"], 1.0))))
        for row in approved if row["cluster_ids"][0] not in manual_cids
    ]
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
        meta = {"draft_id": row["id"], "vector_source": "title" if vec is not None else "missing"}
        decided = row.get("decided_at") or row.get("created_at")
        if decided is not None:
            meta["decided_at"] = decided.isoformat()
            meta["published_at"] = decided.isoformat()
        if vec is None:
            meta["excluded"] = True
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
    await db.execute(
        "DELETE FROM editorial_examples WHERE project_id = %s AND source_kind = 'stream_unlabeled'", (project_id,),
    )
    positives = await db.fetchall(
        "SELECT hook_embedding FROM editorial_examples WHERE project_id = %s AND label = 1 AND hook_embedding IS NOT NULL "
        "AND COALESCE(meta->>'vector_source', 'title') = 'title'",
        (project_id,),
    )
    stream_count = 0
    if positives:
        limit = 3 * len(positives)
        stream = await db.fetchall(
            "SELECT c.id, c.title, c.last_seen FROM clusters c WHERE c.project_id = %s AND c.last_seen < now() - interval '3 days' "
            "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE c.id = ANY(d.cluster_ids)) "
            "AND NOT EXISTS (SELECT 1 FROM editorial_examples e WHERE e.project_id = c.project_id "
            "AND e.cluster_id = c.id AND e.source_kind IN ('editor_approved', 'editor_rejected')) "
            "ORDER BY c.last_seen DESC LIMIT %s", (project_id, limit),
        )
        stream_vectors = await _cluster_vectors([r["id"] for r in stream], embed_titles=True)
        positive_matrix = _normalize_rows([r["hook_embedding"] for r in positives])
        dup_sim = float(os.getenv("DUP_SIM", DEFAULT_DUP_SIM))
        for row in stream:
            cluster = stream_vectors.get(row["id"])
            if not cluster or cluster["vector"] is None or cluster.get("vector_source") != "title":
                continue
            if float(np.max(positive_matrix @ cluster["vector"])) >= dup_sim:
                continue
            hook = extract_hook_text(row["title"])
            if not hook:
                continue
            meta = {"vector_source": "title"}
            if row.get("last_seen") is not None:
                meta["published_at"] = row["last_seen"].isoformat()
            await _upsert_example(project_id, {"label": 0, "source_kind": "stream_unlabeled", "hook_text": hook,
                                               "sample_weight": 0.3, "cluster_id": row["id"],
                                               "meta": meta}, cluster["vector"])
            stream_count += 1
    return {"reference": reference_count, "editor": editor_count, "stream": stream_count, "auto_published": auto_count}


async def _feature_data(project_id: int, cluster_ids: list[int]) -> dict[int, dict]:
    clusters = await _cluster_vectors(cluster_ids, embed_titles=False)
    if not clusters:
        return {}
    items = await db.fetchall(
        "SELECT i.cluster_id, i.topic_score, i.published_at, s.performance FROM items i "
        "LEFT JOIN sources s ON s.id = i.source_id WHERE i.cluster_id = ANY(%s) AND i.status = 'clustered'",
        (list(clusters),),
    )
    published = await db.fetchall(
        "SELECT id, published_at, published_centroid FROM clusters WHERE project_id = %s "
        "AND published_centroid IS NOT NULL AND published_at IS NOT NULL", (project_id,),
    )
    by_cluster: dict[int, list] = {cid: [] for cid in clusters}
    for item in items:
        by_cluster[item["cluster_id"]].append(item)
    now = utcnow()
    out = {}
    for cid, cluster in clusters.items():
        rows = by_cluster[cid]
        ref_time = cluster.get("last_seen") or now
        topic_values = [float(r["topic_score"]) for r in rows if r["topic_score"] is not None]
        performance = [float(r["performance"]) for r in rows if r["performance"] is not None]
        recent = sum(
            0 <= (ref_time - r["published_at"]).total_seconds() <= 6 * 3600
            for r in rows if r.get("published_at") is not None
        )
        centroid = _unit(cluster.get("centroid"))
        if centroid is None:
            centroid = cluster["vector"]
        recent_sim = 0.0
        if centroid is not None and published:
            prior = [
                r["published_centroid"] for r in published
                if r["id"] != cid and r["published_at"] <= ref_time
                and (ref_time - r["published_at"]).total_seconds() <= 72 * 3600
            ]
            if prior:
                published_matrix = _normalize_rows(prior)
                if len(published_matrix) and published_matrix.shape[1] == len(centroid):
                    recent_sim = max(0.0, float(np.max(published_matrix @ centroid)))
        out[cid] = {
            "recent_published_sim": recent_sim,
            "coverage": scoring.coverage(cluster["source_count"]),
            "velocity": scoring.velocity(recent),
            "topic_fit": float(np.mean(topic_values)) if topic_values else 0.5,
            "source_perf": float(np.mean(performance)) if performance else 1.0,
        }
    return out


async def load_bank(project_id: int, version: str) -> dict:
    key = (project_id, version)
    if key in _BANK_CACHE:
        return _BANK_CACHE[key]
    rows = await db.fetchall(
        "SELECT id, label, source_kind, hook_text, hook_embedding, cluster_id FROM editorial_examples "
        "WHERE project_id = %s AND hook_embedding IS NOT NULL AND COALESCE(meta->>'vector_source', 'title') = 'title' ORDER BY id",
        (project_id,),
    )
    dim_row = next((r for r in rows if r["hook_embedding"] is not None), None)
    dim = len(dim_row["hook_embedding"]) if dim_row else 0
    rows = [r for r in rows if len(r["hook_embedding"]) == dim]
    bank = {"vectors": np.asarray([r["hook_embedding"] for r in rows], dtype=np.float32).reshape(-1, dim),
            "labels": [r["label"] for r in rows], "source_kinds": [r["source_kind"] for r in rows],
            "hooks": [r["hook_text"] for r in rows], "cluster_ids": [r["cluster_id"] for r in rows]}
    _BANK_CACHE.clear()
    _BANK_CACHE[key] = bank
    return bank


def local_reason(score: float, contributions: dict, bank: dict, fallback: bool = False) -> str:
    if fallback:
        return "Модель вкуса ещё не обучена: оценка по теме, охвату и критериям канала, максимум 6,5."
    idx = contributions.get("_pos_idx") if score >= 5 else contributions.get("_neg_idx")
    if idx is None:
        idx = contributions.get("_pos_idx") if contributions.get("_pos_idx") is not None else contributions.get("_neg_idx")
    prefix = "Нет близкого примера эталона или редактора"
    if idx is not None and 0 <= int(idx) < len(bank.get("hooks") or []):
        hook = bank["hooks"][int(idx)][:80]
        similarity = contributions.get("_pos_sim" if idx == contributions.get("_pos_idx") else "_neg_sim", 0.0)
        prefix = f"Похоже на пример «{hook}» (сходство {similarity:.2f})"
    ignored = {"_probability", "_pos_idx", "_neg_idx", "_pos_sim", "_neg_sim"}
    largest = sorted(((name, value) for name, value in contributions.items() if name not in ignored),
                     key=lambda pair: -abs(pair[1]))[:2]
    suffix = "; ".join(f"{FEATURE_LABELS.get(name, name)} {value:+.2f}" for name, value in largest)
    return f"{prefix}. {suffix}"[:200]


async def evaluate_interest_local(project: dict, cluster_ids: list[int]) -> dict[int, tuple[float, str]]:
    if not cluster_ids:
        return {}
    state = project.get("editorial_model_state") or {}
    provider = get_provider()
    data = await _feature_data(project["id"], cluster_ids)
    clusters = await _cluster_vectors(cluster_ids)
    version = str(state.get("version") or "")
    bank = await load_bank(project["id"], version) if version else {"vectors": np.empty((0, 0)), "hooks": []}
    criteria = _unit(state.get("criteria_vector"))
    out = {}
    for cid in cluster_ids:
        cluster = clusters.get(cid)
        if not cluster:
            continue
        feats = dict(data.get(cid) or {})
        vec = cluster["vector"]
        if criteria is not None and vec is not None and criteria.shape == vec.shape:
            feats["criteria_fit"] = max(0.0, float(criteria @ vec))
        else:
            feats["criteria_fit"] = 0.5
        feats["title"] = cluster["title"]
        scale, promo = anchor_features(cluster["title"])
        feats["anchor"] = max(0.0, scale - promo)
        cold = (not state or provider.name == "stub" or vec is None or not state.get("w_taste")
                or state.get("stage") == "untrained")
        if cold:
            score, contributions = fallback_score(feats)
            reason = local_reason(score, contributions, bank, fallback=True)
        else:
            score, contributions = score_features(state, bank, vec, feats)
            reason = local_reason(score, contributions, bank)
        out[cid] = (round(float(score), 3), reason)
    return out


async def train_project(project_id: int) -> dict:
    project = await db.fetchone("SELECT * FROM projects WHERE id = %s", (project_id,))
    examples = await db.fetchall(
        "SELECT * FROM editorial_examples WHERE project_id = %s AND hook_embedding IS NOT NULL "
        "AND COALESCE(meta->>'vector_source', 'title') = 'title' ORDER BY id", (project_id,),
    )
    if not project or not examples:
        raise ValueError("Нет примеров для обучения редакционной модели")
    dim = len(examples[0]["hook_embedding"])
    examples = [e for e in examples if len(e["hook_embedding"]) == dim]
    vectors = np.asarray([e["hook_embedding"] for e in examples], dtype=np.float32)
    feature_rows: dict[int, dict] = {}
    direct_ids = list({
        e["cluster_id"] for e in examples
        if e.get("cluster_id") is not None and not e["source_kind"].startswith("reference_") and e["source_kind"] != "auto_published"
    })
    cluster_features = await _feature_data(project_id, direct_ids)
    for idx, example in enumerate(examples):
        cid = example.get("cluster_id")
        if cid in cluster_features and not example["source_kind"].startswith("reference_") and example["source_kind"] != "auto_published":
            feature_rows[idx] = dict(cluster_features[cid])
            scale, promo = anchor_features(example["hook_text"])
            feature_rows[idx]["anchor"] = max(0.0, scale - promo)
    provider = get_provider()
    criteria_vector = None
    if provider.name != "stub" and project.get("interest_criteria"):
        criteria_vector = (await provider.embed([project["interest_criteria"]], project_id=project_id))[0]
    criteria_unit = _unit(criteria_vector)
    if criteria_unit is not None and len(criteria_unit) == dim:
        for idx in feature_rows:
            feature_rows[idx]["criteria_fit"] = max(0.0, float(criteria_unit @ _unit(vectors[idx])))
    interest_by_cid = {
        r["id"]: r["interest"]
        for r in (await db.fetchall("SELECT id, interest FROM clusters WHERE id = ANY(%s)", (direct_ids,)) if direct_ids else [])
    }
    llm_scores = {}
    for idx, example in enumerate(examples):
        cid = example.get("cluster_id")
        interest = interest_by_cid.get(cid)
        if example["source_kind"] in {"editor_approved", "editor_rejected"} and interest is not None:
            llm_scores[idx] = float(interest)
    match_sim = float(os.getenv("MATCH_SIM", DEFAULT_MATCH_SIM))
    state = train_model(examples, vectors, feature_rows, criteria_vector,
                        dup_sim=float(os.getenv("DUP_SIM", DEFAULT_DUP_SIM)), match_sim=match_sim,
                        neg_margin=float(os.getenv("NEG_MARGIN", DEFAULT_NEG_MARGIN)), llm_scores=llm_scores)
    now = utcnow()
    state["trained_at"] = now.isoformat()
    state["version"] = now.strftime("%Y%m%d%H%M%S")
    state = _compact_state(state)
    await db.execute("UPDATE projects SET editorial_model_state = %s, editorial_actions_since_train = 0 WHERE id = %s",
                     (Jsonb(state), project_id))
    _BANK_CACHE.pop((project_id, state["version"]), None)
    return state


async def schedule_training(project_id: int) -> None:
    await jobs.enqueue("train_editorial_model", {"project_id": project_id}, dedupe_key=f"editorial:{project_id}")


async def register_editorial_action(project_id: int) -> None:
    row = await db.fetchone(
        "UPDATE projects SET editorial_actions_since_train = editorial_actions_since_train + 1 WHERE id = %s "
        "RETURNING editorial_actions_since_train", (project_id,),
    )
    if row and row["editorial_actions_since_train"] >= 5:
        await schedule_training(project_id)


@jobs.handler("train_editorial_model")
async def train_editorial_model(payload: dict) -> None:
    project_id = int(payload["project_id"])
    async with db.advisory_lock(db.AdvisoryLock.PROJECT_EDITORIAL_TRAIN, project_id) as got:
        if not got:
            raise jobs.Retry(5)
        try:
            await sync_examples(project_id)
            project = await db.fetchone("SELECT interest_mode FROM projects WHERE id = %s", (project_id,))
            from . import interest, taste_model

            if interest.hybrid_enabled(project):
                state = await taste_model.train_taste_project(project_id)
            else:
                state = await train_project(project_id)
            log.info("editorial model for project %s trained: %s", project_id, state["stage"])
        except ValueError as e:
            log.info("editorial model for project %s not trained: %s", project_id, e)
