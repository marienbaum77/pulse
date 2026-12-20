"""Сравнение моделей эмбеддингов по скорости, кластеризации (хронологический event-split) и tie-aware модели вкуса.

Оценивает:
  - sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2 (384d, локальный CPU)
  - minishlab/potion-multilingual-128M (256d, StaticEmbedding / CPU)
  - bge-m3 (1024d): для модели вкуса использует замороженные векторы из frozen_embeddings_179.npz;
    для кластеризации автоматически подключается к Ollama, если сервис доступен (--ollama-url),
    иначе явно фиксирует статус «требуется запущенный Ollama» без подстановки старых цифр со случайным сплитом.

Пример:
  python backend/scripts/eval_embeddings.py --out docs/thesis_figures/embeddings_eval.json
"""
import argparse
import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.pipeline import taste_model as tm  # noqa: E402
from app.pipeline.process import _compact_embed_text  # noqa: E402
from scripts import eval_clustering as ec  # noqa: E402
from scripts import eval_editorial_model as ee  # noqa: E402


def _eval_taste_with_vectors(rows: list[dict], vectors: np.ndarray, seed: int = 42) -> dict:
    dev_idx = [i for i, r in enumerate(rows) if r.get("split") == "dev"]
    test_idx = [i for i, r in enumerate(rows) if r.get("split") == "test"]
    dev_rows = [rows[i] for i in dev_idx]
    test_rows = [rows[i] for i in test_idx]
    dev_vecs = vectors[dev_idx]
    test_vecs = vectors[test_idx]
    tm.assert_no_leakage(dev_rows, test_rows)

    dev_llm = {i: float(r["llm_score"]) for i, r in enumerate(dev_rows) if r.get("llm_score") not in {None, ""}}
    state = tm.fit_taste_model(dev_rows, dev_vecs, llm_scores=dev_llm or None, seed=seed)
    combined_rows = dev_rows + test_rows
    combined_vecs = np.vstack([dev_vecs, test_vecs])
    taste_all, _ = ee.compute_hybrid_series(
        combined_rows, combined_vecs, state,
        bank_rows=dev_rows, bank_vectors=dev_vecs,
    )
    y_test = np.asarray([r["label"] for r in test_rows], dtype=int)
    scores_test = taste_all[len(dev_rows):]
    boot_idx = ee.make_paired_bootstrap_indices(y_test, rows=test_rows, rounds=1000, seed=seed)
    op_th = ee.coverage_threshold(taste_all[:len(dev_rows)], 0.15)
    res, _, _ = ee.evaluate_with_bootstrap(y_test, scores_test, op_th, seed, boot_indices=boot_idx, operating_threshold=op_th)
    cv = (state.get("metrics") or {}).get("cv") or {}
    ci_roc = cv.get("roc_auc_ci")
    return {
        "dim": int(vectors.shape[1]),
        "cv_roc_auc": round(float(cv["roc_auc"]), 6) if cv.get("roc_auc") is not None else None,
        "cv_roc_auc_ci95": [round(float(x), 6) for x in ci_roc] if ci_roc else None,
        "safety_fuse_triggered": bool(ci_roc and ci_roc[0] <= 0.5),
        "scores_constant": bool(np.allclose(scores_test, scores_test[0])),
        "ap": round(float(res["average_precision"]), 6),
        "ap_ci95": [round(float(x), 6) for x in res["ci95"]["average_precision"]],
        "roc_auc": round(float(res["roc_auc"]), 6),
        "roc_auc_ci95": [round(float(x), 6) for x in res["ci95"]["roc_auc"]],
        "p_at_5": round(float(res["precision_at_5"]), 6),
        "p_at_10": round(float(res["precision_at_10"]), 6),
        "fpr_at_8": round(float(res["fpr_at_8"]), 6),
        "brier_score": round(float(res["brier_score"]), 6),
    }


def _eval_clustering_with_vectors(
    c_rows: list[dict],
    vectors: np.ndarray,
    title_vectors: np.ndarray,
    *,
    strict_guards: bool = True,
    window_hours: float = 48.0,
) -> dict:
    gold = [r["gold"] for r in c_rows]
    source_keys = [r["source_key"] for r in c_rows]
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    max_h = max(r["hours_ago"] for r in c_rows)
    times = [base + timedelta(hours=max_h - r["hours_ago"]) for r in c_rows]
    dev, test, split_info = ec.split_dev_test_by_event_time(gold, times, dev_frac=0.5)
    thresholds = [0.30, 0.35, 0.40, 0.45, 0.50, 0.52, 0.55, 0.60, 0.65, 0.70, 0.72, 0.74, 0.76, 0.78, 0.80, 0.85]

    def _run_online(ids, th):
        return ec.run_online(
            vectors[ids],
            [times[i] for i in ids],
            th,
            window_hours,
            title_vectors=title_vectors[ids],
            source_keys=[source_keys[i] for i in ids],
            strict_guards=strict_guards,
        )

    dev_scores = {t: ec.metrics([gold[i] for i in dev], _run_online(dev, t))["bcubed_f1"] for t in thresholds}
    best_t = max(dev_scores, key=lambda t: (dev_scores[t], -abs(t - 0.7)))
    res_dev = ec.metrics([gold[i] for i in dev], _run_online(dev, best_t))
    res_test = ec.metrics([gold[i] for i in test], _run_online(test, best_t))
    full = list(range(len(c_rows)))
    res_all = ec.metrics(gold, _run_online(full, best_t))

    batch_dev = {t: ec.metrics([gold[i] for i in dev], ec.run_batch(vectors[dev], t))["bcubed_f1"] for t in thresholds}
    best_bt = max(batch_dev, key=lambda t: (batch_dev[t], -abs(t - 0.7)))
    batch_test = ec.metrics([gold[i] for i in test], ec.run_batch(vectors[test], best_bt))

    return {
        "split": split_info,
        "strict_guards": strict_guards,
        "threshold_from_dev": best_t,
        "dev": res_dev,
        "test": res_test,
        "all": res_all,
        "batch_baseline_test": {"threshold_from_dev": best_bt, **batch_test},
    }


def _encode_sentence_transformer(model_name: str, texts: list[str], batch_size: int = 32) -> tuple[np.ndarray, float]:
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_name)
    _ = model.encode(["прогрев модели"], normalize_embeddings=True, show_progress_bar=False)
    t0 = time.perf_counter()
    vecs = np.asarray(model.encode(texts, normalize_embeddings=True, batch_size=batch_size, show_progress_bar=False), dtype=np.float32)
    dt = max(time.perf_counter() - t0, 1e-6)
    return vecs, round(len(texts) / dt, 2)


def _encode_potion_static(model_name: str, texts: list[str]) -> tuple[np.ndarray, float]:
    """Загружает minishlab/potion-multilingual-128M (StaticEmbedding) через sentence-transformers или напрямую из HF."""
    try:
        from sentence_transformers import SentenceTransformer
        from sentence_transformers.models import StaticEmbedding

        se = StaticEmbedding.from_model2vec(model_name)
        model = SentenceTransformer(modules=[se])
        _ = model.encode(["прогрев модели"], normalize_embeddings=True, show_progress_bar=False)
        t0 = time.perf_counter()
        vecs = np.asarray(model.encode(texts, normalize_embeddings=True, batch_size=256, show_progress_bar=False), dtype=np.float32)
        dt = max(time.perf_counter() - t0, 1e-6)
        return vecs, round(len(texts) / dt, 2)
    except Exception:
        # Чистый fallback через huggingface_hub + tokenizers + safetensors/numpy (Model2Vec = среднее эмбеддингов токенов)
        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer
        from safetensors.numpy import load_file

        tok_path = hf_hub_download(model_name, "tokenizer.json")
        emb_path = hf_hub_download(model_name, "model.safetensors")
        tok = Tokenizer.from_file(tok_path)
        tensors = load_file(emb_path)
        weight = next(iter(tensors.values())).astype(np.float32)

        def _enc(batch: list[str]) -> np.ndarray:
            encs = tok.encode_batch(batch)
            out = np.zeros((len(batch), weight.shape[1]), dtype=np.float32)
            for i, e in enumerate(encs):
                ids = [tid for tid in e.ids if 0 <= tid < len(weight)]
                if ids:
                    v = weight[ids].mean(axis=0)
                    norm = float(np.linalg.norm(v))
                    out[i] = v / norm if norm > 1e-12 else v
            return out

        _ = _enc(["прогрев модели"])
        t0 = time.perf_counter()
        vecs = _enc(texts)
        dt = max(time.perf_counter() - t0, 1e-6)
        return vecs, round(len(texts) / dt, 2)


async def _try_ollama_embed(ollama_url: str, model: str, texts: list[str]) -> tuple[np.ndarray, float] | None:
    import httpx

    try:
        async with httpx.AsyncClient(base_url=ollama_url.rstrip("/"), timeout=httpx.Timeout(120.0, connect=2.5)) as client:
            r0 = await client.post("/embeddings", json={"model": model, "input": ["прогрев"]})
            r0.raise_for_status()
            t0 = time.perf_counter()
            r = await client.post("/embeddings", json={"model": model, "input": texts})
            r.raise_for_status()
            data = sorted(r.json()["data"], key=lambda d: d["index"])
            vecs = np.asarray([d["embedding"] for d in data], dtype=np.float32)
            dt = max(time.perf_counter() - t0, 1e-6)
            return vecs, round(len(texts) / dt, 2)
    except Exception:
        return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--clustering-data", type=Path, default=Path("sample_data/demo_news_hard.jsonl"))
    ap.add_argument("--frozen-bundle", type=Path, default=Path("docs/thesis_figures"))
    ap.add_argument("--ollama-url", default="http://127.0.0.1:11434/v1")
    ap.add_argument("--out", type=Path, default=Path("docs/thesis_figures/embeddings_eval.json"))
    args = ap.parse_args()

    c_rows = ec.read_rows(str(args.clustering_data), "jsonl")
    c_texts_250 = [_compact_embed_text(r["title"], r["text"]) for r in c_rows]
    c_texts_1200 = [f"{r['title']}. {r['text'][:1200]}" for r in c_rows]
    c_titles = [r["title"] for r in c_rows]

    t_rows, bge_taste_vecs, _, _ = ee.load_frozen_bundle(args.frozen_bundle)
    t_titles = [r["title"] for r in t_rows]

    results: dict = {
        "clustering_dataset": str(args.clustering_data),
        "clustering_dataset_note": "Синтетический демонстрационный корпус (62 материала, 19 событий); хронологическое разбиение по событиям (0 общих событий между dev и test), strict_guards=True, текст title+lead[:250].",
        "taste_dataset": "docs/thesis_figures/frozen_dataset_179.jsonl (dev=126, test=53, 10 позитивов, tie-aware AP/P@K)",
        "hardware_env": ee._hardware_env(),
        "models": {},
    }

    # 1. bge-m3 (1024d): вкус на замороженных векторах + проверка доступности Ollama для кластеризации
    bge_taste = _eval_taste_with_vectors(t_rows, bge_taste_vecs)
    ollama_250 = asyncio.run(_try_ollama_embed(args.ollama_url, "bge-m3", c_texts_250))
    if ollama_250 is not None:
        v250, ips_250 = ollama_250
        v1200, ips_1200 = asyncio.run(_try_ollama_embed(args.ollama_url, "bge-m3", c_texts_1200))
        vt, ips_t = asyncio.run(_try_ollama_embed(args.ollama_url, "bge-m3", c_titles))
        results["models"]["bge_m3_prod_250"] = {
            "label": "bge-m3 (Ollama, 1 вект. 250 зн.)",
            "dim": int(v250.shape[1]),
            "speed_250_ips": ips_250,
            "speed_title_ips": ips_t,
            "clustering": _eval_clustering_with_vectors(c_rows, v250, v250, strict_guards=True),
            "taste": bge_taste,
        }
        results["models"]["bge_m3_dual_1200"] = {
            "label": "bge-m3 (Ollama, 2 вект. 1200 зн.)",
            "dim": int(v1200.shape[1]),
            "speed_1200_ips": ips_1200,
            "speed_title_ips": ips_t,
            "clustering": _eval_clustering_with_vectors(c_rows, v1200, vt, strict_guards=True),
            "taste": bge_taste,
        }
    else:
        results["models"]["bge_m3_prod_250"] = {
            "label": "bge-m3 (Ollama, 1 вект. 250 зн.)",
            "dim": 1024,
            "speed_250_ips": None,
            "speed_title_ips": None,
            "clustering": {
                "status": "pending_ollama",
                "note": "Ollama не запущена в текущей среде; старые цифры со случайным сплитом намеренно не переносятся.",
            },
            "taste": bge_taste,
        }

    # 2. paraphrase-multilingual-MiniLM-L12-v2 (384d) — загружаем модель один раз
    minilm_name = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    print(f"Оценка {minilm_name}...")
    from sentence_transformers import SentenceTransformer

    ml_model = SentenceTransformer(minilm_name)
    _ = ml_model.encode(["прогрев модели"], normalize_embeddings=True, show_progress_bar=False)
    t0 = time.perf_counter()
    ml_c_vecs = np.asarray(ml_model.encode(c_texts_250, normalize_embeddings=True, batch_size=32, show_progress_bar=False), dtype=np.float32)
    ml_ips_250 = round(len(c_texts_250) / max(time.perf_counter() - t0, 1e-6), 2)
    t0 = time.perf_counter()
    _ = ml_model.encode(c_titles, normalize_embeddings=True, batch_size=32, show_progress_bar=False)
    ml_ips_title = round(len(c_titles) / max(time.perf_counter() - t0, 1e-6), 2)
    ml_t_vecs = np.asarray(ml_model.encode(t_titles, normalize_embeddings=True, batch_size=32, show_progress_bar=False), dtype=np.float32)
    results["models"]["minilm_l12_v2"] = {
        "label": "paraphrase-multilingual-MiniLM-L12-v2 (384d, CPU)",
        "model_id": minilm_name,
        "dim": int(ml_c_vecs.shape[1]),
        "speed_250_ips": ml_ips_250,
        "speed_title_ips": ml_ips_title,
        "clustering": _eval_clustering_with_vectors(c_rows, ml_c_vecs, ml_c_vecs, strict_guards=True),
        "taste": _eval_taste_with_vectors(t_rows, ml_t_vecs),
    }

    # 3. minishlab/potion-multilingual-128M (256d)
    potion_name = "minishlab/potion-multilingual-128M"
    print(f"Оценка {potion_name}...")
    po_c_vecs, po_ips_250 = _encode_potion_static(potion_name, c_texts_250)
    _, po_ips_title = _encode_potion_static(potion_name, c_titles)
    po_t_vecs, _ = _encode_potion_static(potion_name, t_titles)
    results["models"]["potion_128m"] = {
        "label": "minishlab/potion-multilingual-128M (256d, CPU)",
        "model_id": potion_name,
        "dim": int(po_c_vecs.shape[1]),
        "speed_250_ips": po_ips_250,
        "speed_title_ips": po_ips_title,
        "clustering": _eval_clustering_with_vectors(c_rows, po_c_vecs, po_c_vecs, strict_guards=True),
        "taste": _eval_taste_with_vectors(t_rows, po_t_vecs),
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\nСводка сравнения эмбеддингов:")
    for key, info in results["models"].items():
        cl = info["clustering"]
        ts = info["taste"]
        if "test" in cl:
            ct = cl["test"]
            cl_str = f"th={cl['threshold_from_dev']} F1={ct['bcubed_f1']:.3f} NMI={ct['nmi']:.3f} ARI={ct['ari']:.3f}"
        else:
            cl_str = cl.get("status", "n/a")
        print(
            f"  {key:18s} | speed={info.get('speed_250_ips')} it/s | clust(test): {cl_str} | "
            f"taste: AP={ts['ap']:.4f} ROC={ts['roc_auc']:.4f} P@10={ts['p_at_10']:.4f} fuse={ts['safety_fuse_triggered']} const={ts['scores_constant']}"
        )
    print(f"Сохранено: {args.out}")


if __name__ == "__main__":
    main()
