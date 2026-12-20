"""Оценка качества потоковой кластеризации на размеченном наборе.

Соответствует производственной конфигурации (app.pipeline.process + clustering_core.OnlineClusterer):
  - разбиение dev/test выполняется строго по времени и событиям (0 общих событий между dev и test);
  - текст для эмбеддинга формируется функцией _compact_embed_text (заголовок + лид до 250 зн., как в prod),
    либо в режиме --embed-mode dual_1200 (1200 зн. + отдельный title_vec);
  - в OnlineClusterer.add передаются title_vec, source_key и strict_guards (True для нейросетевых моделей).

Примеры:
  python backend/scripts/eval_clustering.py --data sample_data/demo_news_hard.jsonl --provider stub
  python backend/scripts/eval_clustering.py --data sample_data/demo_news_hard.jsonl --provider openai
  python backend/scripts/eval_clustering.py --data sample_data/demo_news_hard.jsonl --provider hf --model sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
"""
import argparse
import asyncio
import csv
import io
import json
import math
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.pipeline.clustering_core import OnlineClusterer  # noqa: E402
from app.pipeline.process import EMBED_LEAD_CHARS, _compact_embed_text  # noqa: E402

MAX_BATCH = 1500  # пакетный baseline — O(n³), для больших наборов пропускается


# ---------- метрики (без sklearn) ----------
def bcubed(gold: list[str], pred: list[int]) -> tuple[float, float, float]:
    n = len(gold)
    pair = Counter(zip(pred, gold))
    pred_size, gold_size = Counter(pred), Counter(gold)
    p = sum(pair[(pr, g)] / pred_size[pr] for pr, g in zip(pred, gold)) / n
    r = sum(pair[(pr, g)] / gold_size[g] for pr, g in zip(pred, gold)) / n
    return p, r, (2 * p * r / (p + r) if p + r else 0.0)


def nmi(gold: list[str], pred: list[int]) -> float:
    n = len(gold)
    cg, cp, joint = Counter(gold), Counter(pred), Counter(zip(gold, pred))
    mi = sum(c / n * math.log(c * n / (cg[g] * cp[p])) for (g, p), c in joint.items())
    hg = -sum(c / n * math.log(c / n) for c in cg.values())
    hp = -sum(c / n * math.log(c / n) for c in cp.values())
    if hg == 0 and hp == 0:
        return 1.0
    denom = (hg + hp) / 2
    return mi / denom if denom > 0 else 0.0


def ari(gold: list[str], pred: list[int]) -> float:
    n = len(gold)
    c2 = lambda x: x * (x - 1) / 2  # noqa: E731
    cg, cp, joint = Counter(gold), Counter(pred), Counter(zip(gold, pred))
    sum_ij, sum_a, sum_b = (sum(c2(c) for c in x.values()) for x in (joint, cg, cp))
    total = c2(n)
    expected = sum_a * sum_b / total if total else 0.0
    denom = (sum_a + sum_b) / 2 - expected
    return (sum_ij - expected) / denom if denom != 0 else 1.0


def metrics(gold: list[str], pred: list[int]) -> dict:
    p, r, f = bcubed(gold, pred)
    return {
        "bcubed_p": round(p, 4),
        "bcubed_r": round(r, 4),
        "bcubed_f1": round(f, 4),
        "nmi": round(nmi(gold, pred), 4),
        "ari": round(ari(gold, pred), 4),
        "clusters": len(set(pred)),
    }


def split_dev_test_by_event_time(
    gold: list[str],
    times: list[datetime],
    dev_frac: float = 0.5,
) -> tuple[list[int], list[int], dict]:
    """Разбивает материалы по времени начала события без общих событий между dev и test."""
    groups: dict[str, list[int]] = defaultdict(list)
    for i, g in enumerate(gold):
        groups[g].append(i)
    ordered_events = sorted(
        groups.items(),
        key=lambda kv: (min(times[i] for i in kv[1]), min(kv[1])),
    )
    target = len(gold) * dev_frac
    best_cut = None
    best_score = (10**9, 0)
    for cut in range(1, len(ordered_events)):
        dev_ev = ordered_events[:cut]
        test_ev = ordered_events[cut:]
        dev_multi = sum(1 for _, ids in dev_ev if len(ids) > 1)
        test_multi = sum(1 for _, ids in test_ev if len(ids) > 1)
        if dev_multi < 1 or test_multi < 1:
            continue
        dev_n = sum(len(ids) for _, ids in dev_ev)
        cand = (abs(dev_n - target), abs(dev_multi - test_multi))
        if cand < best_score:
            best_score = cand
            best_cut = cut
    if best_cut is None:
        best_cut = max(1, len(ordered_events) // 2)
    dev_ids = sorted(i for _, ids in ordered_events[:best_cut] for i in ids)
    test_ids = sorted(i for _, ids in ordered_events[best_cut:] for i in ids)
    dev_ev_names = {gold[i] for i in dev_ids}
    test_ev_names = {gold[i] for i in test_ids}
    shared = dev_ev_names & test_ev_names
    assert not shared, f"Утечка событий между dev и test: {shared}"
    info = {
        "method": "chronological_event_grouped",
        "dev_n": len(dev_ids),
        "test_n": len(test_ids),
        "dev_events": len(dev_ev_names),
        "test_events": len(test_ev_names),
        "dev_multi_events": sum(1 for _, ids in ordered_events[:best_cut] if len(ids) > 1),
        "test_multi_events": sum(1 for _, ids in ordered_events[best_cut:] if len(ids) > 1),
        "shared_events": len(shared),
        "dev_event_names": sorted(dev_ev_names),
        "test_event_names": sorted(test_ev_names),
    }
    return dev_ids, test_ids, info


# ---------- алгоритмы ----------
def run_online(
    vectors: np.ndarray,
    times: list[datetime],
    threshold: float,
    window_hours: float,
    *,
    title_vectors: np.ndarray | None = None,
    source_keys: list[str | None] | None = None,
    strict_guards: bool = True,
) -> list[int]:
    order = sorted(range(len(times)), key=lambda i: (times[i], i))
    clusterer = OnlineClusterer(threshold, timedelta(hours=window_hours), strict_guards=strict_guards)
    ids: dict[int, int] = {}
    out = [0] * len(times)
    for i in order:
        tv = title_vectors[i] if title_vectors is not None else None
        sk = source_keys[i] if source_keys is not None else None
        c, _ = clusterer.add(vectors[i], times[i], title_vec=tv, source_key=sk)
        out[i] = ids.setdefault(id(c), len(ids))
    return out


def run_batch(vectors: np.ndarray, threshold: float) -> list[int]:
    """Агломеративная кластеризация, average linkage по косинусному сходству."""
    v = vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)
    n = len(v)
    S = v @ v.T
    np.fill_diagonal(S, -np.inf)
    size = np.ones(n)
    members = [[i] for i in range(n)]
    while n > 1:
        flat = int(np.argmax(S))
        i, j = divmod(flat, len(S))
        if S[i, j] < threshold:
            break
        new = (size[i] * S[i] + size[j] * S[j]) / (size[i] + size[j])
        S[i, :], S[:, i] = new, new
        S[i, i] = -np.inf
        S[j, :], S[:, j] = -np.inf, -np.inf
        size[i] += size[j]
        members[i] += members[j]
        members[j] = []
        n -= 1
    labels = [0] * len(v)
    for k, m in enumerate(x for x in members if x):
        for idx in m:
            labels[idx] = k
    return labels


# ---------- данные ----------
def read_rows(path: str, fmt: str | None) -> list[dict]:
    raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8-sig")
    raw = raw.lstrip("\ufeff")
    fmt = fmt or ("csv" if path.lower().endswith(".csv") else "jsonl")
    if fmt == "csv":
        sample = raw[:2048]
        dialect = csv.excel_tab if sample.count("\t") > sample.count(",") else csv.excel
        rows = list(csv.DictReader(io.StringIO(raw), dialect=dialect))
    else:
        rows = [json.loads(l) for l in raw.splitlines() if l.strip()]
    out = []
    for i, r in enumerate(rows, 1):
        gold = str(r.get("gold", "")).strip()
        if not gold:
            continue
        try:
            hours = float(str(r.get("hours_ago", 0)).replace(",", ".") or 0)
        except ValueError:
            raise SystemExit(f"Строка {i}: hours_ago должно быть числом, получено {r.get('hours_ago')!r}")
        src = str(r.get("source") or r.get("publisher_name") or r.get("source_name") or "").strip().lower() or None
        out.append({
            **r,
            "gold": gold,
            "hours_ago": hours,
            "title": r.get("title", ""),
            "text": r.get("text", "") or "",
            "source_key": src,
        })
    if len(out) < 10:
        raise SystemExit(f"Размечено слишком мало материалов ({len(out)}): заполните колонку gold.")
    return out


async def embed_texts(texts: list[str], provider_name: str, model_name: str | None = None) -> tuple[np.ndarray, float]:
    t0 = time.perf_counter()
    if provider_name in {"stub", "openai"}:
        import os

        os.environ["LLM_PROVIDER"] = provider_name
        from app.providers import get_provider

        vecs = np.asarray(await get_provider().embed(texts), dtype=np.float32)
    elif provider_name == "hf":
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer(model_name or "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
        # Прогрев
        _ = model.encode(["прогрев"], normalize_embeddings=True)
        t0 = time.perf_counter()
        vecs = np.asarray(model.encode(texts, normalize_embeddings=True, batch_size=32, show_progress_bar=False), dtype=np.float32)
    else:
        raise ValueError(f"Неизвестный провайдер: {provider_name}")
    elapsed = max(time.perf_counter() - t0, 1e-6)
    return vecs, len(texts) / elapsed


async def embed_rows(rows: list[dict], provider_name: str, embed_mode: str = "prod_250", model_name: str | None = None) -> tuple[np.ndarray, np.ndarray, dict]:
    if embed_mode == "prod_250":
        inputs = [_compact_embed_text(r["title"], r["text"]) for r in rows]
        vecs, ips = await embed_texts(inputs, provider_name, model_name=model_name)
        return vecs, vecs, {"embed_mode": "prod_250", "lead_chars": EMBED_LEAD_CHARS, "items_per_sec": round(ips, 2)}
    elif embed_mode == "dual_1200":
        body_inputs = [f"{r['title']}. {r['text'][:1200]}" for r in rows]
        title_inputs = [r["title"] for r in rows]
        vecs, ips_body = await embed_texts(body_inputs, provider_name, model_name=model_name)
        tvecs, ips_title = await embed_texts(title_inputs, provider_name, model_name=model_name)
        return vecs, tvecs, {
            "embed_mode": "dual_1200",
            "lead_chars": 1200,
            "items_per_sec_body": round(ips_body, 2),
            "items_per_sec_title": round(ips_title, 2),
        }
    raise ValueError(f"Неизвестный embed_mode: {embed_mode}")


def explain_errors(rows: list[dict], gold: list[str], pred: list[int], limit: int = 5) -> None:
    by_gold, by_pred = defaultdict(set), defaultdict(set)
    for g, p in zip(gold, pred):
        by_gold[g].add(p)
        by_pred[p].add(g)
    split = sorted(((g, ps) for g, ps in by_gold.items() if len(ps) > 1), key=lambda x: -len(x[1]))[:limit]
    merged = sorted(((p, gs) for p, gs in by_pred.items() if len(gs) > 1), key=lambda x: -len(x[1]))[:limit]
    print("  Ошибки на test:")
    if not split and not merged:
        print("    нет — все события собраны точно")
    for g, ps in split:
        print(f"    раскололось: событие «{g}» → {len(ps)} сюжетов")
    for p, gs in merged:
        titles = [rows[i]["title"][:50] for i, x in enumerate(pred) if x == p][:3]
        print(f"    склеилось: {len(gs)} разных событий ({', '.join(sorted(gs)[:4])}) в один сюжет: {' | '.join(titles)}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Оценка качества кластеризации", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--data", required=True, help="файл JSONL/CSV или «-» для stdin")
    ap.add_argument("--format", choices=["jsonl", "csv"], help="по умолчанию по расширению; для stdin — jsonl")
    ap.add_argument("--provider", default="stub", choices=["stub", "openai", "hf"], help="stub, openai (Ollama/API) или hf (SentenceTransformer)")
    ap.add_argument("--model", help="имя модели HuggingFace при --provider hf")
    ap.add_argument("--embed-mode", default="prod_250", choices=["prod_250", "dual_1200"], help="prod_250 (как в продакшене: 1 вектор title+lead[:250]) или dual_1200")
    ap.add_argument("--window-hours", type=float, default=48)
    ap.add_argument("--thresholds", default="0.30,0.40,0.45,0.50,0.52,0.55,0.60,0.65,0.70,0.72,0.74,0.76,0.78,0.80,0.85")
    ap.add_argument("--no-strict-guards", action="store_true", help="отключить strict_guards OnlineClusterer")
    ap.add_argument("--out", type=Path, help="сохранить отчёт в JSON")
    a = ap.parse_args()

    rows = read_rows(a.data, a.format)
    gold = [r["gold"] for r in rows]
    source_keys = [r["source_key"] for r in rows]
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    max_h = max(r["hours_ago"] for r in rows)
    times = [base + timedelta(hours=max_h - r["hours_ago"]) for r in rows]
    vectors, title_vectors, embed_info = asyncio.run(embed_rows(rows, a.provider, a.embed_mode, model_name=a.model))
    thresholds = [float(x) for x in a.thresholds.split(",")]
    strict_guards = (not a.no_strict_guards) and (a.provider != "stub")

    dev, test, split_info = split_dev_test_by_event_time(gold, times, dev_frac=0.5)
    sub = lambda ids, arr: [arr[i] for i in ids]  # noqa: E731
    evaluate = lambda ids, fn: metrics(sub(ids, gold), fn(ids))  # noqa: E731
    online = lambda t: (  # noqa: E731
        lambda ids: run_online(
            vectors[ids],
            sub(ids, times),
            t,
            a.window_hours,
            title_vectors=title_vectors[ids],
            source_keys=sub(ids, source_keys),
            strict_guards=strict_guards,
        )
    )
    batch = lambda t: (lambda ids: run_batch(vectors[ids], t))  # noqa: E731

    is_demo = "demo_news" in str(a.data)
    print(f"Материалов: {len(rows)}, событий: {len(set(gold))}, провайдер: {a.provider} ({a.model or embed_info['embed_mode']}), окно: {a.window_hours:g} ч, strict_guards={strict_guards}")
    print(f"Хронологическое разбиение по событиям (0 общих событий): dev={split_info['dev_n']} ({split_info['dev_events']} событий), test={split_info['test_n']} ({split_info['test_events']} событий).\n")
    report = {
        "data": str(a.data),
        "dataset_note": "Синтетический демонстрационный корпус (62 материала, 19 событий); не заменяет оценку на реальном размеченном потоке." if is_demo else "Пользовательский размеченный корпус",
        "n": len(rows),
        "true_events": len(set(gold)),
        "provider": a.provider,
        "model": a.model,
        "embed_info": embed_info,
        "strict_guards": strict_guards,
        "window_hours": a.window_hours,
        "split": split_info,
        "methods": {},
    }
    methods = [("online_prod", online)]
    if len(rows) <= MAX_BATCH:
        methods.append(("batch_average_linkage", batch))
    for name, factory in methods:
        dev_scores = {t: evaluate(dev, factory(t))["bcubed_f1"] for t in thresholds}
        best = max(dev_scores, key=lambda t: (dev_scores[t], -abs(t - 0.7)))
        full = list(range(len(rows)))
        res_dev = evaluate(dev, factory(best))
        res_test = evaluate(test, factory(best))
        res_all = evaluate(full, factory(best))
        report["methods"][name] = {
            "threshold_from_dev": best,
            "dev": res_dev,
            "test": res_test,
            "all": res_all,
            "dev_f1_by_threshold": {str(k): v for k, v in dev_scores.items()},
        }
        print(f"{name}\n  лучший порог на dev: {best} (F1 на dev = {dev_scores[best]:.4f})")
        print(f"  на test (независимые события): B-cubed P={res_test['bcubed_p']} R={res_test['bcubed_r']} F1={res_test['bcubed_f1']} | NMI={res_test['nmi']} | ARI={res_test['ari']} | сюжетов: {res_test['clusters']}")
        if name == "online_prod":
            test_rows_sub = [rows[i] for i in test]
            explain_errors(test_rows_sub, sub(test, gold), factory(best)(test), limit=4)
        print()
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Отчёт сохранён: {a.out}")


if __name__ == "__main__":
    main()
