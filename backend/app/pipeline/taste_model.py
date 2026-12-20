"""Лёгкая модель вкуса на линейной логистической регрессии (scikit-learn только при обучении, numpy в рантайме)."""
from collections import defaultdict
from collections.abc import Sequence
import json
import logging
import math

import numpy as np
from psycopg.types.json import Jsonb

from .. import db
from ..providers import get_provider
from ..textutil import utcnow
from .interest import compute_rank_score

log = logging.getLogger("pulse.taste_model")


def prevalence_baseline(y) -> float:
    """Базовый уровень AP/Precision при случайном или константном ранжировании (доля позитивов)."""
    arr = np.asarray(y, dtype=int)
    return float(arr.mean()) if len(arr) else 0.0


def _pr_points(y: np.ndarray, scores: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Строит tie-aware точки PR-кривой (recall, precision) по уникальным порогам оценок."""
    y = np.asarray(y, dtype=int)
    scores = np.asarray(scores, dtype=float)
    positives = int(y.sum())
    if not len(y) or not positives:
        return np.asarray([0.0], dtype=float), np.asarray([1.0], dtype=float)
    order = np.argsort(-scores, kind="mergesort")
    sorted_scores = scores[order]
    sorted_y = y[order]
    # Объединяем одинаковые оценки в один порог (как sklearn.metrics.precision_recall_curve)
    distinct = np.flatnonzero(np.diff(sorted_scores))
    ends = np.r_[distinct, len(sorted_y) - 1]
    tps = np.cumsum(sorted_y)[ends]
    fps = (ends + 1) - tps
    recall = tps / float(positives)
    precision = tps / (tps + fps).astype(float)
    return np.r_[0.0, recall], np.r_[1.0, precision]


def average_precision(y, scores) -> float:
    """Вычисляет tie-aware Average Precision (ступенчатый интеграл, эквивалент sklearn average_precision_score).

    При константных оценках возвращает долю положительных примеров (prevalence baseline)
    и не зависит от исходного порядка строк.
    """
    y_arr = np.asarray(y, dtype=int)
    if not len(y_arr) or not int(y_arr.sum()):
        return 0.0
    recall, precision = _pr_points(y_arr, np.asarray(scores, dtype=float))
    return float(np.sum(np.diff(recall) * precision[1:]))


def pr_auc_trapezoid(y, scores) -> float:
    """Вычисляет площадь под PR-кривой методом трапеций (отличается от ступенчатого AP при малом числе точек)."""
    y_arr = np.asarray(y, dtype=int)
    if not len(y_arr) or not int(y_arr.sum()):
        return 0.0
    recall, precision = _pr_points(y_arr, np.asarray(scores, dtype=float))
    # По конвенции PR-кривая начинается в (0, precision[1]) либо (0, 1); используем стандартную трапецию по уникальным порогам
    # (на первом участке recall[0]=0 -> recall[1], precision[0]=precision[1] для константного предсказания = prevalence)
    p = precision.copy()
    if len(p) > 1:
        p[0] = p[1]
    return float(np.trapezoid(p, recall)) if hasattr(np, "trapezoid") else float(np.trapz(p, recall))


def roc_auc(y, scores) -> float:
    """Вычисляет tie-aware ROC-AUC без scikit-learn."""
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


def precision_at_k(y, scores, k: int = 5) -> float:
    """Вычисляет tie-aware Precision@k (математическое ожидание при равных оценках на границе топ-k).

    Инвариантно к перестановкам строк с одинаковым скором; при константных оценках равно доле позитивов.
    """
    y = np.asarray(y, dtype=int)
    s = np.asarray(scores, dtype=float)
    n = len(y)
    if not n or k <= 0:
        return 0.0
    k_eff = min(int(k), n)
    order = np.argsort(-s, kind="mergesort")
    cutoff_score = s[order[k_eff - 1]]
    above = s > cutoff_score
    n_above = int(above.sum())
    p_above = float(y[above].sum())
    rem = k_eff - n_above
    if rem <= 0:
        return float(p_above / k_eff)
    tied = s == cutoff_score
    n_tied = int(tied.sum())
    p_tied = float(y[tied].sum())
    expected_hits = p_above + rem * (p_tied / float(n_tied))
    return float(expected_hits / k_eff)


def bootstrap_metrics(y, scores, *, k: int = 5, rounds: int = 1000, seed: int = 17) -> dict:
    """Оценивает доверительные интервалы метрик методом bootstrap (1000 итераций)."""
    y = np.asarray(y, dtype=int)
    scores = np.asarray(scores, dtype=float)
    pos_rate = float(y.mean()) if len(y) else None
    if len(y) < 20 or len(np.unique(y)) < 2:
        return {
            "metrics_status": "н/д, недостаточно данных",
            "pr_auc": None, "pr_auc_ci": None,
            "roc_auc": None, "roc_auc_ci": None,
            "positive_rate": pos_rate, "positive_rate_ci": None,
            "precision_at_5": None, "precision_at_5_ci": None,
            "precision_at_10": None, "precision_at_10_ci": None,
        }
    rng = np.random.default_rng(seed)
    pr_vals, roc_vals, pos_vals, p5_vals, p10_vals = [], [], [], [], []
    for _ in range(rounds):
        idx = rng.integers(0, len(y), len(y))
        sy, ss = y[idx], scores[idx]
        pos_vals.append(float(sy.mean()))
        p5_vals.append(precision_at_k(sy, ss, 5))
        p10_vals.append(precision_at_k(sy, ss, 10))
        if len(np.unique(sy)) == 2:
            pr_vals.append(average_precision(sy, ss))
            roc_vals.append(roc_auc(sy, ss))

    def ci(vals: list[float]) -> list[float] | None:
        return [float(v) for v in np.percentile(vals, [2.5, 97.5])] if vals else None

    return {
        "metrics_status": "ok",
        "pr_auc": average_precision(y, scores), "pr_auc_ci": ci(pr_vals),
        "roc_auc": roc_auc(y, scores), "roc_auc_ci": ci(roc_vals),
        "positive_rate": pos_rate, "positive_rate_ci": ci(pos_vals),
        "precision_at_5": precision_at_k(y, scores, 5), "precision_at_5_ci": ci(p5_vals),
        "precision_at_10": precision_at_k(y, scores, 10), "precision_at_10_ci": ci(p10_vals),
    }

MIN_CLASS_EXAMPLES = 15
MAX_STATE_BYTES = 20_000
MAX_KNN_BANK = 2000
DEFAULT_BLEND_WEIGHT = 0.7
BLEND_GRID = (0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)
WINDOW_MIN = 20
WINDOW_LIMIT = 100
WINDOW_HOURS = 72
META_FEATURE_NAMES = (
    "z_lin",
    "top3_pos",
    "knn_margin",
    "source_prior",
    "topic_fit",
    "log_sources",
    "ad_flag",
)


def l2_normalize(vectors: np.ndarray) -> np.ndarray:
    arr = np.asarray(vectors, dtype=np.float64)
    if arr.ndim == 1:
        norm = float(np.linalg.norm(arr))
        return arr / norm if norm > 1e-12 else np.zeros_like(arr)
    norms = np.maximum(np.linalg.norm(arr, axis=1, keepdims=True), 1e-12)
    return arr / norms


def assert_no_leakage(dev_rows: Sequence[dict], test_rows: Sequence[dict]) -> None:
    """Проверяет отсутствие пересечения между dev и test по cluster_id и event_group."""
    dev_cids = {r.get("cluster_id") for r in dev_rows if r.get("cluster_id") is not None}
    test_cids = {r.get("cluster_id") for r in test_rows if r.get("cluster_id") is not None}
    overlap_cids = dev_cids & test_cids
    assert not overlap_cids, f"Утечка cluster_id между dev и test: {overlap_cids}"

    dev_groups = {str(r.get("event_group")).strip() for r in dev_rows if str(r.get("event_group") or "").strip()}
    test_groups = {str(r.get("event_group")).strip() for r in test_rows if str(r.get("event_group") or "").strip()}
    overlap_groups = dev_groups & test_groups
    assert not overlap_groups, f"Утечка event_group между dev и test: {overlap_groups}"


def _group_key(row: dict, index: int) -> str:
    for key in ("event_group", "group_id", "cluster_id"):
        val = row.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return f"row:{index}"


def _observed_ts(row: dict, index: int) -> str:
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    for val in (
        row.get("decided_at"),
        meta.get("decided_at"),
        row.get("published_at"),
        meta.get("published_at"),
        row.get("created_at"),
    ):
        if val is not None and str(val).strip():
            return str(val).strip()
    return f"{index:08d}"


def build_grouped_cv_splits_with_kind(
    rows: Sequence[dict],
    y: np.ndarray,
    n_splits: int = 5,
) -> tuple[list[tuple[np.ndarray, np.ndarray]], str]:
    """Формирует сплиты кросс-валидации по расширяющемуся окну (или стратифицированным группам) без разрыва event_group."""
    groups: dict[str, list[int]] = defaultdict(list)
    for idx, row in enumerate(rows):
        groups[_group_key(row, idx)].append(idx)

    ordered = sorted(groups.items(), key=lambda item: (min(_observed_ts(rows[i], i) for i in item[1]), min(item[1])))
    total_groups = len(ordered)
    actual_splits = min(max(2, n_splits), max(2, total_groups // 4))
    block_size = max(1, total_groups // (actual_splits + 1))
    warmup = total_groups - actual_splits * block_size

    expanding: list[tuple[np.ndarray, np.ndarray]] = []
    for k in range(actual_splits):
        cut_start = warmup + k * block_size
        cut_end = cut_start + block_size if k < actual_splits - 1 else total_groups
        tr_g = ordered[:cut_start]
        va_g = ordered[cut_start:cut_end]
        tr_idx = np.asarray([i for _, g_ids in tr_g for i in g_ids], dtype=int)
        va_idx = np.asarray([i for _, g_ids in va_g for i in g_ids], dtype=int)
        tr_keys = {g for g, _ in tr_g}
        va_keys = {g for g, _ in va_g}
        assert not (tr_keys & va_keys), "Пересечение event_group внутри кросс-валидации"
        if len(np.unique(y[tr_idx])) == 2 and len(np.unique(y[va_idx])) == 2:
            expanding.append((tr_idx, va_idx))

    if expanding:
        covered_rows = sum(len(va) for _, va in expanding)
        va_rates = [float(y[va].mean()) for _, va in expanding]
        prevalence_swing = max(va_rates) - min(va_rates)
        min_folds = max(2, actual_splits - 1)
        min_rows = max(WINDOW_MIN, int(0.55 * len(rows)))
        if len(expanding) >= min_folds and covered_rows >= min_rows and prevalence_swing <= 0.50:
            return expanding, "expanding/grouped by event_group on dev"

    # Если при монотонном разбиении блоки вырождаются или доля классов резко скачет между днями,
    # раскладываем группы по стратифицированным фолдам без разрыва event_group.
    folds_lists: list[list[int]] = [[] for _ in range(actual_splits)]
    fold_group_keys: list[set[str]] = [set() for _ in range(actual_splits)]
    pos_groups = [item for item in ordered if any(y[i] == 1 for i in item[1])]
    neg_groups = [item for item in ordered if all(y[i] == 0 for i in item[1])]
    for pos_idx, (g_key, g_ids) in enumerate(pos_groups):
        target_fold = pos_idx % actual_splits
        folds_lists[target_fold].extend(g_ids)
        fold_group_keys[target_fold].add(g_key)
    for neg_idx, (g_key, g_ids) in enumerate(neg_groups):
        target_fold = neg_idx % actual_splits
        folds_lists[target_fold].extend(g_ids)
        fold_group_keys[target_fold].add(g_key)

    fallback_splits: list[tuple[np.ndarray, np.ndarray]] = []
    for k in range(actual_splits):
        va_set = set(folds_lists[k])
        tr_idx = np.asarray([i for i in range(len(rows)) if i not in va_set], dtype=int)
        va_idx = np.asarray(sorted(va_set), dtype=int)
        va_keys = fold_group_keys[k]
        tr_keys = set().union(*(fold_group_keys[j] for j in range(actual_splits) if j != k))
        assert not (tr_keys & va_keys), "Пересечение event_group внутри кросс-валидации"
        if len(tr_idx) and len(va_idx) and len(np.unique(y[tr_idx])) == 2 and len(np.unique(y[va_idx])) == 2:
            fallback_splits.append((tr_idx, va_idx))
    return fallback_splits, "stratified_group by event_group on dev"


def build_grouped_cv_splits(
    rows: Sequence[dict],
    y: np.ndarray,
    n_splits: int = 5,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Формирует сплиты кросс-валидации без разрыва event_group."""
    splits, _ = build_grouped_cv_splits_with_kind(rows, y, n_splits=n_splits)
    return splits


def _compact_state(state: dict) -> dict:
    out = dict(state)
    for drop_taste_copy in (False, True):
        if drop_taste_copy and out.get("w") and out.get("w_taste"):
            out["w_taste"] = []
        for decimals in (6, 5, 4, 3):
            if out.get("w"):
                out["w"] = [round(float(v), decimals) for v in state["w"]]
            if not drop_taste_copy and out.get("w_taste"):
                out["w_taste"] = [round(float(v), decimals) for v in state["w_taste"]]
            if out.get("window_z"):
                out["window_z"] = [round(float(v), 4) for v in state["window_z"][:WINDOW_LIMIT]]
            encoded = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded) <= MAX_STATE_BYTES:
                return out
    out["window_z"] = (out.get("window_z") or [])[:50]
    return out


def serialized_state_size(state: dict) -> int:
    return len(json.dumps(_compact_state(state), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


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


def _extract_source_count(row: dict) -> float:
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    for val in (row.get("source_count"), row.get("item_count"), meta.get("source_count")):
        if val is not None and str(val).strip() != "":
            try:
                return max(1.0, float(val))
            except (TypeError, ValueError):
                pass
    return 1.0


def build_meta_features(
    z_lin: np.ndarray,
    top3_pos: np.ndarray,
    top3_neg: np.ndarray,
    source_priors: np.ndarray,
    topic_fits: Sequence[float | None],
    source_counts: Sequence[float],
    titles: Sequence[str],
) -> np.ndarray:
    """Формирует матрицу признаков второго уровня (единую для обучения, оценки и продакшена)."""
    from .editorial_model import is_ad

    z_arr = np.asarray(z_lin, dtype=np.float64)
    p_arr = np.asarray(top3_pos, dtype=np.float64)
    n_arr = np.asarray(top3_neg, dtype=np.float64)
    sp_arr = np.asarray(source_priors, dtype=np.float64)
    tf_arr = np.asarray([0.5 if v is None else float(v) for v in topic_fits], dtype=np.float64)
    sc_arr = np.log1p(np.maximum(0.0, np.asarray(source_counts, dtype=np.float64) - 1.0))
    ad_arr = np.asarray([1.0 if is_ad(str(t or "")) else 0.0 for t in titles], dtype=np.float64)
    return np.column_stack([z_arr, p_arr, p_arr - n_arr, sp_arr, tf_arr, sc_arr, ad_arr])


def score_meta_proba(state: dict | None, meta_x: np.ndarray) -> np.ndarray | None:
    """Вычисляет откалиброванную оценку 0..10 = 10 * P(approved | x) в numpy без scikit-learn."""
    if not state or state.get("stage") != "trained":
        return None
    meta = state.get("meta_model")
    if not isinstance(meta, dict) or not meta.get("w"):
        return None
    w = np.asarray(meta["w"], dtype=np.float64)
    mean = np.asarray(meta["mean"], dtype=np.float64)
    std = np.maximum(np.asarray(meta["std"], dtype=np.float64), 1e-6)
    b = float(meta.get("b", 0.0))
    if meta_x.ndim != 2 or meta_x.shape[1] != len(w):
        return None
    x_std = (meta_x - mean) / std
    logits = np.clip(x_std @ w + b, -30.0, 30.0)
    probs = 1.0 / (1.0 + np.exp(-logits))
    return np.round(np.clip(10.0 * probs, 0.0, 10.0), 4)


def predict_taste_scores(
    state: dict | None,
    vectors: np.ndarray,
    *,
    pos_vecs: np.ndarray,
    neg_vecs: np.ndarray,
    query_ids: Sequence | None = None,
    pos_ids: Sequence | None = None,
    neg_ids: Sequence | None = None,
    source_ids: Sequence | None = None,
    topic_fits: Sequence[float | None] | None = None,
    source_counts: Sequence[float] | None = None,
    titles: Sequence[str] | None = None,
) -> np.ndarray | None:
    """Единый рантайм- и офлайн-скоринг локальной модели вкуса (2-уровневый стекинг, 0..10)."""
    if not state or state.get("stage") != "trained" or not len(vectors):
        return None
    weights = state.get("w") or state.get("w_taste")
    if not weights:
        return None
    w = np.asarray(weights, dtype=np.float64)
    vecs = l2_normalize(np.asarray(vectors, dtype=np.float64))
    if vecs.ndim != 2 or vecs.shape[1] != len(w):
        return None
    n = len(vecs)
    z_lin = vecs @ w + float(state.get("b", 0.0))
    has_knn = len(pos_vecs) > 0 and len(neg_vecs) > 0
    if has_knn:
        top3_pos, top3_neg = _knn_pair(
            vecs, pos_vecs, neg_vecs,
            query_ids=query_ids, pos_ids=pos_ids, neg_ids=neg_ids,
        )
    else:
        top3_pos = np.zeros(n, dtype=np.float64)
        top3_neg = np.zeros(n, dtype=np.float64)

    source_bonuses = state.get("source_bonuses") or {}
    if source_ids is not None:
        sp = np.asarray(
            [float(source_bonuses.get(str(sid), 0.0)) if sid is not None else 0.0 for sid in source_ids],
            dtype=np.float64,
        )
    else:
        sp = np.zeros(n, dtype=np.float64)
    tf_list = list(topic_fits) if topic_fits is not None else [None] * n
    sc_list = list(source_counts) if source_counts is not None else [1.0] * n
    title_list = list(titles) if titles is not None else [""] * n

    meta_x = build_meta_features(z_lin, top3_pos, top3_neg, sp, tf_list, sc_list, title_list)
    scores = score_meta_proba(state, meta_x)
    if scores is None:
        return None

    shrink = confidence_shrink_factor(state)
    if shrink < 1.0:
        scores = np.round(5.0 + shrink * (scores - 5.0), 4)
    return scores


def _knn_pair(
    query_vecs: np.ndarray,
    pos_vecs: np.ndarray,
    neg_vecs: np.ndarray,
    *,
    query_ids: Sequence | None = None,
    pos_ids: Sequence | None = None,
    neg_ids: Sequence | None = None,
    k: int = 3,
) -> tuple[np.ndarray, np.ndarray]:
    """Среднее косинусное сходство с k ближайшими позитивами и негативами, исключая совпадение по id."""
    n = len(query_vecs)
    if not n or not len(pos_vecs) or not len(neg_vecs):
        return np.zeros(n, dtype=np.float64), np.zeros(n, dtype=np.float64)

    def _top_mean(bank_vecs: np.ndarray, bank_ids: Sequence | None) -> np.ndarray:
        sims = query_vecs @ bank_vecs.T
        if query_ids is not None and bank_ids is not None:
            q_arr = np.asarray(query_ids, dtype=object)[:, None]
            b_arr = np.asarray(bank_ids, dtype=object)[None, :]
            same = (q_arr != None) & (q_arr == b_arr)  # noqa: E711
            if same.any():
                out = np.zeros(n, dtype=np.float64)
                for row_i in range(n):
                    valid = sims[row_i, ~same[row_i]]
                    if len(valid):
                        valid_sorted = np.sort(valid)
                        out[row_i] = float(valid_sorted[-min(k, len(valid_sorted)):].mean())
                return out
        take = min(k, sims.shape[1])
        return np.sort(sims, axis=1)[:, -take:].mean(axis=1)

    return _top_mean(pos_vecs, pos_ids), _top_mean(neg_vecs, neg_ids)


def _compute_source_bonuses(
    source_ids: Sequence,
    y: np.ndarray,
    indices: Sequence[int] | np.ndarray,
    prior: float,
    smoothing: float = 5.0,
) -> dict[str, float]:
    pos: dict[str, float] = defaultdict(float)
    tot: dict[str, float] = defaultdict(float)
    for i in indices:
        sid = source_ids[int(i)]
        if sid is not None:
            key = str(sid)
            tot[key] += 1.0
            pos[key] += float(y[int(i)])
    return {
        key: round((pos[key] + smoothing * prior) / (tot[key] + smoothing) - prior, 4)
        for key in tot
    }


def _deduplicate_examples(examples: Sequence[dict]) -> list[dict]:
    """Дедуплицирует примеры по cluster_id: приоритет у manual_label=true, затем у большего id."""
    by_cid: dict[int, dict] = {}
    no_cid: list[dict] = []
    for row in examples:
        cid = row.get("cluster_id")
        if cid is None:
            no_cid.append(row)
            continue
        cid_int = int(cid)
        prev = by_cid.get(cid_int)
        if prev is None:
            by_cid[cid_int] = row
            continue
        cur_man = str((row.get("meta") or {}).get("manual_label") or "").lower() == "true"
        prev_man = str((prev.get("meta") or {}).get("manual_label") or "").lower() == "true"
        if (cur_man and not prev_man) or (cur_man == prev_man and int(row.get("id") or 0) > int(prev.get("id") or 0)):
            by_cid[cid_int] = row
    deduped = list(by_cid.values()) + no_cid
    deduped.sort(key=lambda r: int(r.get("id") or 0))
    return deduped


def _cv_roc_ci(state: dict | None) -> tuple[float, float] | None:
    if not state:
        return None
    cv = (state.get("metrics") or {}).get("cv") or state.get("cv") or {}
    ci = cv.get("roc_auc_ci") or (cv.get("ci95") or {}).get("roc_auc")
    if isinstance(ci, (list, tuple)) and len(ci) == 2:
        try:
            return float(ci[0]), float(ci[1])
        except (TypeError, ValueError):
            return None
    return None


def confidence_shrink_factor(state: dict | None) -> float:
    """Коэффициент сжатия оценок к нейтральному баллу 5.0 (0..1) на основе ДИ ROC-AUC кросс-валидации."""
    if not state or state.get("stage") != "trained":
        return 0.0
    ci = _cv_roc_ci(state)
    if ci is None or ci[0] > 0.5:
        return 1.0
    cv = (state.get("metrics") or {}).get("cv") or state.get("cv") or {}
    roc_val = cv.get("roc_auc")
    roc = float(roc_val) if roc_val is not None else 0.5
    return round(max(0.0, min(1.0, (roc - 0.5) / 0.15)), 4)


def _should_keep_champion(prev_state: dict | None, new_state: dict) -> tuple[bool, str | None]:
    """Проверяет, стоит ли сохранить прошлую подтверждённую модель (Champion) при регрессии новой (Challenger)."""
    if not prev_state or prev_state.get("stage") != "trained":
        return False, None
    if not prev_state.get("w") or prev_state.get("dim") != new_state.get("dim"):
        return False, None
    if new_state.get("stage") != "trained":
        return False, None
    prev_ci = _cv_roc_ci(prev_state)
    if prev_ci is None or prev_ci[0] <= 0.5:
        return False, None
    prev_cv = (prev_state.get("metrics") or {}).get("cv") or prev_state.get("cv") or {}
    prev_roc_raw = prev_cv.get("roc_auc")
    if prev_roc_raw is None:
        return False, None
    prev_roc = float(prev_roc_raw)
    if prev_roc < 0.58:
        return False, None

    new_cv = (new_state.get("metrics") or {}).get("cv") or new_state.get("cv") or {}
    new_roc_raw = new_cv.get("roc_auc")
    if new_roc_raw is None:
        return False, None
    new_roc = float(new_roc_raw)
    new_ci = _cv_roc_ci(new_state)
    if new_roc <= 0.52:
        return True, "challenger_roc_at_or_below_chance"
    if new_ci is not None and new_ci[0] <= 0.5 and (prev_roc - new_roc) > 0.12:
        return True, "cv_regression"
    return False, None


def fit_taste_model(
    examples: Sequence[dict],
    vectors: np.ndarray,
    *,
    llm_scores: dict[int, float] | None = None,
    meta_feature_subset: Sequence[str] | None = None,
    seed: int = 42,
) -> dict:
    """Обучает L2-регуляризованную логистическую регрессию с подбором C по Group CV на dev.
    Возвращает компактное состояние (<= 20 КБ) для projects.editorial_model_state."""
    x_all = l2_normalize(vectors)
    dim = int(x_all.shape[1]) if x_all.ndim == 2 and len(x_all) else 0
    valid_indices = [
        i for i, e in enumerate(examples)
        if (e.get("meta") or {}).get("vector_source", "title") == "title"
        and not bool((e.get("meta") or {}).get("excluded"))
        and int(e.get("label", -1)) in {0, 1}
    ]
    if not valid_indices or dim == 0:
        return _untrained_state(dim, 0, 0)

    rows = [examples[i] for i in valid_indices]
    x = x_all[valid_indices]
    y = np.asarray([int(r["label"]) for r in rows], dtype=int)
    weights = np.asarray([max(0.05, float(r.get("sample_weight", 1.0))) for r in rows], dtype=np.float64)
    row_source_ids = [
        r.get("source_id") if r.get("source_id") is not None else (r.get("meta") or {}).get("source_id")
        for r in rows
    ]
    has_source_ids = any(sid is not None for sid in row_source_ids)

    n_pos = int((y == 1).sum())
    n_neg = int((y == 0).sum())
    if n_pos < MIN_CLASS_EXAMPLES or n_neg < MIN_CLASS_EXAMPLES:
        return _untrained_state(dim, n_pos, n_neg)

    # Импорт scikit-learn строго внутри функции обучения (вне горячего пути рантайма)
    from sklearn.linear_model import LogisticRegression, LogisticRegressionCV

    cv_splits, split_label = build_grouped_cv_splits_with_kind(rows, y, n_splits=5)
    cs_grid = np.logspace(-2, 0.5, 8)

    # Подбор оптимального C на всей выборке dev по групповой кросс-валидации
    if len(cv_splits) >= 2:
        clf = LogisticRegressionCV(
            Cs=cs_grid,
            cv=cv_splits,
            class_weight="balanced",
            scoring="average_precision",
            penalty="l2",
            solver="lbfgs",
            max_iter=1000,
            random_state=seed,
        )
        clf.fit(x, y, sample_weight=weights)
        chosen_c = float(np.atleast_1d(clf.C_)[0])
    else:
        clf = LogisticRegression(
            C=0.1,
            class_weight="balanced",
            penalty="l2",
            solver="lbfgs",
            max_iter=1000,
            random_state=seed,
        )
        clf.fit(x, y, sample_weight=weights)
        chosen_c = 0.1

    # Оценка обобщающей способности по расширяющемуся окну (OOF) при едином масштабе chosen_c
    oof_indices: list[int] = []
    oof_z: list[float] = []
    oof_meta_rows: list[np.ndarray] = []
    blend_oof_indices: list[int] = []
    oof_pct: list[float] = []
    oof_llm_rank: list[float] = []
    fold_rocs: list[float] = []
    fold_prs: list[float] = []

    row_topic_fits = [
        r.get("topic_fit") if r.get("topic_fit") is not None else (r.get("meta") or {}).get("topic_fit")
        for r in rows
    ]
    row_source_counts = [_extract_source_count(r) for r in rows]
    row_titles = [str(r.get("title") or r.get("hook_text") or "") for r in rows]

    for tr_idx, va_idx in cv_splits:
        fold_clf = LogisticRegression(
            C=chosen_c,
            class_weight="balanced",
            penalty="l2",
            solver="lbfgs",
            max_iter=1000,
            random_state=seed,
        )
        fold_clf.fit(x[tr_idx], y[tr_idx], sample_weight=weights[tr_idx])

        pos_mask = y[tr_idx] == 1
        neg_mask = y[tr_idx] == 0
        pos_tr = x[tr_idx][pos_mask]
        neg_tr = x[tr_idx][neg_mask]
        tr_top_p, tr_top_n = _knn_pair(
            x[tr_idx], pos_tr, neg_tr,
            query_ids=tr_idx, pos_ids=tr_idx[pos_mask], neg_ids=tr_idx[neg_mask],
        )
        va_top_p, va_top_n = _knn_pair(x[va_idx], pos_tr, neg_tr)

        tr_lin = x[tr_idx] @ fold_clf.coef_[0] + float(fold_clf.intercept_[0])
        va_lin = x[va_idx] @ fold_clf.coef_[0] + float(fold_clf.intercept_[0])

        if has_source_ids:
            prior_tr = float(np.average(y[tr_idx], weights=weights[tr_idx]))
            fold_sb = _compute_source_bonuses(row_source_ids, y, tr_idx, prior_tr)
            sb_va = np.asarray(
                [fold_sb.get(str(row_source_ids[i]), 0.0) if row_source_ids[i] is not None else 0.0 for i in va_idx],
                dtype=np.float64,
            )
        else:
            sb_va = np.zeros(len(va_idx), dtype=np.float64)

        va_meta = build_meta_features(
            va_lin,
            va_top_p,
            va_top_n,
            sb_va,
            [row_topic_fits[i] for i in va_idx],
            [row_source_counts[i] for i in va_idx],
            [row_titles[i] for i in va_idx],
        )
        oof_meta_rows.append(va_meta)

        tr_scores_arr = tr_lin + 0.25 * (tr_top_p - tr_top_n)
        va_scores_arr = va_lin + 0.25 * (va_top_p - va_top_n)
        tr_scores = tr_scores_arr.tolist()
        # Выравниваем масштаб и сдвиг логитов по train-части фолда, чтобы при смене доли позитивов
        # между временными фолдами склейка OOF-оценок не искажала общий ROC-AUC.
        tr_std = float(np.std(tr_scores_arr))
        tr_mean = float(np.mean(tr_scores_arr))
        va_scores_norm = ((va_scores_arr - tr_mean) / tr_std) if tr_std > 1e-6 else (va_scores_arr - tr_mean)
        va_scores = va_scores_norm.tolist()

        if len(np.unique(y[va_idx])) == 2:
            fold_rocs.append(roc_auc(y[va_idx], np.asarray(va_scores)))
            fold_prs.append(average_precision(y[va_idx], np.asarray(va_scores)))

        fold_trained = (
            int((y[tr_idx] == 1).sum()) >= MIN_CLASS_EXAMPLES
            and int((y[tr_idx] == 0).sum()) >= MIN_CLASS_EXAMPLES
        )
        tr_llm = [
            float(llm_scores[valid_indices[i]])
            for i in tr_idx
            if llm_scores and valid_indices[i] in llm_scores and llm_scores[valid_indices[i]] is not None
        ]
        for local_pos, row_idx in enumerate(va_idx):
            z_val = float(va_scores[local_pos])
            oof_indices.append(int(row_idx))
            oof_z.append(z_val)
            orig_idx = valid_indices[int(row_idx)]
            if fold_trained and llm_scores and orig_idx in llm_scores and llm_scores[orig_idx] is not None:
                pct = taste_percentile(z_val, tr_scores[-WINDOW_LIMIT:])
                raw_llm = float(llm_scores[orig_idx])
                blend_oof_indices.append(int(row_idx))
                oof_pct.append(pct if pct is not None else 5.0)
                oof_llm_rank.append(compute_rank_score(raw_llm, tr_llm[-WINDOW_LIMIT:] if len(tr_llm) >= WINDOW_MIN else [raw_llm]))

    # Уровень 2: калиброванный мета-классификатор включается только при >= 3 OOF-фолдах и >= 40 OOF-примерах
    # (на 2 маленьких фолдах leave-one-fold-out учится на одном фолде и нестабилен).
    meta_model: dict | None = None
    l1_oof_scores = np.asarray(oof_z, dtype=float)
    l1_fold_rocs = list(fold_rocs)
    l1_fold_prs = list(fold_prs)
    oof_eval_scores = l1_oof_scores
    if oof_meta_rows and len(oof_meta_rows) >= 3 and len(oof_indices) >= 40:
        meta_x_oof = np.vstack(oof_meta_rows)
        y_oof_all = y[np.asarray(oof_indices, dtype=int)]
        if len(np.unique(y_oof_all)) == 2 and int((y_oof_all == 1).sum()) >= 10 and int((y_oof_all == 0).sum()) >= 10:
            active_cols = (
                [i for i, name in enumerate(META_FEATURE_NAMES) if name in set(meta_feature_subset)]
                if meta_feature_subset is not None
                else list(range(len(META_FEATURE_NAMES)))
            )
            if not active_cols:
                active_cols = [0]
            meta_mean = meta_x_oof.mean(axis=0)
            meta_std = meta_x_oof.std(axis=0)
            meta_std = np.where(meta_std > 1e-6, meta_std, 1.0)
            meta_x_std = (meta_x_oof - meta_mean) / meta_std
            meta_clf = LogisticRegression(
                C=0.25,
                penalty="l2",
                solver="lbfgs",
                max_iter=1000,
                random_state=seed,
            )
            meta_clf.fit(meta_x_std[:, active_cols], y_oof_all)
            full_w = np.zeros(len(META_FEATURE_NAMES), dtype=np.float64)
            for pos_i, col_i in enumerate(active_cols):
                full_w[col_i] = float(meta_clf.coef_[0][pos_i])
            meta_model = {
                "features": list(META_FEATURE_NAMES),
                "active_features": [META_FEATURE_NAMES[i] for i in active_cols],
                "w": [round(float(v), 6) for v in full_w],
                "b": round(float(meta_clf.intercept_[0]), 6),
                "mean": [round(float(v), 6) for v in meta_mean],
                "std": [round(float(v), 6) for v in meta_std],
            }
            # Честная OOF-оценка мета-слоя через сбалансированный leave-one-fold-out с нормализацией
            # decision_function по train-части каждого фолда, чтобы сдвиг доли позитивов не искажал ROC-AUC.
            if len(oof_meta_rows) >= 2:
                nested_eval_scores = np.zeros(len(y_oof_all), dtype=np.float64)
                l2_fold_rocs: list[float] = []
                l2_fold_prs: list[float] = []
                offset = 0
                spans = []
                for block in oof_meta_rows:
                    spans.append((offset, offset + len(block)))
                    offset += len(block)
                for s_start, s_end in spans:
                    tr_mask = np.ones(len(y_oof_all), dtype=bool)
                    tr_mask[s_start:s_end] = False
                    if len(np.unique(y_oof_all[tr_mask])) == 2:
                        m_mean = meta_x_oof[tr_mask].mean(axis=0)
                        m_std = meta_x_oof[tr_mask].std(axis=0)
                        m_std = np.where(m_std > 1e-6, m_std, 1.0)
                        sub_clf = LogisticRegression(
                            C=0.25,
                            class_weight="balanced",
                            penalty="l2",
                            solver="lbfgs",
                            max_iter=1000,
                            random_state=seed,
                        )
                        sub_x_tr = ((meta_x_oof[tr_mask] - m_mean) / m_std)[:, active_cols]
                        sub_x_va = ((meta_x_oof[s_start:s_end] - m_mean) / m_std)[:, active_cols]
                        sub_clf.fit(sub_x_tr, y_oof_all[tr_mask])
                        tr_df = sub_clf.decision_function(sub_x_tr)
                        va_df = sub_clf.decision_function(sub_x_va)
                        tr_df_std = float(np.std(tr_df))
                        tr_df_mean = float(np.mean(tr_df))
                        va_df_norm = ((va_df - tr_df_mean) / tr_df_std) if tr_df_std > 1e-6 else (va_df - tr_df_mean)
                        nested_eval_scores[s_start:s_end] = va_df_norm
                        if len(np.unique(y_oof_all[s_start:s_end])) == 2:
                            l2_fold_rocs.append(roc_auc(y_oof_all[s_start:s_end], va_df))
                            l2_fold_prs.append(average_precision(y_oof_all[s_start:s_end], va_df))
                    else:
                        nested_eval_scores[s_start:s_end] = meta_clf.decision_function(meta_x_std[s_start:s_end, active_cols])

                l1_pooled_roc = roc_auc(y_oof_all, l1_oof_scores)
                l2_pooled_roc = roc_auc(y_oof_all, nested_eval_scores)
                l1_mean_roc = float(np.mean(l1_fold_rocs)) if l1_fold_rocs else 0.0
                l2_mean_roc = float(np.mean(l2_fold_rocs)) if l2_fold_rocs else 0.0
                z_lin_ok = (0 not in active_cols) or (full_w[0] > 0.0)
                if meta_feature_subset is not None or (
                    z_lin_ok
                    and l2_pooled_roc >= l1_pooled_roc - 0.02
                    and l2_mean_roc >= l1_mean_roc - 0.03
                ):
                    oof_eval_scores = nested_eval_scores
                    if l2_fold_rocs:
                        fold_rocs = l2_fold_rocs
                        fold_prs = l2_fold_prs
                else:
                    meta_model = None
                    oof_eval_scores = l1_oof_scores
                    fold_rocs = l1_fold_rocs
                    fold_prs = l1_fold_prs

    raw_w = clf.coef_[0].astype(np.float64)
    raw_norm = float(np.linalg.norm(raw_w))
    pos_w = weights * (y == 1)
    neg_w = weights * (y == 0)
    mu_p = l2_normalize((x.T @ pos_w) / max(float(pos_w.sum()), 1e-12))
    mu_n = l2_normalize((x.T @ neg_w) / max(float(neg_w.sum()), 1e-12))
    proto_dir = l2_normalize(mu_p - mu_n + 0.3 * mu_p)
    w_dir = l2_normalize(0.75 * l2_normalize(raw_w) + 0.25 * proto_dir)
    w_vec = raw_norm * w_dir if raw_norm > 1e-12 else raw_w
    b_val = float(clf.intercept_[0])
    source_bonuses = _compute_source_bonuses(row_source_ids, y, range(len(rows)), float(y.mean())) if has_source_ids else {}

    # Подбор веса смешения w по сетке 0.3..0.9 строго на OOF-фолдах dev, достигших порога trained (иначе w = 0.7)
    best_blend = DEFAULT_BLEND_WEIGHT
    if len(oof_llm_rank) == len(blend_oof_indices) and len(blend_oof_indices) >= 2 * MIN_CLASS_EXAMPLES:
        y_oof_arr = y[np.asarray(blend_oof_indices, dtype=int)]
        if int((y_oof_arr == 1).sum()) >= 10 and int((y_oof_arr == 0).sum()) >= 10:
            best_ap = -1.0
            llm_arr = np.asarray(oof_llm_rank, dtype=float)
            taste_arr = np.asarray(oof_pct, dtype=float)
            for candidate_w in BLEND_GRID:
                blended = candidate_w * llm_arr + (1.0 - candidate_w) * taste_arr
                ap = average_precision(y_oof_arr, blended)
                if ap > best_ap + 1e-6:
                    best_ap = ap
                    best_blend = float(candidate_w)

    if len(oof_indices) >= WINDOW_MIN and len(np.unique(y[np.asarray(oof_indices, dtype=int)])) == 2:
        cv_metrics = bootstrap_metrics(
            y[np.asarray(oof_indices, dtype=int)],
            oof_eval_scores,
            rounds=1000,
            seed=seed,
        )
    else:
        cv_metrics = {
            "pr_auc": None, "pr_auc_ci": None, "roc_auc": None, "roc_auc_ci": None,
            "positive_rate": float(y.mean()), "positive_rate_ci": None,
            "precision_at_5": None, "precision_at_5_ci": None,
            "precision_at_10": None, "precision_at_10_ci": None,
            "metrics_status": "н/д, недостаточно данных",
        }
    cv_metrics.update({
        "n_folds": len(cv_splits),
        "n_test": len(oof_indices),
        "fold_mean_roc_auc": round(float(np.mean(fold_rocs)), 4) if fold_rocs else None,
        "fold_mean_pr_auc": round(float(np.mean(fold_prs)), 4) if fold_prs else None,
        "split": split_label,
    })

    all_z = (x @ w_vec + b_val).tolist()
    z_floor_7: float | None = None
    z_floor_8: float | None = None
    if has_source_ids and len(oof_indices) >= WINDOW_MIN:
        y_oof_arr = y[np.asarray(oof_indices, dtype=int)]
        z_oof_arr = np.asarray(oof_z, dtype=float)
        z_oof_neg = z_oof_arr[y_oof_arr == 0]
        z_oof_pos = z_oof_arr[y_oof_arr == 1]
        if len(z_oof_neg) >= 5 and len(z_oof_pos) >= 5:
            z_floor_7 = round(float(np.percentile(z_oof_neg, 75)), 4)
            z_floor_8 = round(max(float(np.percentile(z_oof_neg, 90)), float(np.median(z_oof_pos))), 4)

    metrics = {
        "n_pos": n_pos,
        "n_neg": n_neg,
        "n_gold": n_pos + n_neg,
        "n_gold_human": n_pos + n_neg,
        "n_vector_title": len(rows),
        "n_test": cv_metrics["n_test"],
        "pr_auc": cv_metrics["pr_auc"],
        "roc_auc": cv_metrics["roc_auc"],
        "roc_auc_ci": cv_metrics["roc_auc_ci"],
        "positive_rate": cv_metrics["positive_rate"],
        "precision_at_5": cv_metrics.get("precision_at_5"),
        "precision_at_10": cv_metrics.get("precision_at_10"),
        "metrics_status": cv_metrics["metrics_status"],
        "cv": cv_metrics,
    }
    state = {
        "version": "",
        "trained_at": "",
        "stage": "trained",
        "model_type": "logreg_stack_v2" if meta_model is not None else "logreg_l2",
        "dim": dim,
        "C": round(chosen_c, 6),
        "w": w_vec.tolist(),
        "w_taste": [],
        "b": round(b_val, 6),
        "blend_weight": best_blend,
        "meta_model": meta_model,
        "source_bonuses": source_bonuses,
        "z_floor_7": z_floor_7,
        "z_floor_8": z_floor_8,
        "window_z": all_z[-WINDOW_LIMIT:],
        "metrics": metrics,
    }
    return _compact_state(state)


def _untrained_state(dim: int, n_pos: int, n_neg: int) -> dict:
    cv = {
        "pr_auc": None, "pr_auc_ci": None, "roc_auc": None, "roc_auc_ci": None,
        "positive_rate": None, "positive_rate_ci": None,
        "precision_at_5": None, "precision_at_5_ci": None,
        "precision_at_10": None, "precision_at_10_ci": None,
        "n_folds": 0, "n_test": 0,
        "metrics_status": "н/д, недостаточно данных",
    }
    return {
        "version": "",
        "trained_at": "",
        "stage": "untrained",
        "model_type": "logreg_l2",
        "dim": dim,
        "C": None,
        "w": [],
        "w_taste": [],
        "b": 0.0,
        "blend_weight": 1.0,
        "window_z": [],
        "metrics": {
            "n_pos": n_pos,
            "n_neg": n_neg,
            "n_gold": n_pos + n_neg,
            "n_gold_human": n_pos + n_neg,
            "n_vector_title": n_pos + n_neg,
            "n_test": 0,
            "pr_auc": None,
            "roc_auc": None,
            "roc_auc_ci": None,
            "positive_rate": None,
            "metrics_status": "н/д, недостаточно данных",
            "cv": cv,
        },
    }


def linear_score(state: dict | None, vector: np.ndarray | None) -> float | None:
    """Вычисляет линейный скор z = w @ v + b в numpy без импорта scikit-learn."""
    if not state or state.get("stage") != "trained" or vector is None:
        return None
    weights = state.get("w") or state.get("w_taste")
    if not weights:
        return None
    w = np.asarray(weights, dtype=np.float64)
    v = l2_normalize(np.asarray(vector, dtype=np.float64))
    if w.ndim != 1 or v.ndim != 1 or len(w) != len(v):
        return None
    val = float(w @ v + float(state.get("b", 0.0)))
    return val if math.isfinite(val) else None


def taste_percentile(z: float | None, window_z: Sequence[float]) -> float | None:
    """Переводит линейный скор z в перцентиль (0..10) по скользящему окну из 50–100 сюжетов.
    Если в окне < 20 сюжетов, возвращает None (модель вкуса не влияет на оценку)."""
    if z is None or not math.isfinite(float(z)):
        return None
    clean = [float(x) for x in window_z if x is not None and math.isfinite(float(x))]
    if len(clean) < WINDOW_MIN:
        return None
    arr = np.asarray(clean, dtype=np.float64)
    val = float(z)
    less = float(np.sum(arr < val - 1e-9))
    equal = float(np.sum(np.abs(arr - val) <= 1e-9))
    if equal >= 1.0 and len(arr) > 1:
        pct = (less + 0.5 * (equal - 1.0)) / float(len(arr) - 1)
    else:
        pct = (less + 0.5 * equal) / float(len(arr))
    return round(max(0.0, min(10.0, 10.0 * pct)), 4)


def blend_hybrid_score(rank_score: float, taste_pct: float | None, state: dict | None) -> float:
    """Смешивает ранговую оценку LLM и перцентиль модели вкуса: w * rank_score + (1 - w) * taste_percentile.
    При состоянии untrained, окне < 20 или неподтверждённой ROC-AUC (нижняя граница ДИ <= 0.5) возвращает rank_score (w = 1)."""
    if not state or state.get("stage") != "trained" or taste_pct is None:
        return round(float(rank_score), 4)
    ci = _cv_roc_ci(state)
    if ci is not None and ci[0] <= 0.5:
        return round(float(rank_score), 4)
    w = float(state.get("blend_weight", DEFAULT_BLEND_WEIGHT))
    w = max(0.3, min(1.0, w))
    return round(w * float(rank_score) + (1.0 - w) * float(taste_pct), 4)


def _select_knn_bank(examples: Sequence[dict], dim: int) -> tuple[np.ndarray, list, np.ndarray, list]:
    """Готовит банк векторов одобренных и отклонённых примеров для kNN-оценки (ограничен последними MAX_KNN_BANK)."""
    deduped = _deduplicate_examples(examples)
    manual = [e for e in deduped if str((e.get("meta") or {}).get("manual_label") or "").lower() == "true"]
    man_pos = sum(1 for e in manual if int(e.get("label", -1)) == 1)
    man_neg = sum(1 for e in manual if int(e.get("label", -1)) == 0)
    chosen = manual if man_pos >= MIN_CLASS_EXAMPLES and man_neg >= MIN_CLASS_EXAMPLES else deduped
    if len(chosen) > MAX_KNN_BANK:
        chosen = chosen[-MAX_KNN_BANK:]

    pos_vecs, pos_cids, neg_vecs, neg_cids = [], [], [], []
    for e in chosen:
        emb = e.get("hook_embedding")
        if emb is None or len(emb) != dim:
            continue
        vec = l2_normalize(np.asarray(emb, dtype=np.float64))
        cid = int(e["cluster_id"]) if e.get("cluster_id") is not None else None
        if int(e.get("label", -1)) == 1:
            pos_vecs.append(vec)
            pos_cids.append(cid)
        elif int(e.get("label", -1)) == 0:
            neg_vecs.append(vec)
            neg_cids.append(cid)
    empty = np.empty((0, dim), dtype=np.float64)
    return (
        np.asarray(pos_vecs, dtype=np.float64) if pos_vecs else empty,
        pos_cids,
        np.asarray(neg_vecs, dtype=np.float64) if neg_vecs else empty,
        neg_cids,
    )


async def score_candidates_taste(
    project: dict,
    cluster_ids: Sequence[int],
) -> dict[int, float]:
    """Считает перцентиль модели вкуса (0..10) для кандидатов по окну последних 50–100 сюжетов проекта за 48–72 ч."""
    state = (project or {}).get("editorial_model_state") or {}
    weights = state.get("w") or state.get("w_taste")
    if state.get("stage") != "trained" or not weights or not cluster_ids:
        return {}
    pid = int(project["id"])
    recent_rows = await db.fetchall(
        "SELECT c.id, c.title, c.score_breakdown, "
        "(SELECT i.title_embedding FROM items i WHERE i.cluster_id = c.id AND i.title_embedding IS NOT NULL "
        " ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1) AS vec, "
        "(SELECT i.source_id FROM items i WHERE i.cluster_id = c.id "
        " ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1) AS source_id "
        "FROM clusters c "
        "WHERE c.project_id = %s AND COALESCE(c.last_seen, c.first_seen) >= now() - make_interval(hours => %s) "
        "ORDER BY COALESCE(c.last_seen, c.first_seen) DESC, c.id DESC LIMIT %s",
        (pid, WINDOW_HOURS, WINDOW_LIMIT),
    )
    cand_rows = await db.fetchall(
        "SELECT c.id, c.title, c.score_breakdown, c.item_count, "
        "(SELECT i.title_embedding FROM items i WHERE i.cluster_id = c.id AND i.title_embedding IS NOT NULL "
        " ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1) AS vec, "
        "(SELECT i.source_id FROM items i WHERE i.cluster_id = c.id "
        " ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1) AS source_id "
        "FROM clusters c WHERE c.id = ANY(%s)",
        (list(cluster_ids),),
    )
    meta_by_cid: dict[int, dict] = {}
    vec_by_cid: dict[int, np.ndarray] = {}
    missing_cands: list[dict] = []
    for r in recent_rows:
        cid = int(r["id"])
        meta_by_cid[cid] = {
            "title": str(r.get("title") or ""),
            "source_id": r.get("source_id"),
            "topic_fit": _extract_topic_fit(r.get("score_breakdown")),
        }
        if r["vec"] is not None:
            vec_by_cid[cid] = np.asarray(r["vec"], dtype=np.float32)
    for r in cand_rows:
        cid = int(r["id"])
        meta_by_cid[cid] = {
            "title": str(r.get("title") or ""),
            "source_id": r.get("source_id"),
            "topic_fit": _extract_topic_fit(r.get("score_breakdown")),
            "source_count": max(1.0, float(r.get("item_count") or 1)),
        }
        if r["vec"] is not None:
            vec_by_cid[cid] = np.asarray(r["vec"], dtype=np.float32)
        elif str(r.get("title") or "").strip():
            missing_cands.append(r)

    if missing_cands:
        provider = get_provider()
        if provider.name != "stub" and hasattr(provider, "embed"):
            try:
                embedded = await provider.embed([r["title"] for r in missing_cands], project_id=pid)
                for r, emb in zip(missing_cands, embedded):
                    vec_by_cid[int(r["id"])] = np.asarray(emb, dtype=np.float32)
            except Exception:
                pass

    w_unit = l2_normalize(np.asarray(weights, dtype=np.float64))
    dim = len(w_unit)
    recent_valid_cids = [
        int(r["id"]) for r in recent_rows
        if int(r["id"]) in vec_by_cid and len(vec_by_cid[int(r["id"])]) == dim
    ]
    cand_valid_cids = [
        int(cid) for cid in cluster_ids
        if int(cid) in vec_by_cid and len(vec_by_cid[int(cid)]) == dim
    ]
    if not cand_valid_cids:
        return {}

    # Единый 2-уровневый калиброванный скоринг (logreg_stack_v2): работает без окна >= 20 и без ручных констант
    if isinstance(state.get("meta_model"), dict) and state["meta_model"].get("w"):
        bank_rows = await db.fetchall(
            "SELECT id, cluster_id, label, hook_embedding, meta FROM editorial_examples "
            "WHERE project_id = %s AND source_kind IN ('editor_approved', 'editor_rejected') "
            "AND COALESCE(meta->>'split', '') NOT IN ('test', 'excluded') "
            "AND COALESCE(meta->>'excluded', '') <> 'true' "
            "AND COALESCE(meta->>'vector_source', 'title') = 'title' "
            "AND hook_embedding IS NOT NULL ORDER BY id",
            (pid,),
        )
        pos_vecs, pos_cids, neg_vecs, neg_cids = _select_knn_bank(bank_rows, dim)
        cand_vecs = np.asarray([vec_by_cid[cid] for cid in cand_valid_cids], dtype=np.float64)
        preds = predict_taste_scores(
            state,
            cand_vecs,
            pos_vecs=pos_vecs,
            neg_vecs=neg_vecs,
            query_ids=cand_valid_cids,
            pos_ids=pos_cids,
            neg_ids=neg_cids,
            source_ids=[meta_by_cid[cid]["source_id"] for cid in cand_valid_cids],
            topic_fits=[meta_by_cid[cid]["topic_fit"] for cid in cand_valid_cids],
            source_counts=[meta_by_cid[cid].get("source_count", 1.0) for cid in cand_valid_cids],
            titles=[meta_by_cid[cid]["title"] for cid in cand_valid_cids],
        )
        if preds is not None:
            return {cid: float(preds[i]) for i, cid in enumerate(cand_valid_cids)}

    out: dict[int, float] = {}
    if len(recent_valid_cids) >= WINDOW_MIN:
        from .editorial_model import anchor_features, is_ad

        bank_rows = await db.fetchall(
            "SELECT id, cluster_id, label, hook_embedding, meta FROM editorial_examples "
            "WHERE project_id = %s AND source_kind IN ('editor_approved', 'editor_rejected') "
            "AND COALESCE(meta->>'split', '') NOT IN ('test', 'excluded') "
            "AND COALESCE(meta->>'excluded', '') <> 'true' "
            "AND COALESCE(meta->>'vector_source', 'title') = 'title' "
            "AND hook_embedding IS NOT NULL ORDER BY id",
            (pid,),
        )
        pos_vecs, pos_cids, neg_vecs, neg_cids = _select_knn_bank(bank_rows, dim)
        has_knn = len(pos_vecs) > 0 and len(neg_vecs) > 0

        all_eval_cids = list(dict.fromkeys(recent_valid_cids + cand_valid_cids))
        eval_vecs = l2_normalize(np.asarray([vec_by_cid[cid] for cid in all_eval_cids], dtype=np.float64))
        cos_lin = eval_vecs @ w_unit
        top3_pos, top3_neg = (
            _knn_pair(eval_vecs, pos_vecs, neg_vecs, query_ids=all_eval_cids, pos_ids=pos_cids, neg_ids=neg_cids)
            if has_knn
            else (np.zeros(len(all_eval_cids)), np.zeros(len(all_eval_cids)))
        )

        source_bonuses = state.get("source_bonuses") or {}
        score_by_cid: dict[int, float] = {}
        for idx, cid in enumerate(all_eval_cids):
            info = meta_by_cid[cid]
            knn_score = float(top3_pos[idx] + 1.5 * (top3_pos[idx] - top3_neg[idx])) if has_knn else 0.0
            sb = float(source_bonuses.get(str(info["source_id"]), 0.0)) if info["source_id"] is not None else 0.0
            scale, promo = anchor_features(info["title"])
            ad_pen = -0.3 if is_ad(info["title"]) else 0.0
            ood_pen = 0.0
            tf = info["topic_fit"]
            if tf is not None and tf < 0.35:
                ood_pen += min(0.0, 2.0 * (tf - 0.35))
            if has_knn and top3_pos[idx] < 0.44:
                ood_pen += min(0.0, 2.5 * (float(top3_pos[idx]) - 0.44))
            score_by_cid[cid] = (
                0.35 * float(cos_lin[idx])
                + 1.5 * knn_score
                + 0.35 * sb
                + 0.05 * (scale - promo)
                + ad_pen
                + ood_pen
            )
        window_z = [score_by_cid[cid] for cid in recent_valid_cids]
        z_floor_7 = state.get("z_floor_7")
        z_floor_8 = state.get("z_floor_8")
        has_floors = (
            has_knn
            and z_floor_7 is not None
            and z_floor_8 is not None
            and float(z_floor_8) > float(z_floor_7)
        )
        for cid in cand_valid_cids:
            z_cand = score_by_cid[cid]
            pct = taste_percentile(z_cand, window_z)
            if pct is None:
                continue
            tf = meta_by_cid[cid]["topic_fit"]
            if tf is not None and tf < 0.35:
                pct = min(pct, 6.5)
            elif has_floors and z_cand < float(z_floor_8):
                span = max(float(z_floor_8) - float(z_floor_7), 1e-6)
                cap = 6.5 + 1.4 * max(0.0, min(1.0, (z_cand - float(z_floor_7)) / span))
                pct = min(pct, round(cap, 4))
            out[cid] = pct
    elif state.get("window_z"):
        window_z = [float(x) for x in state["window_z"][:WINDOW_LIMIT]]
        for cid in cand_valid_cids:
            z = linear_score(state, vec_by_cid[cid])
            pct = taste_percentile(z, window_z)
            if pct is not None:
                out[cid] = pct

    shrink = confidence_shrink_factor(state)
    if out and shrink < 1.0:
        out = {cid: round(5.0 + shrink * (pct - 5.0), 4) for cid, pct in out.items()}
    return out


async def train_taste_project(project_id: int, *, seed: int = 42, force: bool = False) -> dict:
    """Обучает модель вкуса проекта по решениям редактора (editor_approved / editor_rejected) и сохраняет состояние."""
    project = await db.fetchone("SELECT * FROM projects WHERE id = %s", (project_id,))
    if not project:
        raise ValueError("Проект не найден")
    test_groups_rows = await db.fetchall(
        "SELECT DISTINCT meta->>'event_group' AS eg FROM editorial_examples "
        "WHERE project_id = %s AND COALESCE(meta->>'split', '') = 'test' "
        "AND COALESCE(meta->>'event_group', '') <> ''",
        (project_id,),
    )
    test_groups = {r["eg"] for r in test_groups_rows if r.get("eg")}
    examples = await db.fetchall(
        "SELECT e.*, "
        "(SELECT i.source_id FROM items i WHERE i.cluster_id = e.cluster_id "
        " ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1) AS item_source_id, "
        "c.score_breakdown, c.item_count "
        "FROM editorial_examples e "
        "LEFT JOIN clusters c ON c.id = e.cluster_id "
        "WHERE e.project_id = %s "
        "AND e.source_kind IN ('editor_approved', 'editor_rejected') "
        "AND COALESCE(e.meta->>'split', '') NOT IN ('test', 'excluded') "
        "AND COALESCE(e.meta->>'excluded', '') <> 'true' "
        "AND COALESCE(e.meta->>'vector_source', 'title') = 'title' "
        "AND e.hook_embedding IS NOT NULL ORDER BY e.id",
        (project_id,),
    )
    if test_groups:
        examples = [
            e for e in examples
            if str((e.get("meta") or {}).get("event_group") or "") not in test_groups
        ]
    for e in examples:
        meta = dict(e.get("meta") or {})
        if meta.get("source_id") is None and e.get("item_source_id") is not None:
            meta["source_id"] = int(e["item_source_id"])
        if meta.get("topic_fit") is None:
            tf = _extract_topic_fit(e.get("score_breakdown"))
            if tf is not None:
                meta["topic_fit"] = tf
        e["meta"] = meta
    examples = _deduplicate_examples(examples)

    manual_examples = [
        e for e in examples
        if str((e.get("meta") or {}).get("manual_label") or "").lower() == "true"
    ]
    man_pos = sum(1 for e in manual_examples if int(e.get("label", -1)) == 1)
    man_neg = sum(1 for e in manual_examples if int(e.get("label", -1)) == 0)
    if man_pos >= MIN_CLASS_EXAMPLES and man_neg >= MIN_CLASS_EXAMPLES:
        examples = manual_examples
        for e in examples:
            e["sample_weight"] = 1.0
    else:
        auto_neg_ts = [
            _observed_ts(e, idx)
            for idx, e in enumerate(examples)
            if str((e.get("meta") or {}).get("manual_label") or "").lower() != "true"
            and int(e.get("label", -1)) == 0
        ]
        if auto_neg_ts:
            earliest_neg = min(auto_neg_ts)[:10]
            filtered = [
                e for idx, e in enumerate(examples)
                if str((e.get("meta") or {}).get("manual_label") or "").lower() == "true"
                or int(e.get("label", -1)) == 0
                or _observed_ts(e, idx)[:10] >= earliest_neg
            ]
            if sum(1 for e in filtered if int(e.get("label", -1)) == 1) >= MIN_CLASS_EXAMPLES:
                examples = filtered
        if manual_examples:
            for e in examples:
                is_manual = str((e.get("meta") or {}).get("manual_label") or "").lower() == "true"
                e["sample_weight"] = 1.0 if is_manual else 0.5

    if not examples:
        state = _untrained_state(0, 0, 0)
    else:
        dim = len(examples[0]["hook_embedding"])
        examples = [e for e in examples if len(e["hook_embedding"]) == dim]
        vectors = np.asarray([e["hook_embedding"] for e in examples], dtype=np.float32)
        cids = [int(e["cluster_id"]) for e in examples if e.get("cluster_id") is not None]
        llm_by_cid = {
            int(r["id"]): float(r["interest"])
            for r in (await db.fetchall("SELECT id, interest FROM clusters WHERE id = ANY(%s) AND interest IS NOT NULL", (cids,)) if cids else [])
        }
        llm_scores = {
            idx: llm_by_cid[int(e["cluster_id"])]
            for idx, e in enumerate(examples)
            if e.get("cluster_id") is not None and int(e["cluster_id"]) in llm_by_cid
        }
        state = fit_taste_model(examples, vectors, llm_scores=llm_scores, seed=seed)

    now = utcnow()
    prev_state = project.get("editorial_model_state") or {}
    new_cv = (state.get("metrics") or {}).get("cv") or {}
    new_roc_raw = new_cv.get("roc_auc")
    new_roc = float(new_roc_raw) if new_roc_raw is not None else None
    keep_champion, keep_reason = _should_keep_champion(prev_state, state)
    if keep_champion and (not force or (new_roc is not None and new_roc <= 0.50)):
        prev_roc = ((prev_state.get("metrics") or {}).get("cv") or {}).get("roc_auc")
        log.warning(
            "project %s retrain rejected (%s): keeping champion ROC-AUC=%s over challenger ROC-AUC=%s (%s)",
            project_id, keep_reason, prev_roc, new_roc, state.get("model_type"),
        )
        kept = dict(prev_state)
        kept["last_retrain_rejected"] = {
            "at": now.isoformat(),
            "reason": keep_reason,
            "challenger_roc_auc": round(new_roc, 4) if new_roc is not None else None,
            "challenger_model_type": state.get("model_type"),
        }
        kept = _compact_state(kept)
        await db.execute(
            "UPDATE projects SET editorial_model_state = %s, editorial_actions_since_train = 0 WHERE id = %s",
            (Jsonb(kept), project_id),
        )
        return kept

    state.pop("last_retrain_rejected", None)
    state["trained_at"] = now.isoformat()
    state["version"] = now.strftime("%Y%m%d%H%M%S")
    state = _compact_state(state)
    await db.execute(
        "UPDATE projects SET editorial_model_state = %s, editorial_actions_since_train = 0 WHERE id = %s",
        (Jsonb(state), project_id),
    )
    return state
