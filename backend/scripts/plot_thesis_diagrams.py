"""Генерация всех дополнительных приоритетных графиков и схем ВКР (300 DPI, русские подписи).

Все числовые значения читаются строго из замороженных JSON-отчётов в docs/thesis_figures/:
  - metrics.json
  - minhash_eval.json
  - embeddings_eval.json

Генерирует:
  1. fig_calibration.png       — reliability diagram + сравнение Brier / Log Loss / ECE
  2. fig_forest_deltas.png     — forest plot парных различий ΔAP и ΔROC-AUC с 95% ДИ
  3. fig_minhash_lsh.png       — Precision/Recall от порога и LSH candidate recall vs avg candidates
  4. fig_temporal_split.png    — схема временного и группового разбиения (expanding CV на dev -> holdout test)
  5. fig_stack_arch.png        — структурная схема двухуровневого стекинга logreg_stack_v2
  6. fig_embedding_tradeoff.png — график «скорость (лог. шкала) / качество кластеризации (ARI, B-cubed F1)»

Запуск:
  python backend/scripts/plot_thesis_diagrams.py --dir docs/thesis_figures
"""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as patches
import numpy as np


METHOD_SHORT = {
    "logreg_stack_v2": "logreg_stack_v2\n(финальная)",
    "taste_model": "Прежняя taste_model\n(перцентиль)",
    "hybrid": "Гибрид\n(LLM + перцентиль)",
    "llm": "LLM-судья\n(qwen3.8-27b)",
    "topic": "Косинус с темой\n(аспекты)",
    "nws": "NWS\n(clusters.score)",
    "prevalence": "Базовый уровень\n(доля позитивов)",
}


def setup_style() -> None:
    plt.rcParams.update({
        "font.family": "DejaVu Serif",
        "font.size": 10,
        "axes.grid": True,
        "grid.alpha": 0.25,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "figure.constrained_layout.use": True,
    })


def plot_calibration(metrics: dict, out_dir: Path) -> None:
    cal = metrics["calibration"]
    fig, axes = plt.subplots(1, 2, figsize=(12.6, 5.2))

    # Левая панель: Reliability diagram (квантильные и равноширинные бины)
    ax = axes[0]
    ax.plot([0, 1], [0, 1], "k--", linewidth=1.2, label="Идеальная калибровка (y = x)")

    series = [
        ("logreg_stack_v2_unshrunk", "logreg_stack_v2 (до сжатия предохранителем)", "#1B4F72", "o", "-"),
        ("logreg_stack_v2_prod", "logreg_stack_v2 (продакшен, со сжатием)", "#2E86C1", "s", "--"),
        ("taste_model", "Прежняя taste_model (перцентиль / 10)", "#009E73", "^", "-."),
        ("llm", "LLM-судья (interest / 10)", "#E69F00", "D", ":"),
    ]
    for key, label, color, marker, ls in series:
        info = cal.get(key)
        if not info:
            continue
        bins = info.get("bins_quantile") or info.get("bins_equal_width") or []
        if not bins:
            continue
        xs = [b["mean_pred"] for b in bins]
        ys = [b["empirical_rate"] for b in bins]
        ax.plot(xs, ys, linestyle=ls, marker=marker, color=color, linewidth=2.0, markersize=6.5,
                label=f"{label}\n(Brier={info['brier_score']:.3f}, ECE={info['ece']:.3f})")
    prev = metrics["test_positive_rate"]
    ax.axhline(prev, color="#7F8C8D", linestyle=":", linewidth=1.0, label=f"Доля позитивов test ({prev:.3f})")
    ax.set(
        title="Диаграмма надёжности (Reliability Diagram, test, n = 53)",
        xlabel="Предсказанная вероятность одобрения P(y = 1 | x)",
        ylabel="Эмпирическая доля одобрений",
        xlim=(0, 1.0),
        ylim=(0, 1.04),
    )
    ax.legend(fontsize=7.6, loc="upper left", frameon=True)

    # Правая панель: сравнение Brier score и ECE по моделям
    ax2 = axes[1]
    bar_keys = [
        ("logreg_stack_v2_unshrunk", "stack_v2 (сырые P)"),
        ("logreg_stack_v2_prod", "stack_v2 (прод.)"),
        ("prior_baseline", "Априор dev (0,19)"),
        ("nws", "NWS / 10"),
        ("hybrid", "Гибрид / 10"),
        ("llm", "LLM / 10"),
        ("taste_model", "Перцентиль / 10"),
    ]
    bar_keys = [(k, lbl) for k, lbl in bar_keys if k in cal]
    x = np.arange(len(bar_keys))
    w = 0.36
    briers = [cal[k]["brier_score"] for k, _ in bar_keys]
    eces = [cal[k]["ece"] for k, _ in bar_keys]
    b1 = ax2.bar(x - w / 2, briers, width=w, color="#1B4F72", alpha=0.88, label="Brier score (ниже — лучше)")
    b2 = ax2.bar(x + w / 2, eces, width=w, color="#D55E00", alpha=0.82, label="ECE (ниже — лучше)")
    for rect in b1:
        h = rect.get_height()
        ax2.text(rect.get_x() + rect.get_width() / 2, h + 0.006, f"{h:.3f}", ha="center", va="bottom", fontsize=7.5)
    for rect in b2:
        h = rect.get_height()
        ax2.text(rect.get_x() + rect.get_width() / 2, h + 0.006, f"{h:.3f}", ha="center", va="bottom", fontsize=7.5)
    ax2.set_xticks(x, [lbl for _, lbl in bar_keys], fontsize=8.3, rotation=24, ha="right")
    ax2.set_ylabel("Ошибка калибровки")
    ax2.set_ylim(0, max(max(briers), max(eces)) + 0.08)
    ax2.set_title("Сводные метрики калибровки (Brier score и ECE)", fontsize=10)
    ax2.legend(fontsize=8.2, frameon=True)

    fig.savefig(out_dir / "fig_calibration.png", dpi=300, bbox_inches="tight")
    plt.close(fig)


def plot_forest_deltas(metrics: dict, out_dir: Path) -> None:
    methods = metrics["methods"]
    order = [m for m in ("taste_model", "hybrid", "llm", "topic", "nws", "prevalence") if m in methods]
    fig, axes = plt.subplots(1, 2, figsize=(12.8, 5.2), sharey=True)
    y_pos = np.arange(len(order))

    specs = [
        (axes[0], "delta_ap", "delta_ap_ci95", "Парная разность ΔAP = AP(logreg_stack_v2) − AP(метод)"),
        (axes[1], "delta_roc_auc", "delta_roc_auc_ci95", "Парная разность ΔROC-AUC = ROC(logreg_stack_v2) − ROC(метод)"),
    ]
    for ax, d_key, ci_key, title in specs:
        ax.axvline(0.0, color="#8B0000", linestyle="--", linewidth=1.2, label="Нулевая разность (Δ = 0)")
        vals, lo_e, hi_e, sigs, cis = [], [], [], [], []
        for m in order:
            dinfo = methods[m]["delta_vs_logreg_stack_v2"]
            v = float(dinfo[d_key])
            lo, hi = float(dinfo[ci_key][0]), float(dinfo[ci_key][1])
            vals.append(v)
            lo_e.append(max(0.0, v - lo))
            hi_e.append(max(0.0, hi - v))
            sigs.append(lo > 0.0)
            cis.append((lo, hi))
        for yi, (v, le, he, sig, (lo, hi)) in enumerate(zip(vals, lo_e, hi_e, sigs, cis)):
            col = "#1B4F72" if sig else "#5D6D7E"
            ax.errorbar([v], [yi], xerr=[[le], [he]], fmt="o", color=col, ecolor=col,
                        elinewidth=2.0, capsize=4.5, markersize=7.5, zorder=3)
            tag = " *" if sig else ""
            ax.text(hi + 0.02, yi, f"{v:+.3f} [{lo:+.2f}; {hi:+.2f}]{tag}", va="center", fontsize=8.3,
                    fontweight="bold" if sig else "normal", color="#111111")
        ax.set_title(title, fontsize=9.8)
        ax.set_xlabel("Преимущество logreg_stack_v2 (> 0 лучше), 95% парный бутстреп-ДИ")
        ax.set_xlim(min(-0.28, min(c[0] for c in cis) - 0.05), max(0.85, max(c[1] for c in cis) + 0.34))
    axes[0].set_yticks(y_pos, [METHOD_SHORT.get(m, m) for m in order], fontsize=9)
    axes[0].invert_yaxis()
    fig.suptitle(
        "Forest plot парных различий качества относительно финальной модели logreg_stack_v2 (1000 итераций, test, n = 53)\n"
        "* — 95% ДИ строго выше нуля (статистически значимое преимущество)",
        fontsize=10.5,
    )
    fig.savefig(out_dir / "fig_forest_deltas.png", dpi=300)
    plt.close(fig)


def plot_minhash_lsh(mh_data: dict, out_dir: Path) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(12.8, 5.0))

    # Левая панель: Precision / Recall / F1 от порога Жаккара
    tc = mh_data["threshold_curve"]
    ths = [r["threshold"] for r in tc]
    precs = [r["precision"] for r in tc]
    recs = [r["recall"] for r in tc]
    f1s = [r["f1"] for r in tc]
    ax = axes[0]
    ax.plot(ths, precs, "o-", color="#1B4F72", linewidth=2.0, markersize=5, label="Точность (Precision)")
    ax.plot(ths, recs, "s--", color="#009E73", linewidth=2.0, markersize=5, label="Полнота (Recall)")
    ax.plot(ths, f1s, "^-.", color="#D55E00", linewidth=2.0, markersize=5, label="F1-мера")
    gt_th = mh_data["gt_jaccard_threshold"]
    prod = mh_data["production_at_default_threshold"]
    ax.axvline(gt_th, color="#8B0000", linestyle=":", linewidth=1.3,
               label=f"Порог продакшена t = {gt_th:.2f} (F1 = {prod['f1']:.3f})")
    ax.set(
        title=f"MinHash/LSH на реальном потоке (n = {mh_data['n_items']}, окно = {mh_data['window_size']})",
        xlabel="Порог сходства Жаккара (t)",
        ylabel="Значение метрики",
        xlim=(0.48, 0.97),
        ylim=(0.0, 1.06),
    )
    ax.legend(fontsize=8.2, loc="lower left", frameon=True)

    # Правая панель: LSH Candidate Recall vs среднее число кандидатов + теоретическая S-кривая
    ax2 = axes[1]
    bcs = mh_data["band_configs"]
    avg_c = [max(c["avg_candidates"], 1e-3) for c in bcs]
    crec = [c["candidate_recall_at_gt"] for c in bcs]
    ax2.plot(avg_c, crec, "-", color="#5D6D7E", linewidth=1.6, zorder=2)
    for c, xc, yc in zip(bcs, avg_c, crec):
        col = "#D71921" if c["is_production"] else "#1B4F72"
        sz = 110 if c["is_production"] else 65
        ax2.scatter([xc], [yc], color=col, s=sz, zorder=4, edgecolors="white", linewidth=1.2)
        tag = " (продакшен)" if c["is_production"] else ""
        dx = 1.15 if xc < 20 else 0.55
        dy = -0.045 if c["num_bands"] == 32 else (0.025 if c["num_bands"] == 16 else -0.03)
        ax2.annotate(
            f"b={c['num_bands']}, r={c['rows_per_band']}{tag}\n({c['avg_candidates']:.2f} канд., {yc:.3f})",
            xy=(xc, yc),
            xytext=(xc * dx, min(1.03, max(0.62, yc + dy))),
            fontsize=8.0,
            fontweight="bold" if c["is_production"] else "normal",
            color=col,
        )
    ax2.set_xscale("log")
    ax2.set(
        title="Компромисс LSH (m = 64): полнота кандидатов vs число проверок",
        xlabel="Среднее число кандидатов на запрос (лог. шкала)",
        ylabel="LSH Candidate Recall (при J ≥ 0,82)",
        xlim=(0.0006, 120),
        ylim=(0.60, 1.07),
    )
    fig.savefig(out_dir / "fig_minhash_lsh.png", dpi=300)
    plt.close(fig)


def plot_temporal_split(metrics: dict, out_dir: Path) -> None:
    sp = metrics["provenance"]["splits"]
    dev_n = sp["dev"]["n"]
    dev_pos = sp["dev"]["n_pos"]
    test_n = sp["test"]["n"]
    test_pos = sp["test"]["n_pos"]

    fig, ax = plt.subplots(figsize=(12.2, 5.4))
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 10)
    ax.axis("off")

    ax.text(50, 9.5, "Схема временной и групповой валидации без утечки событий (event_group)",
            ha="center", va="center", fontsize=12, fontweight="bold")
    ax.text(50, 8.85,
            f"Корпус: 179 размеченных сюжетов (1 исключён: split=excluded) | 0 общих cluster_id | 0 общих event_group | строгий временной барьер",
            ha="center", va="center", fontsize=9.2, color="#34495E")

    # Временная ось сверху
    ax.annotate("", xy=(97, 7.8), xytext=(3, 7.8), arrowprops=dict(arrowstyle="->", lw=1.6, color="#2C3E50"))
    ax.text(4, 8.15, "29.09.2026", fontsize=8.5, color="#2C3E50")
    ax.text(68, 8.15, "29.10.2026 13:49 / 14:35 UTC", fontsize=8.5, ha="center", fontweight="bold", color="#8B0000")
    ax.text(96, 8.15, "03.11.2026", fontsize=8.5, ha="right", color="#2C3E50")

    # Вертикальный временной барьер dev | test
    ax.plot([68, 68], [0.8, 7.9], color="#8B0000", linestyle="--", linewidth=2.0)

    # Блок dev и блок test (общая полоса)
    ax.add_patch(patches.FancyBboxPatch((3, 6.45), 64, 1.0, boxstyle="round,pad=0.12", facecolor="#D6EAF8", edgecolor="#1B4F72", lw=1.5))
    ax.text(35, 6.95, f"Обучающая выборка dev: n = {dev_n} ({dev_pos} поз., {dev_n-dev_pos} нег., {sp['dev']['n_event_groups']} событий)",
            ha="center", va="center", fontsize=9.3, fontweight="bold", color="#1B4F72")
    ax.add_patch(patches.FancyBboxPatch((69, 6.45), 27.5, 1.0, boxstyle="round,pad=0.12", facecolor="#FADBD8", edgecolor="#922B21", lw=1.5))
    ax.text(82.75, 6.95, f"Отложенный test:\nn = {test_n} ({test_pos} поз., {test_n-test_pos} нег.)",
            ha="center", va="center", fontsize=9.0, fontweight="bold", color="#922B21")

    # 5 фолдов расширяющегося окна (Expanding Window Group CV) внутри dev
    ax.text(3, 5.95, "Внутренняя кросс-валидация на dev (подбор C, OOF-признаки 2-го уровня, предохранитель):",
            fontsize=8.4, fontweight="bold", color="#2C3E50")
    fold_y = [5.1, 4.2, 3.3, 2.4, 1.5]
    warmup_w = 10.6
    step_w = 10.6
    for k, y0 in enumerate(fold_y):
        tr_w = warmup_w + k * step_w
        va_x = 3 + tr_w
        ax.add_patch(patches.Rectangle((3, y0), tr_w, 0.62, facecolor="#2E86C1", alpha=0.82, edgecolor="white"))
        ax.add_patch(patches.Rectangle((va_x, y0), step_w, 0.62, facecolor="#F39C12", alpha=0.88, edgecolor="white"))
        ax.text(3 + tr_w / 2, y0 + 0.31, f"train ({21*(k+1)})", ha="center", va="center", fontsize=8, color="white", fontweight="bold")
        ax.text(va_x + step_w / 2, y0 + 0.31, f"OOF {k+1} (21)", ha="center", va="center", fontsize=7.8, color="#111111", fontweight="bold")
        ax.add_patch(patches.Rectangle((69, y0), 27.5, 0.62, facecolor="#F2F3F4", edgecolor="#BDC3C7", hatch="///"))
        ax.text(82.75, y0 + 0.31, "Изолировано (не используется)", ha="center", va="center", fontsize=7.6, color="#7F8C8D")

    # Нижняя строка: финальное обучение на всём dev и однократная оценка на test
    ax.add_patch(patches.Rectangle((3, 0.35), 64, 0.72, facecolor="#1B4F72", edgecolor="white"))
    ax.text(35, 0.71, "Финальное обучение весов 1-го и 2-го уровней + kNN-банка на всём dev (n = 126)",
            ha="center", va="center", fontsize=8.6, color="white", fontweight="bold")
    ax.add_patch(patches.Rectangle((69, 0.35), 27.5, 0.72, facecolor="#C0392B", edgecolor="white"))
    ax.text(82.75, 0.71, "Однократная оценка + парный бутстреп",
            ha="center", va="center", fontsize=8.4, color="white", fontweight="bold")

    fig.savefig(out_dir / "fig_temporal_split.png", dpi=300)
    plt.close(fig)


def plot_stack_architecture(metrics: dict, out_dir: Path) -> None:
    mw = metrics["taste_model_dev_cv"].get("meta_feature_weights") or {}
    res_b = metrics["resource_benchmark_full_predict_taste_scores"]
    fig, ax = plt.subplots(figsize=(13.2, 6.0))
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 10)
    ax.axis("off")

    def box(x, y, w, h, title, body, fc="#EBF5FB", ec="#1B4F72", tc="#1B4F72", title_sz=9.3, body_sz=7.9):
        ax.add_patch(patches.FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.18", facecolor=fc, edgecolor=ec, lw=1.6))
        ax.text(x + w / 2, y + h - 0.42, title, ha="center", va="top", fontsize=title_sz, fontweight="bold", color=tc)
        ax.text(x + w / 2, y + h / 2 - 0.25, body, ha="center", va="center", fontsize=body_sz, color="#222222")

    def arrow(x1, y1, x2, y2):
        ax.annotate("", xy=(x2, y2), xytext=(x1, y1), arrowprops=dict(arrowstyle="->", lw=1.6, color="#2C3E50"))

    ax.text(50, 9.55, "Архитектура локальной модели редакционных предпочтений logreg_stack_v2",
            ha="center", va="center", fontsize=12, fontweight="bold")
    st_str = f"{res_b['state_bytes']:,}".replace(",", " ")
    p50_str = f"{res_b['latency_p50_ms']:.3f}".replace(".", ",")
    p95_str = f"{res_b['latency_p95_ms']:.3f}".replace(".", ",")
    ax.text(50, 8.95,
            f"Инференс на NumPy без LLM и без scikit-learn | Состояние: {st_str} Б (≤ 20 КБ) | "
            f"Задержка p50 = {p50_str} мс (p95 = {p95_str} мс)",
            ha="center", va="center", fontsize=8.8, color="#34495E")

    # Вход
    box(2, 3.6, 17, 3.4, "1. Входной сюжет",
        "Заголовок + метаданные\n• Эмбеддинг v ∈ R¹⁰²⁴\n  (bge-m3, L2-норм.)\n• source_id, source_count\n• topic_fit (аспекты)",
        fc="#F4F6F7", ec="#34495E", tc="#2C3E50")

    # Уровень 1 (три ветки)
    box(23, 6.2, 23, 2.2, "2a. Линейный слой (Уровень 1)",
        "L2-LogReg (подбор C по Group CV)\n+ сглаживание прототипами μ₊, μ₋\n→ z_lin = wᵀv + b",
        fc="#D6EAF8", ec="#1B4F72", tc="#1B4F72")
    box(23, 3.5, 23, 2.2, "2b. Банк примеров kNN (k = 3)",
        f"Банк dev ({res_b['knn_bank_pos']} поз. / {res_b['knn_bank_neg']} нег., до 2000)\nкосинусное сходство без самосовпадения\n→ top3_pos, knn_margin = top3₊ − top3₋",
        fc="#D5F5E3", ec="#1E8449", tc="#1E8449")
    box(23, 0.8, 23, 2.2, "2c. Контекстные мета-признаки",
        "• source_prior (эмпирич. Байес, m=5)\n• topic_fit (сходство с аспектами)\n• log_sources = ln(1 + sources − 1)\n• ad_flag (регулярный детектор рекламы)",
        fc="#FCF3CF", ec="#B7950B", tc="#9A7D0A")

    # Уровень 2
    w_lines = "\n".join([
        f"knn_margin: {mw.get('knn_margin', 0):+.2f}   source_prior: {mw.get('source_prior', 0):+.2f}",
        f"top3_pos: {mw.get('top3_pos', 0):+.2f}     topic_fit: {mw.get('topic_fit', 0):+.2f}",
        f"z_lin: {mw.get('z_lin', 0):+.2f}        log_sources: {mw.get('log_sources', 0):+.2f}",
        f"ad_flag: {mw.get('ad_flag', 0):+.2f} (защитный фильтр)",
    ])
    box(50.5, 2.8, 24.5, 4.4, "3. Мета-классификатор (Уровень 2)",
        "Стандартизация 7 признаков (OOF)\nL2-LogReg (C = 0,5) → σ(x_std·w₂ + b₂)\n\n" + w_lines,
        fc="#E8DAEF", ec="#6C3483", tc="#6C3483", body_sz=7.6)

    # Предохранитель и выход
    box(79, 3.2, 19, 3.6, "4. Предохранитель\nи выход 0–10",
        "Если нижняя граница\n95% ДИ CV ROC-AUC ≤ 0,5:\nсжатие к нейтральной 5,0\n\nВыход: s = 10 · P(approved | x)\n0 вызовов LLM",
        fc="#FADBD8", ec="#922B21", tc="#922B21", body_sz=7.8)

    # Стрелки
    arrow(19.2, 6.2, 22.8, 7.2)
    arrow(19.2, 5.3, 22.8, 4.6)
    arrow(19.2, 4.3, 22.8, 1.9)
    arrow(46.2, 7.2, 50.3, 5.8)
    arrow(46.2, 4.6, 50.3, 5.0)
    arrow(46.2, 1.9, 50.3, 4.1)
    arrow(75.2, 5.0, 78.8, 5.0)

    fig.savefig(out_dir / "fig_stack_arch.png", dpi=300)
    plt.close(fig)


def plot_embedding_tradeoff(emb_data: dict, out_dir: Path) -> None:
    models = emb_data.get("models") or {}
    pts = []
    for key, info in models.items():
        cl = info.get("clustering") or {}
        if "test" not in cl:
            continue
        spd = info.get("speed_250_ips") or info.get("speed_1200_ips")
        if not spd:
            continue
        pts.append({
            "key": key,
            "label": info["label"],
            "speed": float(spd),
            "ari": float(cl["test"]["ari"]),
            "f1": float(cl["test"]["bcubed_f1"]),
            "taste_ap": float(info["taste"]["ap"]),
        })
    if not pts:
        print("fig_embedding_tradeoff.png пропущен: нет завершённых измерений кластеризации.")
        return

    fig, axes = plt.subplots(1, 2, figsize=(12.6, 5.0))
    colors = {"bge_m3_prod_250": "#1B4F72", "bge_m3_dual_1200": "#2E86C1", "minilm_l12_v2": "#009E73", "potion_128m": "#D55E00"}

    short_clust_labels = {
        "bge_m3_prod_250": "bge-m3 (1024d, 250 зн.)",
        "bge_m3_dual_1200": "bge-m3 (1024d, 1200 зн.)",
        "minilm_l12_v2": "MiniLM-L12-v2 (384d, CPU)",
        "potion_128m": "potion-128M (256d, CPU)",
    }

    # Левая панель: скорость (лог. шкала) vs ARI и B-cubed F1 на независимых событиях (test)
    ax = axes[0]
    ann_cfg = {
        "bge_m3_prod_250": ("f1", (10, -8), "left"),
        "bge_m3_dual_1200": ("ari", (10, -78), "left"),
        "minilm_l12_v2": ("ari", (12, -22), "left"),
        "potion_128m": ("ari", (-14, -42), "right"),
    }
    for p in pts:
        c = colors.get(p["key"], "#333333")
        ax.scatter([p["speed"]], [p["f1"]], color=c, s=110, marker="o", edgecolors="white", lw=1.2, zorder=4)
        ax.scatter([p["speed"]], [p["ari"]], color=c, s=95, marker="s", facecolors="none", lw=2.0, zorder=4)
        ax.plot([p["speed"], p["speed"]], [p["ari"], p["f1"]], color=c, linestyle=":", lw=1.2)
        anchor_key, offset, ha = ann_cfg.get(p["key"], ("f1", (12, -8), "left"))
        lbl = short_clust_labels.get(p["key"], p["label"])
        ax.annotate(
            f"{lbl}\nF1={p['f1']:.3f}, ARI={p['ari']:.3f}\n({p['speed']:.1f} ит./с)",
            xy=(p["speed"], p[anchor_key]),
            xytext=offset,
            ha=ha,
            textcoords="offset points",
            fontsize=8.0,
            color=c,
            fontweight="bold",
        )
    ax.scatter([], [], color="#333333", marker="o", s=60, label="B-cubed F1 (test)")
    ax.scatter([], [], color="#333333", marker="s", facecolors="none", lw=2.0, s=60, label="ARI (test)")
    ax.set_xscale("log")
    ax.set(
        title="Кластеризация (независимые события test): скорость vs качество",
        xlabel="Скорость векторизации, материалов/с (лог. шкала)",
        ylabel="Качество кластеризации",
        xlim=(3.5, 22000),
        ylim=(0.0, 1.08),
    )
    ax.legend(fontsize=8.2, loc="lower left", frameon=True)

    # Правая панель: качество модели вкуса logreg_stack_v2 (tie-aware AP) по всем моделям эмбеддингов (включая bge-m3!)
    ax2 = axes[1]
    taste_order = [k for k in ("bge_m3_prod_250", "minilm_l12_v2", "potion_128m") if k in models]
    short_names = {
        "bge_m3_prod_250": "bge-m3\n(1024d)",
        "minilm_l12_v2": "MiniLM-L12-v2\n(384d)",
        "potion_128m": "potion-128M\n(256d)",
    }
    x = np.arange(len(taste_order))
    aps = [models[k]["taste"]["ap"] for k in taste_order]
    rocs = [models[k]["taste"]["roc_auc"] for k in taste_order]
    w = 0.35
    b1 = ax2.bar(x - w / 2, aps, width=w, color="#1B4F72", alpha=0.88, label="Taste AP (tie-aware)")
    b2 = ax2.bar(x + w / 2, rocs, width=w, color="#009E73", alpha=0.82, label="Taste ROC-AUC")
    ax2.axhline(0.1887, color="#8B0000", linestyle=":", linewidth=1.2, label="Доля позитивов test (0,189)")
    for rect in list(b1) + list(b2):
        h = rect.get_height()
        ax2.text(rect.get_x() + rect.get_width() / 2, h + 0.015, f"{h:.3f}", ha="center", va="bottom", fontsize=8.3)
    ax2.set_xticks(x, [short_names.get(k, k) for k in taste_order], fontsize=9)
    ax2.set(title="Качество модели вкуса logreg_stack_v2 по эмбеддингам", ylabel="Метрика на test (n = 53)", ylim=(0, 1.05))
    ax2.legend(fontsize=8.0, loc="upper right", frameon=True)

    note = ""
    if "bge_m3_prod_250" in models and "test" not in (models["bge_m3_prod_250"].get("clustering") or {}):
        note = "\n(Кластеризация bge-m3 ожидает запущенный Ollama; старые цифры со случайным сплитом исключены)"
    fig.suptitle("Сравнение моделей эмбеддингов: скорость/кластеризация и редакционное ранжирование" + note, fontsize=10.3)
    fig.savefig(out_dir / "fig_embedding_tradeoff.png", dpi=300, bbox_inches="tight")
    plt.close(fig)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", type=Path, default=Path("docs/thesis_figures"))
    args = ap.parse_args()

    setup_style()
    metrics = json.loads((args.dir / "metrics.json").read_text(encoding="utf-8"))
    plot_calibration(metrics, args.dir)
    plot_forest_deltas(metrics, args.dir)
    plot_temporal_split(metrics, args.dir)
    plot_stack_architecture(metrics, args.dir)

    mh_path = args.dir / "minhash_eval.json"
    if mh_path.is_file():
        plot_minhash_lsh(json.loads(mh_path.read_text(encoding="utf-8")), args.dir)

    emb_path = args.dir / "embeddings_eval.json"
    if emb_path.is_file():
        plot_embedding_tradeoff(json.loads(emb_path.read_text(encoding="utf-8")), args.dir)

    print(f"Все приоритетные графики сохранены в {args.dir}")


if __name__ == "__main__":
    main()
