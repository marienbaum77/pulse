import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "backend" / "scripts" / "eval_editorial_model.py"


def run_script(arguments, timeout=120):
    env = {**os.environ, "PYTHONUTF8": "1"}
    return subprocess.run([sys.executable, *arguments], cwd=ROOT, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, check=False)


def test_synthetic_eval_writes_metrics_without_figures(tmp_path):
    result = run_script([str(SCRIPT), "--synthetic", "--out", str(tmp_path), "--no-figures"])
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((tmp_path / "metrics.json").read_text(encoding="utf-8"))
    assert report["warning"] == "СИНТЕТИЧЕСКИЙ демо-прогон — не реальная оценка качества"
    assert report["parameters"]["bootstrap_rounds"] == 1000
    assert report["n_train"] > 0 and report["n_test"] > 0
    for method in ("proposed", "nws", "topic"):
        assert report["methods"][method]["pr_auc"] >= 0
        assert len(report["methods"][method]["ci95"]["pr_auc"]) == 2
    assert report["methods"]["llm"]["status"] == "н/д"
    assert report["methods"]["proposed"]["latency_median_ms"] >= 0
    assert report["methods"]["proposed"]["state_bytes"] <= 20_000


def test_eval_without_matplotlib_still_prints_table_and_metrics(tmp_path):
    program = """
import builtins
import runpy
import sys
real_import = builtins.__import__
def without_matplotlib(name, *args, **kwargs):
    if name == "matplotlib" or name.startswith("matplotlib."):
        raise ImportError("matplotlib disabled for test")
    return real_import(name, *args, **kwargs)
builtins.__import__ = without_matplotlib
script = sys.argv[1]
sys.argv = [script, *sys.argv[2:]]
runpy.run_path(script, run_name="__main__")
"""
    result = run_script(["-c", program, str(SCRIPT), "--synthetic", "--out", str(tmp_path)])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Графики пропущены" in result.stdout
    assert "pip install -r backend/requirements-dev.txt" in result.stdout
    assert "PR-AUC" in result.stdout
    assert (tmp_path / "metrics.json").is_file()


def test_blind_labeling_export_hides_scores_and_labeled_test_has_no_leakage(tmp_path):
    from scripts import export_editorial_labeling as labeling

    label_script = ROOT / "backend" / "scripts" / "export_editorial_labeling.py"
    clusters = [
        {
            "cluster_id": 100 + i,
            "title": f"Сюжет для разметки {i}",
            "published_at": f"2026-10-{(i % 28) + 1:02d}T12:00:00+00:00",
            "created_at": f"2026-10-{(i % 28) + 1:02d}T12:00:00+00:00",
            "hours_ago": float(100 - i),
            "source_count": 1 + (i % 4),
            "recent_items": i % 3,
            "topic_fit": 0.4 + 0.5 * (i % 2),
            "llm_score": 2.0 + 7.0 * (i % 2),
            "summary": f"Краткое описание {i}",
            "topic": "ИИ и разработка",
            "interest_criteria": "Инструменты и релизы",
        }
        for i in range(60)
    ]
    sampled = labeling.stratified_sample(clusters, count=30, seed=7)
    assert len(sampled) == 30
    blind, sidecar = labeling.split_blind_and_sidecar(sampled)
    blind_csv = tmp_path / "blind.csv"
    sidecar_jsonl = tmp_path / "sidecar.jsonl"
    labeling.write_blind(blind, blind_csv)
    sidecar_jsonl.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in sidecar), encoding="utf-8")
    csv_text = blind_csv.read_text(encoding="utf-8-sig")
    for forbidden in ("llm_score", "interest", "topic_fit", "nws"):
        assert forbidden not in csv_text

    for idx, row in enumerate(blind):
        row["label"] = str(idx % 2)
        row["label_2"] = str(idx % 2 if idx < 25 else 1 - (idx % 2))
    labeling.write_blind(blind, blind_csv)
    merged_out = tmp_path / "labeled_test.jsonl"
    res = run_script([
        str(label_script), "--import-labels", str(blind_csv),
        "--sidecar", str(sidecar_jsonl), "--out", str(merged_out),
    ])
    assert res.returncode == 0, res.stdout + res.stderr
    assert "Cohen's kappa" in res.stdout
    assert 0.5 < labeling.cohen_kappa([int(r["label"]) for r in blind], [int(r["label_2"]) for r in blind]) < 1.0

    train_jsonl = tmp_path / "train.jsonl"
    train_rows = [
        {
            "title": f"Ранний обучающий сюжет {i}",
            "label": i % 2,
            "source_kind": "editor_approved" if i % 2 else "editor_rejected",
            "hours_ago": float(300 - i),
            "source_count": 2,
            "recent_items": 1,
            "topic_fit": 0.6,
            "cluster_id": 1000 + i,
            "created_at": "2026-09-01T00:00:00+00:00",
            "topic": "ИИ и разработка",
            "interest_criteria": "Инструменты и релизы",
        }
        for i in range(40)
    ] + [
        {
            "title": sampled[0]["title"],
            "label": 1,
            "source_kind": "editor_approved",
            "hours_ago": 10.0,
            "source_count": 2,
            "recent_items": 1,
            "topic_fit": 0.6,
            "cluster_id": sampled[0]["cluster_id"],
            "created_at": "2026-10-30T00:00:00+00:00",
            "topic": "ИИ и разработка",
            "interest_criteria": "Инструменты и релизы",
        }
    ]
    train_jsonl.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in train_rows), encoding="utf-8")
    eval_out = tmp_path / "eval_labeled"
    eval_res = run_script([
        str(SCRIPT), "--data", str(train_jsonl), "--labeled-test", str(merged_out),
        "--provider", "stub", "--out", str(eval_out), "--no-figures",
    ])
    assert eval_res.returncode == 0, eval_res.stdout + eval_res.stderr
    report = json.loads((eval_out / "metrics.json").read_text(encoding="utf-8"))
    assert report["n_test"] == 30
    assert report["n_train"] == 40
    assert report["methods"]["llm"]["roc_auc"] >= 0.0


def test_baselines_mode_evaluates_only_dev_and_respects_event_groups(tmp_path):
    from scripts import eval_editorial_model as ev_mod

    dataset_csv = tmp_path / "labeled_splits.csv"
    rows = []
    # 36 строк в dev (с парными event_group) и 14 строк в test
    for i in range(50):
        split = "dev" if i < 36 else "test"
        label = 1 if (i % 3 == 0) else 0
        evt = f"evt_{i // 2}" if i < 36 else f"evt_test_{i}"
        rows.append({
            "cluster_id": str(500 + i),
            "published_at": f"2026-10-{(i // 2) + 1:02d}T{(i % 2) * 6:02d}:00:00+00:00",
            "source_count": str(1 + (3 if label else 0)),
            "title": f"Тестовый сюжет {i}",
            "summary": f"Описание {i}",
            "label": str(label),
            "label_2": "",
            "notes": "",
            "split": split,
            "event_group": evt,
            "nws_score": f"{0.75 if label else 0.35:.2f}",
            "llm_score": f"{8.5 if label else 2.0:.1f}",
            "topic": "ИИ и разработка",
        })
    folds = ev_mod.expanding_group_splits([r for r in rows if r["split"] == "dev"], n_splits=4)
    assert len(folds) == 4
    for fold in folds:
        assert not (fold["train_groups"] & fold["val_groups"])

    fieldnames = list(rows[0].keys())
    with dataset_csv.open("w", encoding="utf-8", newline="") as fh:
        import csv
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    out_dir = tmp_path / "baselines_out"
    res = run_script([
        str(SCRIPT), "--baselines", "--data", str(dataset_csv),
        "--provider", "stub", "--out", str(out_dir), "--no-figures",
    ])
    assert res.returncode == 0, res.stdout + res.stderr
    report = json.loads((out_dir / "baselines_dev.json").read_text(encoding="utf-8"))
    assert report["n_dev"] == 36
    assert "test не использовался" in report["evaluation_type"]
    for method in ("topic", "nws", "llm"):
        m_full = report["methods_dev_full"][method]
        assert m_full["coverage_count"] == 36
        assert len(m_full["ci95"]["roc_auc"]) == 2
        assert len(m_full["ci95"]["pr_auc"]) == 2
    assert report["methods_dev_full"]["llm"]["roc_auc"] > 0.9


def test_final_mode_evaluates_holdout_without_leakage(tmp_path):
    res = run_script([
        str(SCRIPT), "--final", "--synthetic", "--out", str(tmp_path), "--no-figures",
    ])
    assert res.returncode == 0, res.stdout + res.stderr
    report = json.loads((tmp_path / "metrics.json").read_text(encoding="utf-8"))
    assert report["warning"] == "СИНТЕТИЧЕСКИЙ демо-прогон — не реальная оценка качества"
    assert report["n_train"] > 20 and report["n_test"] > 20
    for method in ("hybrid", "llm", "taste_model", "nws", "topic"):
        assert method in report["methods"]
        assert report["methods"][method]["roc_auc"] >= 0.0
        assert len(report["methods"][method]["ci95"]["roc_auc"]) == 2
        assert len(report["methods"][method]["ci95"]["pr_auc"]) == 2
    assert report["methods"]["hybrid"]["state_bytes"] <= 20_000
    assert report["taste_model_dev_cv"]["stage"] in {"trained", "untrained"}


