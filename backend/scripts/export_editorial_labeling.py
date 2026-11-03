"""Стратифицированная выгрузка сюжетов проекта для слепой ручной разметки (глава 4 диплома) и импорт меток.

Выгрузка (без оценок LLM и модели в файле разметчика):
  python backend/scripts/export_editorial_labeling.py --project 1 --out labeling_blind.csv --sidecar labeling_sidecar.jsonl

Импорт размеченного файла и подсчёт согласованности (Cohen's kappa при двух разметчиках):
  python backend/scripts/export_editorial_labeling.py --import-labels labeling_blind.csv --sidecar labeling_sidecar.jsonl --out labeled_test.jsonl
"""
import argparse
import asyncio
import csv
import io
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BLIND_COLUMNS = ("cluster_id", "published_at", "source_count", "title", "summary", "label", "label_2", "notes")
FORBIDDEN_BLIND_KEYS = {"interest", "llm_score", "model_score", "score", "nws", "topic_fit"}


def cohen_kappa(y1, y2) -> float:
    a = np.asarray(y1, dtype=int)
    b = np.asarray(y2, dtype=int)
    if len(a) != len(b) or not len(a):
        raise ValueError("Списки меток двух разметчиков должны быть одинаковой ненулевой длины")
    p_o = float(np.mean(a == b))
    p_yes = float(np.mean(a == 1) * np.mean(b == 1))
    p_no = float(np.mean(a == 0) * np.mean(b == 0))
    p_e = p_yes + p_no
    if abs(1.0 - p_e) < 1e-12:
        return 1.0
    return (p_o - p_e) / (1.0 - p_e)


def _score_bucket(score: float | None) -> str:
    if score is None:
        return "unrated"
    v = float(score)
    if v < 5.0:
        return "low"
    if v < 7.5:
        return "mid"
    return "high"


def stratified_sample(clusters: list[dict], count: int = 180, seed: int = 42) -> list[dict]:
    if not clusters or count <= 0:
        return []
    ordered = sorted(clusters, key=lambda r: (str(r.get("published_at") or r.get("created_at") or ""), int(r["cluster_id"])))
    if len(ordered) <= count:
        return ordered
    n = len(ordered)
    strata: dict[tuple[int, str], list[dict]] = {}
    for idx, row in enumerate(ordered):
        time_bin = min(3, (idx * 4) // n)
        bucket = _score_bucket(row.get("llm_score"))
        strata.setdefault((time_bin, bucket), []).append(row)
    rng = np.random.default_rng(seed)
    for group in strata.values():
        rng.shuffle(group)
    keys = sorted(strata)
    selected: list[dict] = []
    positions = {k: 0 for k in keys}
    while len(selected) < count:
        added = False
        for k in keys:
            pos = positions[k]
            if pos < len(strata[k]):
                selected.append(strata[k][pos])
                positions[k] = pos + 1
                added = True
                if len(selected) >= count:
                    break
        if not added:
            break
    return sorted(selected, key=lambda r: (str(r.get("published_at") or r.get("created_at") or ""), int(r["cluster_id"])))


def split_blind_and_sidecar(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    blind = []
    sidecar = []
    for row in rows:
        item = {
            "cluster_id": int(row["cluster_id"]),
            "published_at": str(row.get("published_at") or row.get("created_at") or ""),
            "source_count": int(row.get("source_count") or 1),
            "title": str(row["title"]).strip(),
            "summary": str(row.get("summary") or "").strip(),
            "label": "",
            "label_2": "",
            "notes": "",
        }
        assert not (set(item) & FORBIDDEN_BLIND_KEYS)
        blind.append(item)
        sidecar.append({
            "cluster_id": int(row["cluster_id"]),
            "title": str(row["title"]).strip(),
            "created_at": str(row.get("created_at") or row.get("published_at") or ""),
            "hours_ago": float(row.get("hours_ago") or 0.0),
            "source_count": int(row.get("source_count") or 1),
            "recent_items": int(row.get("recent_items") or 0),
            "topic_fit": float(row.get("topic_fit") if row.get("topic_fit") is not None else 0.5),
            "llm_score": float(row["llm_score"]) if row.get("llm_score") is not None else None,
            "topic": str(row.get("topic") or ""),
            "interest_criteria": str(row.get("interest_criteria") or ""),
        })
    return blind, sidecar


def write_blind(blind: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".csv":
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(BLIND_COLUMNS), lineterminator="\n")
        writer.writeheader()
        writer.writerows(blind)
        path.write_text(buf.getvalue(), encoding="utf-8-sig")
    else:
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in blind), encoding="utf-8")


def merge_labeled_with_sidecar(labeled_path: Path, sidecar_path: Path) -> tuple[list[dict], float | None]:
    raw = labeled_path.read_text(encoding="utf-8-sig")
    if labeled_path.suffix.lower() == ".csv":
        sample = raw[:2048]
        dialect = csv.excel_tab if sample.count("\t") > sample.count(",") else csv.excel
        labeled_rows = list(csv.DictReader(io.StringIO(raw), dialect=dialect))
    else:
        labeled_rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    sidecar_by_id = {
        int(row["cluster_id"]): row
        for row in (json.loads(line) for line in sidecar_path.read_text(encoding="utf-8-sig").splitlines() if line.strip())
    }
    merged = []
    y1, y2 = [], []
    for row in labeled_rows:
        label_str = str(row.get("label") if row.get("label") is not None else "").strip()
        if label_str not in {"0", "1"}:
            continue
        cid = int(row["cluster_id"])
        if cid not in sidecar_by_id:
            raise ValueError(f"Сюжет cluster_id={cid} отсутствует в sidecar-файле")
        meta = sidecar_by_id[cid]
        label = int(label_str)
        label2_str = str(row.get("label_2") if row.get("label_2") is not None else "").strip()
        if label2_str in {"0", "1"}:
            y1.append(label)
            y2.append(int(label2_str))
        merged.append({
            **meta,
            "label": label,
            "source_kind": "editor_approved" if label else "editor_rejected",
            "sample_weight": 1.0,
        })
    kappa = cohen_kappa(y1, y2) if len(y1) >= 2 else None
    return merged, kappa


async def fetch_project_clusters(project_id: int) -> list[dict]:
    from app import db
    from app.textutil import split_sentences, utcnow

    await db.open_pool()
    try:
        rows = await db.fetchall(
            "SELECT c.id AS cluster_id, c.title, c.first_seen, c.last_seen, c.source_count, "
            "CASE WHEN COALESCE(c.interest_model, 'llm') = 'llm' THEN c.interest ELSE NULL END AS llm_score, "
            "COALESCE((SELECT count(*) FROM items i WHERE i.cluster_id = c.id AND i.status = 'clustered' "
            "AND i.published_at >= c.last_seen - interval '6 hours'), 0) AS recent_items, "
            "COALESCE((SELECT avg(i.topic_score) FROM items i WHERE i.cluster_id = c.id "
            "AND i.status = 'clustered' AND i.topic_score IS NOT NULL), 0.5) AS topic_fit, "
            "COALESCE((SELECT i.text FROM items i WHERE i.cluster_id = c.id AND i.status = 'clustered' "
            "ORDER BY i.published_at DESC LIMIT 1), '') AS lead_text, "
            "p.topic, COALESCE(p.interest_criteria, '') AS interest_criteria "
            "FROM clusters c JOIN projects p ON p.id = c.project_id "
            "WHERE c.project_id = %s AND COALESCE(btrim(c.title), '') <> '' "
            "ORDER BY c.last_seen, c.id",
            (project_id,),
        )
    finally:
        await db.close_pool()
    now = utcnow()
    out = []
    for row in rows:
        lead = " ".join(split_sentences(row["lead_text"] or "")[:2])[:280]
        out.append({
            "cluster_id": int(row["cluster_id"]),
            "title": row["title"],
            "published_at": row["last_seen"].isoformat(),
            "created_at": row["last_seen"].isoformat(),
            "hours_ago": round(max(0.0, (now - row["last_seen"]).total_seconds() / 3600), 3),
            "source_count": int(row["source_count"] or 1),
            "recent_items": int(row["recent_items"] or 0),
            "topic_fit": float(row["topic_fit"] if row["topic_fit"] is not None else 0.5),
            "llm_score": float(row["llm_score"]) if row["llm_score"] is not None else None,
            "summary": lead,
            "topic": row["topic"],
            "interest_criteria": row["interest_criteria"],
        })
    return out


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", type=int, help="номер проекта для выгрузки")
    parser.add_argument("--count", type=int, default=180, help="число сюжетов для выгрузки (по умолчанию 180)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--import-labels", type=Path, help="размеченный CSV/JSONL для слияния с sidecar")
    parser.add_argument("--sidecar", type=Path, help="файл со скрытыми оценками LLM и признаками по cluster_id")
    parser.add_argument("--out", type=Path, required=True, help="выходной файл (слепой CSV/JSONL или тестовый JSONL)")
    args = parser.parse_args()
    sidecar_path = args.sidecar or args.out.with_suffix(".sidecar.jsonl")
    if args.import_labels:
        merged, kappa = merge_labeled_with_sidecar(args.import_labels, sidecar_path)
        args.out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in merged), encoding="utf-8")
        print(f"Импортировано {len(merged)} размеченных сюжетов -> {args.out}")
        if kappa is not None:
            print(f"Согласованность разметчиков (Cohen's kappa): {kappa:.3f}")
        return
    if not args.project:
        raise SystemExit("Укажите --project для выгрузки или --import-labels для импорта разметки")
    clusters = await fetch_project_clusters(args.project)
    rated = [c for c in clusters if c.get("llm_score") is not None]
    pool = rated if len(rated) >= args.count else clusters
    sampled = stratified_sample(pool, count=args.count, seed=args.seed)
    blind, sidecar = split_blind_and_sidecar(sampled)
    write_blind(blind, args.out)
    sidecar_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in sidecar), encoding="utf-8")
    print(f"Выгружено {len(blind)} сюжетов для слепой разметки -> {args.out} (sidecar: {sidecar_path})")


if __name__ == "__main__":
    asyncio.run(main())
