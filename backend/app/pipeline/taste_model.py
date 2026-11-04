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


def average_precision(y, scores) -> float:
    """Вычисляет Average Precision (PR-AUC) без scikit-learn."""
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
    """Вычисляет ROC-AUC без scikit-learn."""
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
    """Вычисляет Precision@k."""
    y = np.asarray(y, dtype=int)
    if not len(y) or k <= 0:
        return 0.0
    order = np.argsort(-np.asarray(scores, dtype=float), kind="stable")
    return float(y[order[:min(k, len(y))]].mean())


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
DEFAULT_BLEND_WEIGHT = 0.7
BLEND_GRID = (0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)
WINDOW_MIN = 20
WINDOW_LIMIT = 100
WINDOW_HOURS = 72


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


def build_grouped_cv_splits(
    rows: Sequence[dict],
    y: np.ndarray,
    n_splits: int = 5,
) -> list[tuple[np.ndarray, np.ndarray]]:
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

    if len(expanding) >= 2:
        return expanding

    # Если при монотонном разбиении один из классов оказался сгруппирован в конце, раскладываем группы по фолдам без разрыва event_group
    folds_lists: list[list[int]] = [[] for _ in range(actual_splits)]
    pos_groups = [item for item in ordered if any(y[i] == 1 for i in item[1])]
    neg_groups = [item for item in ordered if all(y[i] == 0 for i in item[1])]
    for pos_idx, (_, g_ids) in enumerate(pos_groups):
        folds_lists[pos_idx % actual_splits].extend(g_ids)
    for neg_idx, (_, g_ids) in enumerate(neg_groups):
        folds_lists[neg_idx % actual_splits].extend(g_ids)

    fallback_splits: list[tuple[np.ndarray, np.ndarray]] = []
    for k in range(actual_splits):
        va_set = set(folds_lists[k])
        tr_idx = np.asarray([i for i in range(len(rows)) if i not in va_set], dtype=int)
        va_idx = np.asarray(sorted(va_set), dtype=int)
        if len(tr_idx) and len(va_idx) and len(np.unique(y[tr_idx])) == 2 and len(np.unique(y[va_idx])) == 2:
            fallback_splits.append((tr_idx, va_idx))
    return fallback_splits


def _compact_state(state: dict) -> dict:
    out = dict(state)
    for decimals in (6, 5, 4, 3):
        if out.get("w"):
            out["w"] = [round(float(v), decimals) for v in state["w"]]
        if out.get("w_taste"):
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


def fit_taste_model(
    examples: Sequence[dict],
    vectors: np.ndarray,
    *,
    llm_scores: dict[int, float] | None = None,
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

    n_pos = int((y == 1).sum())
    n_neg = int((y == 0).sum())
    if n_pos < MIN_CLASS_EXAMPLES or n_neg < MIN_CLASS_EXAMPLES:
        return _untrained_state(dim, n_pos, n_neg)

    # Импорт scikit-learn строго внутри функции обучения (вне горячего пути рантайма)
    from sklearn.linear_model import LogisticRegression, LogisticRegressionCV

    cv_splits = build_grouped_cv_splits(rows, y, n_splits=5)
    cs_grid = np.logspace(-4, 1, 10)

    # Оценка обобщающей способности по расширяющемуся окну (OOF) и выбор C
    oof_indices: list[int] = []
    oof_z: list[float] = []
    blend_oof_indices: list[int] = []
    oof_pct: list[float] = []
    oof_llm_rank: list[float] = []
    fold_rocs: list[float] = []
    fold_prs: list[float] = []

    for tr_idx, va_idx in cv_splits:
        inner_splits = build_grouped_cv_splits([rows[i] for i in tr_idx], y[tr_idx], n_splits=3)
        if len(inner_splits) >= 2:
            fold_clf = LogisticRegressionCV(
                Cs=cs_grid,
                cv=inner_splits,
                class_weight="balanced",
                scoring="average_precision",
                penalty="l2",
                solver="lbfgs",
                max_iter=1000,
                random_state=seed,
            )
            fold_clf.fit(x[tr_idx], y[tr_idx], sample_weight=weights[tr_idx])
        else:
            fold_clf = LogisticRegression(
                C=1.0,
                class_weight="balanced",
                penalty="l2",
                solver="lbfgs",
                max_iter=1000,
                random_state=seed,
            )
            fold_clf.fit(x[tr_idx], y[tr_idx], sample_weight=weights[tr_idx])

        tr_scores = (x[tr_idx] @ fold_clf.coef_[0] + float(fold_clf.intercept_[0])).tolist()
        va_scores = (x[va_idx] @ fold_clf.coef_[0] + float(fold_clf.intercept_[0])).tolist()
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

    # Финальное обучение на всей выборке dev с групповой кросс-валидацией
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
    w_vec = clf.coef_[0].astype(np.float64)
    b_val = float(clf.intercept_[0])
    chosen_c = float(np.atleast_1d(clf.C_)[0])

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
            np.asarray(oof_z, dtype=float),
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
        "split": "expanding/grouped by event_group on dev",
    })

    all_z = (x @ w_vec + b_val).tolist()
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
        "model_type": "logreg_l2",
        "dim": dim,
        "C": round(chosen_c, 6),
        "w": w_vec.tolist(),
        "w_taste": w_vec.tolist(),
        "b": round(b_val, 6),
        "blend_weight": best_blend,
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
    При состоянии untrained или окне < 20 возвращает rank_score (w = 1)."""
    if not state or state.get("stage") != "trained" or taste_pct is None:
        return round(float(rank_score), 4)
    w = float(state.get("blend_weight", DEFAULT_BLEND_WEIGHT))
    w = max(0.3, min(1.0, w))
    return round(w * float(rank_score) + (1.0 - w) * float(taste_pct), 4)


async def score_candidates_taste(
    project: dict,
    cluster_ids: Sequence[int],
) -> dict[int, float]:
    """Считает перцентиль модели вкуса (0..10) для кандидатов по окну последних 50–100 сюжетов проекта за 48–72 ч."""
    state = (project or {}).get("editorial_model_state") or {}
    if state.get("stage") != "trained" or not (state.get("w") or state.get("w_taste")) or not cluster_ids:
        return {}
    pid = int(project["id"])
    recent_rows = await db.fetchall(
        "SELECT c.id, "
        "(SELECT i.title_embedding FROM items i WHERE i.cluster_id = c.id AND i.title_embedding IS NOT NULL "
        " ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1) AS vec "
        "FROM clusters c "
        "WHERE c.project_id = %s AND COALESCE(c.last_seen, c.first_seen) >= now() - make_interval(hours => %s) "
        "ORDER BY COALESCE(c.last_seen, c.first_seen) DESC, c.id DESC LIMIT %s",
        (pid, WINDOW_HOURS, WINDOW_LIMIT),
    )
    cand_rows = await db.fetchall(
        "SELECT c.id, c.title, "
        "(SELECT i.title_embedding FROM items i WHERE i.cluster_id = c.id AND i.title_embedding IS NOT NULL "
        " ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1) AS vec "
        "FROM clusters c WHERE c.id = ANY(%s)",
        (list(cluster_ids),),
    )
    vec_by_cid: dict[int, np.ndarray] = {}
    missing_cands: list[dict] = []
    for r in recent_rows:
        if r["vec"] is not None:
            vec_by_cid[int(r["id"])] = np.asarray(r["vec"], dtype=np.float32)
    for r in cand_rows:
        cid = int(r["id"])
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

    window_z: list[float] = []
    for r in recent_rows:
        v = vec_by_cid.get(int(r["id"]))
        z = linear_score(state, v)
        if z is not None:
            window_z.append(z)
    if len(window_z) < WINDOW_MIN and state.get("window_z"):
        window_z = [float(x) for x in state["window_z"][:WINDOW_LIMIT]]

    out: dict[int, float] = {}
    for cid in cluster_ids:
        v = vec_by_cid.get(int(cid))
        z = linear_score(state, v)
        pct = taste_percentile(z, window_z)
        if pct is not None:
            out[int(cid)] = pct
    return out


async def train_taste_project(project_id: int, *, seed: int = 42) -> dict:
    """Обучает модель вкуса проекта по решениям редактора (editor_approved / editor_rejected) и сохраняет состояние."""
    project = await db.fetchone("SELECT * FROM projects WHERE id = %s", (project_id,))
    if not project:
        raise ValueError("Проект не найден")
    examples = await db.fetchall(
        "SELECT * FROM editorial_examples WHERE project_id = %s "
        "AND source_kind IN ('editor_approved', 'editor_rejected') "
        "AND COALESCE(meta->>'manual_label', '') <> 'true' "
        "AND COALESCE(meta->>'excluded', '') <> 'true' "
        "AND COALESCE(meta->>'vector_source', 'title') = 'title' "
        "AND hook_embedding IS NOT NULL ORDER BY id",
        (project_id,),
    )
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
    state["trained_at"] = now.isoformat()
    state["version"] = now.strftime("%Y%m%d%H%M%S")
    state = _compact_state(state)
    await db.execute(
        "UPDATE projects SET editorial_model_state = %s, editorial_actions_since_train = 0 WHERE id = %s",
        (Jsonb(state), project_id),
    )
    return state
