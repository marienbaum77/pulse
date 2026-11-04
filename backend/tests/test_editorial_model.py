import json
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from app import db
from app.pipeline import editorial_model as em

from .helpers import make_project


def test_extract_hook_text_cleans_first_line_and_limits_length():
    text = "  \n🔥 **Важный** [заголовок](https://example.com) https://t.me/source\nЛид не нужен"
    assert em.extract_hook_text(text) == "Важный заголовок"
    assert len(em.extract_hook_text("Очень длинный заголовок " * 20)) <= 140
    assert "вторая строка" not in em.extract_hook_text("Первая строка\nвторая строка")


def test_ad_detector():
    assert em.is_ad("Скидка по промокоду PULSE")
    assert em.is_ad("#партнёрский пост")
    assert em.is_ad("Наш бот в закрепе")
    assert not em.is_ad("Исследование рынка рекламы")


def test_reference_engagement_weight_and_dead_zone():
    now = datetime(2026, 1, 10, tzinfo=timezone.utc)
    posts = []
    for i in range(61):
        views = 50
        if i == 10:
            views = 120
        elif i == 20:
            views = 20
        elif i == 30:
            views = 40
        posts.append({"text": f"Заголовок {i}", "title": f"Заголовок {i}", "views": views,
                      "published_at": now - timedelta(days=5), "url": f"https://t.me/test/{i}", "meta": {}})
    rows = em.classify_reference_posts(posts, now)
    by_url = {r["external_url"]: r for r in rows}
    assert by_url["https://t.me/test/10"]["label"] == 1
    assert by_url["https://t.me/test/10"]["sample_weight"] > 1
    assert by_url["https://t.me/test/20"]["source_kind"] == "reference_weak"
    assert "https://t.me/test/30" not in by_url


def test_reference_channel_with_few_views_is_all_positive_except_ads():
    now = datetime(2026, 1, 10, tzinfo=timezone.utc)
    posts = [{"text": f"Пост {i}", "views": 10 + i, "published_at": now - timedelta(days=3),
              "url": str(i), "meta": {}} for i in range(10)]
    posts.append({"text": "#реклама Пост", "views": 1000, "published_at": now - timedelta(days=3),
                  "url": "ad", "meta": {}})
    rows = em.classify_reference_posts(posts, now)
    assert sum(r["label"] == 1 for r in rows) == 10
    assert next(r for r in rows if r["source_kind"] == "reference_ad")["sample_weight"] == 2


def test_fisher_separates_gaussians_and_is_finite_when_dim_exceeds_rows():
    rng = np.random.default_rng(4)
    x = np.vstack((rng.normal(-1, 0.2, size=(12, 40)), rng.normal(1, 0.2, size=(12, 40))))
    y = np.asarray([0] * 12 + [1] * 12)
    w, b = em.fit_fisher(x, y, alpha=0.5)
    assert np.isfinite(w).all() and np.isfinite(b)
    assert float((x @ w + b)[y == 1].mean()) > float((x @ w + b)[y == 0].mean())


def test_platt_calibration_is_monotonic():
    raw = np.asarray([-3.0, -1.0, 1.0, 3.0])
    a, b = em.fit_platt(raw, [0, 0, 1, 1])
    probabilities = 1 / (1 + np.exp(-(a * raw + b)))
    assert a > 0
    assert np.all(np.diff(probabilities) > 0)


def test_t8_requires_gold_precision_and_ten_hits():
    p = np.asarray([0.95] * 10 + [0.8] * 10 + [0.1] * 10)
    y = np.asarray([1] * 10 + [0] * 10 + [0] * 10)
    gold = np.ones(30, dtype=bool)
    assert em.choose_t8(p, y, gold) == 0.95
    assert em.choose_t8(p[:9], y[:9], gold[:9]) is None


def test_piecewise_scale_is_monotonic_and_capped_without_t8():
    values = [em.probability_to_score(p / 100, 0.4, 0.8) for p in range(101)]
    assert values[0] == 0 and values[-1] == 10
    assert np.all(np.diff(values) >= 0)
    capped = [em.probability_to_score(p / 100, 0.4, None) for p in range(101)]
    assert capped[-1] == 7 and max(capped) <= 7


def test_negative_twin_caps_score_at_four():
    state = {"w_taste": [0.0, 0.0], "b": 10.0, "stage": "A_only", "platt": [1.0, 0.0],
             "scale_median": 0.2, "t8": None, "NEG_MARGIN": 0.03}
    bank = {"vectors": np.asarray([[0.0, 1.0], [1.0, 0.0]], dtype=np.float32), "labels": [1, 0],
            "source_kinds": ["reference_channel", "editor_rejected"], "hooks": ["позитив", "негатив"]}
    score, _ = em.score_features(state, bank, np.asarray([1.0, 0.0]), {})
    assert score <= 4


def test_loo_knn_excludes_self_and_same_cluster():
    vectors = np.asarray([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
    wanted = np.ones(3, dtype=bool)
    assert em.loo_top3(vectors, 0, wanted, [10, 10, 20]) == 0


def test_fallback_never_allows_autopublish():
    score, _ = em.fallback_score({"topic_fit": 1, "coverage": 1, "anchor": 1, "criteria_fit": 1})
    assert score <= 6.5


def test_state_serialization_stays_below_twenty_kb():
    rng = np.random.default_rng(2)
    state = {"w_taste": rng.normal(size=1024).tolist(), "criteria_vector": rng.normal(size=1024).tolist(),
             "metrics": {"n_pos": 100}, "stage": "A_only"}
    compact = em._compact_state(state)
    assert len(json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode()) <= em.MAX_STATE_BYTES
    assert em.serialized_state_size(state) <= em.MAX_STATE_BYTES


def test_training_with_reference_only_in_stage_a_and_ablations():
    rng = np.random.default_rng(8)
    examples = []
    vectors = []
    features = {}
    for i in range(160):
        reference = i < 20
        label = 1 if reference else i % 2
        kind = "reference_channel" if reference else ("editor_approved" if label else "editor_rejected")
        examples.append({"label": label, "source_kind": kind, "cluster_id": None if reference else i,
                         "created_at": f"2026-01-01T{i // 60:02d}:{i % 60:02d}:00"})
        vectors.append(rng.normal(size=4) + (1 if label else -1) * np.asarray([2, 0, 0, 0]))
        if not reference:
            features[i] = {"anchor": 1.0, "coverage": 0.5}
    llm_scores = {i: 9.0 if row["label"] else 1.0 for i, row in enumerate(examples)
                  if row["source_kind"] != "reference_channel"}
    state = em.train_model(examples, np.asarray(vectors), features, llm_scores=llm_scores)
    assert state["stage"] == "AB"
    assert state["metrics"]["n_val"] > 0 and state["metrics"]["n_test"] > 0
    assert state["metrics"]["n_compared"] == state["metrics"]["n_test"]
    assert state["metrics"]["llm_roc_auc"] == 1.0
    assert state["metrics"]["paired_roc_auc"] is not None
    anchor = em.train_model(examples, np.asarray(vectors), features, ablate="anchor")
    knn = em.train_model(examples, np.asarray(vectors), features, ablate="knn")
    taste = em.train_model(examples, np.asarray(vectors), features, ablate="taste_only")
    assert anchor["feature_mean"][em.FEATURE_NAMES.index("anchor")] == 0
    assert all(knn["feature_mean"][em.FEATURE_NAMES.index(name)] == 0
               for name in ("sim_pos_top3", "sim_neg_top3", "contrast_margin"))
    assert taste["stage"] == "A_only" and not taste["stage_b_weights"]
    assert taste["t8"] is None and taste["metrics"]["precision_at_8"] is None


def test_single_class_temporal_test_has_no_auc_or_precision_at_8():
    rng = np.random.default_rng(10)
    labels = [1] * 30 + [0] * 15 + [1] * 15
    examples = [{"label": label, "source_kind": "editor_approved" if label else "editor_rejected",
                 "cluster_id": i, "created_at": f"2026-01-01T{i // 60:02d}:{i % 60:02d}:00"}
                for i, label in enumerate(labels)]
    vectors = np.asarray([rng.normal(size=4) + (1 if label else -1) * np.asarray([2, 0, 0, 0])
                          for label in labels])
    state = em.train_model(examples, vectors, {i: {"coverage": 0.5} for i in range(len(examples))})
    assert state["metrics"]["n_test"] == 12
    assert state["metrics"]["positive_rate"] == 1.0
    assert state["metrics"]["roc_auc"] is None and state["metrics"]["roc_auc_ci"] is None
    assert state["metrics"]["precision_at_8"] is None and state["t8"] is None


def test_reference_posts_excluded_from_gold_and_splits_and_counts_tracked():
    rng = np.random.default_rng(11)
    examples = []
    features = {}
    for i in range(40):
        if i < 16:
            kind = "reference_channel" if i % 2 == 0 else "reference_weak"
            label = 1 if kind == "reference_channel" else 0
            cid = None
        else:
            label = i % 2
            kind = "editor_approved" if label else "editor_rejected"
            cid = i
            features[i] = {"coverage": 0.5}
        examples.append({
            "label": label, "source_kind": kind, "cluster_id": cid,
            "created_at": f"2026-01-{i + 1:02d}T00:00:00+00:00",
            "meta": {"vector_source": "title"},
        })
    examples.append({
        "label": 1, "source_kind": "editor_approved", "cluster_id": 999,
        "created_at": "2026-02-15T00:00:00+00:00",
        "meta": {"vector_source": "centroid"},
    })
    features[len(examples) - 1] = {"coverage": 0.5}
    vectors = np.asarray([rng.normal(size=4) + (1 if row["label"] else -1) * np.asarray([2, 0, 0, 0])
                          for row in examples])
    state = em.train_model(examples, vectors, features)
    assert state["metrics"]["n_gold"] == 24
    assert state["metrics"]["n_gold_human"] == 24
    assert state["metrics"]["n_reference"] == 16
    assert state["metrics"]["n_vector_title"] == 40
    assert state["metrics"]["n_val"] + state["metrics"]["n_test"] <= 24


def test_rolling_origin_splits_are_temporal_and_cluster_disjoint():
    examples = []
    for i in range(60):
        examples.append({"label": i % 2, "source_kind": "editor_approved" if i % 2 else "editor_rejected",
                         "cluster_id": i // 2, "created_at": f"2026-01-01T{i // 60:02d}:{i % 60:02d}:00"})
    rows = list(range(60))
    folds = em.rolling_origin_splits(examples, rows, rows)
    assert 2 <= len(folds) <= 5
    for fold in folds:
        assert not (fold["train_clusters"] & fold["test_clusters"])
        assert not (fold["val_clusters"] & fold["test_clusters"])
        last_train = max(examples[n]["created_at"] for n in fold["train_rows"] + fold["val_rows"])
        assert all(examples[n]["created_at"] > last_train for n in fold["test_rows"])


def test_bootstrap_metrics_reports_na_for_small_test_and_ci_otherwise():
    small = em.bootstrap_metrics([1, 0, 1], [0.9, 0.1, 0.8])
    assert small["metrics_status"] == "н/д, недостаточно данных" and small["pr_auc"] is None
    rng = np.random.default_rng(3)
    y = np.asarray([1] * 20 + [0] * 20)
    scores = y + rng.normal(0, 0.5, 40)
    full = em.bootstrap_metrics(y, scores, rounds=200)
    assert full["metrics_status"] == "ok"
    for key in ("pr_auc_ci", "roc_auc_ci", "positive_rate_ci", "precision_at_5_ci", "precision_at_10_ci"):
        low, high = full[key]
        assert 0 <= low <= high <= 1


def test_train_model_reports_rolling_cv():
    rng = np.random.default_rng(8)
    examples, vectors, features = [], [], {}
    for i in range(120):
        label = i % 2
        examples.append({"label": label, "source_kind": "editor_approved" if label else "editor_rejected",
                         "cluster_id": i, "created_at": f"2026-01-01T{i // 60:02d}:{i % 60:02d}:00"})
        vectors.append(rng.normal(size=4) + (1 if label else -1) * np.asarray([2, 0, 0, 0]))
        features[i] = {"coverage": 0.5}
    state = em.train_model(examples, np.asarray(vectors), features)
    cv = state["metrics"]["cv"]
    assert cv["n_folds"] >= 2 and cv["n_test"] >= 20
    assert cv["metrics_status"] == "ok" and cv["roc_auc"] > 0.8


def test_training_with_single_class_is_untrained_and_scores_via_fallback():
    rng = np.random.default_rng(9)
    examples = [{"label": 1, "source_kind": "reference_channel", "cluster_id": None,
                 "created_at": f"2026-01-01T00:{i:02d}:00"} for i in range(33)]
    vectors = np.asarray([rng.normal(size=4) for _ in examples])
    state = em.train_model(examples, vectors, {})
    assert state["stage"] == "untrained"
    assert not any(state["w_taste"])
    score, contributions = em.score_features(state, {"vectors": np.empty((0, 4)), "hooks": []},
                                             vectors[0], {"title": "Новый рекорд: 50% роста", "coverage": 0.5})
    assert score <= 6.5
    assert "taste" not in contributions
    few_negatives = examples + [{"label": 0, "source_kind": "reference_ad", "cluster_id": None,
                                 "created_at": "2026-01-02T00:00:00"}]
    vectors2 = np.vstack((vectors, rng.normal(size=(1, 4))))
    assert em.train_model(few_negatives, vectors2, {})["stage"] == "untrained"


@pytest.mark.usefixtures("clean")
async def test_sync_examples_uses_rejected_drafts_not_ignored_items_and_deduplicates():
    pid = await make_project(channel=False)
    accepted = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen) VALUES (%s, 'Решение редактора', now(), now()) RETURNING id",
        (pid,),
    )
    ignored = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen) VALUES (%s, 'Очищенный поток', now(), now()) RETURNING id",
        (pid,),
    )
    vector = np.zeros(256, dtype=np.float32)
    vector[0] = 1
    for cid, status, title, suffix in ((accepted["id"], "clustered", "Решение редактора", "a"),
                                       (ignored["id"], "ignored", "Очищенный поток", "b")):
        await db.execute(
            "INSERT INTO items(project_id, url_hash, title, published_at, status, cluster_id, title_embedding) "
            "VALUES (%s,%s,%s,now(),%s,%s,%s)", (pid, suffix, title, status, cid, vector),
        )
    for cid in (accepted["id"], ignored["id"]):
        await db.execute("INSERT INTO drafts(project_id, cluster_ids, status) VALUES (%s,%s,'rejected')", (pid, [cid]))
    await em.sync_examples(pid)
    await em.sync_examples(pid)
    rows = await db.fetchall("SELECT hook_text, source_kind FROM editorial_examples WHERE project_id = %s", (pid,))
    assert [(r["hook_text"], r["source_kind"]) for r in rows] == [("Решение редактора", "editor_rejected")]


@pytest.mark.usefixtures("clean")
async def test_sync_examples_keeps_only_human_non_instant_gold_and_removes_stale_auto():
    pid = await make_project()
    channel = await db.fetchone("SELECT id FROM channels WHERE project_id = %s", (pid,))
    vector = np.zeros(256, dtype=np.float32)
    vector[0] = 1
    cases = [
        ("Человек одобрил", "approved", False, True),
        ("Автоматически одобрено", "approved", False, False),
        ("Instant одобрено", "approved", True, True),
        ("Человек отклонил", "rejected", False, False),
        ("Instant отклонено", "rejected", True, False),
    ]
    draft_ids = {}
    for i, (title, status, instant, human) in enumerate(cases):
        cluster = await db.fetchone(
            "INSERT INTO clusters(project_id, title, first_seen, last_seen) VALUES (%s,%s,now(),now()) RETURNING id",
            (pid, title),
        )
        await db.execute(
            "INSERT INTO items(project_id, url_hash, title, published_at, status, cluster_id, title_embedding) "
            "VALUES (%s,%s,%s,now(),'clustered',%s,%s)", (pid, f"gold-{i}", title, cluster["id"], vector),
        )
        draft = await db.fetchone(
            "INSERT INTO drafts(project_id, cluster_ids, status, instant, approved_by) VALUES (%s,%s,%s,%s,%s) RETURNING id",
            (pid, [cluster["id"]], status, instant, 1 if human else None),
        )
        draft_ids[title] = draft["id"]
        if status == "approved":
            await db.execute(
                "INSERT INTO publications(draft_id, channel_id, status) VALUES (%s,%s,'sent')",
                (draft["id"], channel["id"]),
            )
    await db.execute(
        "INSERT INTO editorial_examples(project_id, label, source_kind, hook_text, hook_embedding, meta) "
        "VALUES (%s,1,'editor_approved','Автоматически одобрено',%s,jsonb_build_object('draft_id',%s))",
        (pid, vector, draft_ids["Автоматически одобрено"]),
    )
    await em.sync_examples(pid)
    rows = await db.fetchall(
        "SELECT hook_text, source_kind FROM editorial_examples WHERE project_id = %s ORDER BY hook_text", (pid,),
    )
    assert {(r["hook_text"], r["source_kind"]) for r in rows} == {
        ("Человек одобрил", "editor_approved"), ("Человек отклонил", "editor_rejected"),
    }
    await em.sync_examples(pid, include_auto_published=True)
    with_auto = await db.fetchall(
        "SELECT hook_text, source_kind, sample_weight FROM editorial_examples WHERE project_id = %s AND source_kind = 'auto_published'",
        (pid,),
    )
    assert len(with_auto) == 1 and with_auto[0]["hook_text"] == "Автоматически одобрено"
    assert abs(float(with_auto[0]["sample_weight"]) - 0.35) < 1e-5
    await em.sync_examples(pid, include_auto_published=False)
    assert not await db.fetchall(
        "SELECT 1 FROM editorial_examples WHERE project_id = %s AND source_kind = 'auto_published'", (pid,),
    )


@pytest.mark.usefixtures("clean")
async def test_editor_examples_embed_cluster_title_instead_of_centroid_and_mark_missing(monkeypatch):
    pid = await make_project()
    channel = await db.fetchone("SELECT id FROM channels WHERE project_id = %s", (pid,))
    centroid = np.zeros(256, dtype=np.float32)
    centroid[0] = 1.0
    cluster = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen, centroid) "
        "VALUES (%s, 'Старый сюжет без материалов', now(), now(), %s) RETURNING id",
        (pid, centroid),
    )
    draft = await db.fetchone(
        "INSERT INTO drafts(project_id, cluster_ids, status, instant, approved_by) VALUES (%s, %s, 'approved', false, 1) RETURNING id",
        (pid, [cluster["id"]]),
    )
    await db.execute("INSERT INTO publications(draft_id, channel_id, status) VALUES (%s, %s, 'sent')", (draft["id"], channel["id"]))
    await em.sync_examples(pid)
    rows = await db.fetchall(
        "SELECT hook_text, source_kind, hook_embedding, meta FROM editorial_examples WHERE project_id = %s", (pid,),
    )
    assert len(rows) == 1
    assert rows[0]["source_kind"] == "editor_approved"
    assert rows[0]["meta"]["vector_source"] == "title"
    assert rows[0]["hook_embedding"] is not None
    assert not np.allclose(rows[0]["hook_embedding"], centroid)

    provider = em.get_provider()
    monkeypatch.setattr(provider, "embed", lambda texts, **kw: (_ for _ in ()).throw(RuntimeError("embed failed")))
    await em.sync_examples(pid)
    broken = await db.fetchone("SELECT hook_embedding, meta FROM editorial_examples WHERE project_id = %s", (pid,))
    assert broken["hook_embedding"] is None
    assert broken["meta"]["vector_source"] == "missing"
    assert broken["meta"]["excluded"] is True


@pytest.mark.usefixtures("clean")
async def test_temporal_splits_and_sync_use_decided_at_instead_of_created_at():
    # 1. Проверяем, что _temporal_split и rolling_origin_splits сортируют по meta.decided_at, а не по created_at
    examples = []
    for i in range(60):
        # created_at идёт в обратном порядке к decided_at
        created = f"2026-03-{60 - i:02d}T00:00:00+00:00" if 60 - i <= 31 else f"2026-02-{60 - i - 31:02d}T00:00:00+00:00"
        decided = f"2026-01-{(i // 2) + 1:02d}T{(i % 2) * 12:02d}:00:00+00:00"
        examples.append({
            "label": i % 2,
            "source_kind": "editor_approved" if i % 2 else "editor_rejected",
            "cluster_id": i,
            "created_at": created,
            "meta": {"decided_at": decided, "vector_source": "title"},
        })
    rows = list(range(60))
    folds = em.rolling_origin_splits(examples, rows, rows)
    assert len(folds) >= 2
    for fold in folds:
        last_train_decided = max(examples[n]["meta"]["decided_at"] for n in fold["train_rows"] + fold["val_rows"])
        assert all(examples[n]["meta"]["decided_at"] > last_train_decided for n in fold["test_rows"])

    # 2. Проверяем, что sync_examples записывает и обновляет meta.decided_at из publications.sent_at / drafts.updated_at
    pid = await make_project()
    channel = await db.fetchone("SELECT id FROM channels WHERE project_id = %s", (pid,))
    vector = np.zeros(256, dtype=np.float32)
    vector[0] = 1.0
    t_early = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    t_late = datetime(2026, 1, 20, 15, 30, tzinfo=timezone.utc)
    c_app = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen) VALUES (%s, 'Одобренный сюжет', %s, %s) RETURNING id",
        (pid, t_early, t_early),
    )
    c_rej = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen) VALUES (%s, 'Отклонённый сюжет', %s, %s) RETURNING id",
        (pid, t_early, t_early),
    )
    for cid, h, title in ((c_app["id"], "h-app", "Одобренный сюжет"), (c_rej["id"], "h-rej", "Отклонённый сюжет")):
        await db.execute(
            "INSERT INTO items(project_id, url_hash, title, published_at, status, cluster_id, title_embedding) "
            "VALUES (%s, %s, %s, %s, 'clustered', %s, %s)",
            (pid, h, title, t_early, cid, vector),
        )
    d_app = await db.fetchone(
        "INSERT INTO drafts(project_id, cluster_ids, status, instant, approved_by, created_at, updated_at) "
        "VALUES (%s, %s, 'approved', false, 1, %s, %s) RETURNING id",
        (pid, [c_app["id"]], t_early, t_early),
    )
    await db.execute(
        "INSERT INTO publications(draft_id, channel_id, status, sent_at) VALUES (%s, %s, 'sent', %s)",
        (d_app["id"], channel["id"], t_late),
    )
    await db.execute(
        "INSERT INTO drafts(project_id, cluster_ids, status, instant, created_at, updated_at) "
        "VALUES (%s, %s, 'rejected', false, %s, %s)",
        (pid, [c_rej["id"]], t_early, t_late),
    )
    await em.sync_examples(pid)
    synced = await db.fetchall(
        "SELECT source_kind, created_at, meta FROM editorial_examples WHERE project_id = %s ORDER BY source_kind",
        (pid,),
    )
    assert len(synced) == 2
    for row in synced:
        assert row["meta"].get("decided_at") is not None
        assert row["meta"]["decided_at"].startswith("2026-01-20T15:30:00")


def test_taste_model_leakage_reproducibility_and_untrained_threshold():
    from app.pipeline import taste_model as tm

    # 1. Проверка нулевого пересечения dev и test по cluster_id и event_group
    dev_rows = [
        {"cluster_id": 100 + i, "event_group": f"evt_{i // 2}", "label": 1 if i < 20 else 0,
         "published_at": f"2026-01-{(i % 28) + 1:02d}T12:00:00+00:00", "meta": {"vector_source": "title"}}
        for i in range(60)
    ]
    test_rows = [
        {"cluster_id": 500 + i, "event_group": f"evt_test_{i}", "label": i % 2}
        for i in range(25)
    ]
    tm.assert_no_leakage(dev_rows, test_rows)
    with pytest.raises(AssertionError):
        tm.assert_no_leakage(dev_rows, [{"cluster_id": 999, "event_group": "evt_0"}])

    # 2. При 10 положительных примерах возвращается untrained (и гибридный скор равен rank_score, w=1)
    rng = np.random.default_rng(42)
    few_pos = [
        {"cluster_id": i, "event_group": f"e_{i}", "label": 1 if i < 10 else 0, "meta": {"vector_source": "title"}}
        for i in range(40)
    ]
    few_vecs = rng.normal(size=(40, 32)).astype(np.float32)
    untrained = tm.fit_taste_model(few_pos, few_vecs, seed=42)
    assert untrained["stage"] == "untrained"
    assert untrained["blend_weight"] == 1.0
    assert tm.linear_score(untrained, few_vecs[0]) is None
    assert tm.blend_hybrid_score(7.8, 2.0, untrained) == 7.8

    # 3. Повторный запуск с тем же seed даёт идентичные веса с точностью 1e-9, размер состояния <= 20 КБ
    vecs = np.asarray([
        rng.normal(size=64) + (1.5 if r["label"] == 1 else -1.5) * np.eye(1, 64, 0).ravel()
        for r in dev_rows
    ], dtype=np.float32)
    state1 = tm.fit_taste_model(dev_rows, vecs, seed=42)
    state2 = tm.fit_taste_model(dev_rows, vecs, seed=42)
    assert state1["stage"] == "trained"
    assert tm.serialized_state_size(state1) <= tm.MAX_STATE_BYTES
    assert abs(state1["b"] - state2["b"]) < 1e-9
    assert np.max(np.abs(np.asarray(state1["w"]) - np.asarray(state2["w"]))) < 1e-9

    # 4. Рантайм-скоринг работает на numpy и возвращает None при окне < 20
    z_pos = tm.linear_score(state1, vecs[0])
    z_neg = tm.linear_score(state1, vecs[-1])
    assert z_pos is not None and z_neg is not None and z_pos > z_neg
    assert tm.taste_percentile(z_pos, [0.0] * 15) is None
    pct = tm.taste_percentile(z_pos, state1["window_z"])
    assert pct is not None and 0.0 <= pct <= 10.0


