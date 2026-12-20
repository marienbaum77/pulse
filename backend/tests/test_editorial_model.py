import json
from datetime import datetime, timezone

import numpy as np
from psycopg.types.json import Jsonb
import pytest

from app import db
from app.pipeline import editorial_model as em
from app.pipeline import taste_model as tm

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


def test_state_serialization_stays_below_twenty_kb():
    rng = np.random.default_rng(2)
    state = {
        "stage": "trained",
        "w": rng.normal(size=1024).tolist(),
        "w_taste": rng.normal(size=1024).tolist(),
        "window_z": rng.normal(size=100).tolist(),
        "metrics": {"n_pos": 100},
    }
    compact = em._compact_state(state)
    assert len(json.dumps(compact, ensure_ascii=False, separators=(",", ":")).encode()) <= em.MAX_STATE_BYTES
    assert em.serialized_state_size(state) <= em.MAX_STATE_BYTES


def test_taste_model_metrics_and_scoring_without_sklearn_in_runtime():
    # Проверка вычисления ROC-AUC, PR-AUC и bootstrap метрик
    y = np.asarray([1] * 20 + [0] * 20)
    rng = np.random.default_rng(3)
    scores = y + rng.normal(0, 0.4, 40)
    res = tm.bootstrap_metrics(y, scores, rounds=200)
    assert res["metrics_status"] == "ok"
    assert res["roc_auc"] > 0.8
    assert res["pr_auc"] > 0.8
    for key in ("pr_auc_ci", "roc_auc_ci", "positive_rate_ci", "precision_at_5_ci", "precision_at_10_ci"):
        low, high = res[key]
        assert 0 <= low <= high <= 1

    small = tm.bootstrap_metrics([1, 0, 1], [0.9, 0.1, 0.8])
    assert small["metrics_status"] == "н/д, недостаточно данных"
    assert small["pr_auc"] is None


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
    # 1. Проверяем, что sync_examples записывает и обновляет meta.decided_at из publications.sent_at / drafts.updated_at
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

    # 5. Двухуровневый стекинг (meta_model) обучается на OOF и даёт откалиброванные оценки 0..10
    assert state1["model_type"] == "logreg_stack_v2"
    assert isinstance(state1.get("meta_model"), dict)
    assert len(state1["meta_model"]["w"]) == len(tm.META_FEATURE_NAMES)
    pos_mask = np.asarray([r["label"] == 1 for r in dev_rows], dtype=bool)
    neg_mask = np.asarray([r["label"] == 0 for r in dev_rows], dtype=bool)
    meta_scores = tm.predict_taste_scores(
        state1,
        vecs,
        pos_vecs=tm.l2_normalize(vecs[pos_mask]),
        neg_vecs=tm.l2_normalize(vecs[neg_mask]),
        query_ids=[r["cluster_id"] for r in dev_rows],
        pos_ids=[r["cluster_id"] for r in dev_rows if r["label"] == 1],
        neg_ids=[r["cluster_id"] for r in dev_rows if r["label"] == 0],
        titles=["Релиз новой LLM"] * len(dev_rows),
    )
    assert meta_scores is not None
    assert float(meta_scores[pos_mask].mean()) > float(meta_scores[neg_mask].mean())
    assert np.all((meta_scores >= 0.0) & (meta_scores <= 10.0))


@pytest.mark.usefixtures("clean")
async def test_sync_examples_deduplicates_renamed_cluster_and_prefers_manual_label():
    pid = await make_project(channel=False)
    vec = np.zeros(256, dtype=np.float32)
    vec[0] = 1.0
    c_auto = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen) VALUES (%s, 'Старый заголовок', now(), now()) RETURNING id",
        (pid,),
    )
    c_man = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen) VALUES (%s, 'Автозаголовок', now(), now()) RETURNING id",
        (pid,),
    )
    for cid, suffix, title in ((c_auto["id"], "r1", "Старый заголовок"), (c_man["id"], "r2", "Автозаголовок")):
        await db.execute(
            "INSERT INTO items(project_id, url_hash, title, published_at, status, cluster_id, title_embedding) "
            "VALUES (%s, %s, %s, now(), 'clustered', %s, %s)",
            (pid, suffix, title, cid, vec),
        )
        await db.execute("INSERT INTO drafts(project_id, cluster_ids, status) VALUES (%s, %s, 'rejected')", (pid, [cid]))

    await em.sync_examples(pid)
    await db.execute("UPDATE clusters SET title = 'Новый заголовок' WHERE id = %s", (c_auto["id"],))
    await db.execute(
        "INSERT INTO editorial_examples(project_id, label, source_kind, hook_text, hook_embedding, cluster_id, meta) "
        "VALUES (%s, 1, 'editor_approved', 'Ручной эталон', %s, %s, %s)",
        (pid, vec, c_man["id"], Jsonb({"manual_label": "true", "vector_source": "title"})),
    )
    await em.sync_examples(pid)

    rows = await db.fetchall(
        "SELECT cluster_id, label, hook_text, meta FROM editorial_examples WHERE project_id = %s ORDER BY cluster_id, id",
        (pid,),
    )
    assert len(rows) == 2
    by_cid = {int(r["cluster_id"]): r for r in rows}
    assert by_cid[c_auto["id"]]["hook_text"] == "Новый заголовок"
    assert by_cid[c_man["id"]]["label"] == 1
    assert by_cid[c_man["id"]]["meta"].get("manual_label") == "true"


def test_blend_hybrid_score_ignores_model_when_roc_auc_ci_not_above_half():
    weak_state = {
        "stage": "trained",
        "blend_weight": 0.5,
        "metrics": {"cv": {"roc_auc": 0.54, "roc_auc_ci": [0.48, 0.65]}},
    }
    assert tm.blend_hybrid_score(7.4, 9.8, weak_state) == 7.4

    strong_state = {
        "stage": "trained",
        "blend_weight": 0.5,
        "metrics": {"cv": {"roc_auc": 0.72, "roc_auc_ci": [0.55, 0.78]}},
    }
    assert tm.blend_hybrid_score(7.4, 9.8, strong_state) == 8.6


@pytest.mark.usefixtures("clean")
async def test_score_candidates_taste_penalizes_ood_low_topic_fit_and_low_pos_sim():
    pid = await make_project(channel=False)
    e0 = np.zeros(256, dtype=np.float32)
    e0[0] = 1.0
    e1 = np.zeros(256, dtype=np.float32)
    e1[1] = 1.0
    e2 = np.zeros(256, dtype=np.float32)
    e2[2] = 1.0

    for i in range(15):
        await db.execute(
            "INSERT INTO editorial_examples(project_id, label, source_kind, hook_text, hook_embedding, meta) "
            "VALUES (%s, 1, 'editor_approved', %s, %s, %s)",
            (pid, f"Позитивный пример {i}", e0, Jsonb({"manual_label": "true", "vector_source": "title"})),
        )
        await db.execute(
            "INSERT INTO editorial_examples(project_id, label, source_kind, hook_text, hook_embedding, meta) "
            "VALUES (%s, 0, 'editor_rejected', %s, %s, %s)",
            (pid, f"Негативный пример {i}", e1, Jsonb({"manual_label": "true", "vector_source": "title"})),
        )

    for i in range(22):
        mix = (0.2 + 0.6 * (i % 5) / 4.0) * e0 + (0.8 - 0.6 * (i % 5) / 4.0) * e1
        c = await db.fetchone(
            "INSERT INTO clusters(project_id, title, first_seen, last_seen, score_breakdown) "
            "VALUES (%s, %s, now(), now(), %s) RETURNING id",
            (pid, f"Оконный сюжет {i}", Jsonb({"topic_fit": {"value": 0.55}})),
        )
        await db.execute(
            "INSERT INTO items(project_id, url_hash, title, published_at, status, cluster_id, title_embedding) "
            "VALUES (%s, %s, %s, now(), 'clustered', %s, %s)",
            (pid, f"win-{i}", f"Оконный сюжет {i}", c["id"], mix),
        )

    c_in = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen, score_breakdown) "
        "VALUES (%s, 'Целевой релиз ИИ-модели', now(), now(), %s) RETURNING id",
        (pid, Jsonb({"topic_fit": {"value": 0.65}})),
    )
    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, published_at, status, cluster_id, title_embedding) "
        "VALUES (%s, 'cand-in', 'Целевой релиз ИИ-модели', now(), 'clustered', %s, %s)",
        (pid, c_in["id"], e0),
    )

    c_ood = await db.fetchone(
        "INSERT INTO clusters(project_id, title, first_seen, last_seen, score_breakdown) "
        "VALUES (%s, 'Премьера нового фильма', now(), now(), %s) RETURNING id",
        (pid, Jsonb({"topic_fit": {"value": 0.20}})),
    )
    await db.execute(
        "INSERT INTO items(project_id, url_hash, title, published_at, status, cluster_id, title_embedding) "
        "VALUES (%s, 'cand-ood', 'Премьера нового фильма', now(), 'clustered', %s, %s)",
        (pid, c_ood["id"], e2),
    )

    w = np.zeros(256, dtype=float)
    w[0] = 1.0
    w[1] = -1.0
    project_strong = {
        "id": pid,
        "editorial_model_state": {
            "stage": "trained",
            "w": w.tolist(),
            "b": 0.0,
            "metrics": {"cv": {"roc_auc": 0.82, "roc_auc_ci": [0.70, 0.92]}},
        },
    }
    scores = await tm.score_candidates_taste(project_strong, [c_in["id"], c_ood["id"]])
    assert scores[c_in["id"]] >= 7.0
    assert scores[c_ood["id"]] < 5.0
    assert scores[c_ood["id"]] < scores[c_in["id"]]

    project_weak = {
        "id": pid,
        "editorial_model_state": {
            "stage": "trained",
            "w": w.tolist(),
            "b": 0.0,
            "metrics": {"cv": {"roc_auc": 0.52, "roc_auc_ci": [0.45, 0.60]}},
        },
    }
    weak_scores = await tm.score_candidates_taste(project_weak, [c_in["id"]])
    assert weak_scores[c_in["id"]] < 6.0

    # Калиброванный порог z_floor_8 не пропускает на 8+ в «слабый» день, даже если сюжет лучший в окне
    project_gated = {
        "id": pid,
        "editorial_model_state": {
            "stage": "trained",
            "w": w.tolist(),
            "b": 0.0,
            "z_floor_7": 4.0,
            "z_floor_8": 5.0,
            "metrics": {"cv": {"roc_auc": 0.82, "roc_auc_ci": [0.70, 0.92]}},
        },
    }
    gated_scores = await tm.score_candidates_taste(project_gated, [c_in["id"]])
    assert gated_scores[c_in["id"]] < 8.0


@pytest.mark.usefixtures("clean")
async def test_sync_examples_includes_excluded_clusters_unsent_approved_and_preserves_cleared():
    from app.pipeline import drafts_service

    pid = await make_project(channel=False)
    vec = np.zeros(256, dtype=np.float32)
    vec[0] = 1.0

    c_app = await db.fetchone(
        "INSERT INTO clusters(project_id, title, state, first_seen, last_seen) VALUES (%s, 'Одобренный без отправки', 'drafted', now(), now()) RETURNING id",
        (pid,),
    )
    c_exc = await db.fetchone(
        "INSERT INTO clusters(project_id, title, state, first_seen, last_seen) VALUES (%s, 'Исключённый сюжет', 'excluded', now(), now()) RETURNING id",
        (pid,),
    )
    c_rej = await db.fetchone(
        "INSERT INTO clusters(project_id, title, state, first_seen, last_seen) VALUES (%s, 'Отклонённый и очищенный', 'excluded', now(), now()) RETURNING id",
        (pid,),
    )
    for cid, h, title in (
        (c_app["id"], "h-app-unsent", "Одобренный без отправки"),
        (c_exc["id"], "h-exc", "Исключённый сюжет"),
        (c_rej["id"], "h-rej-clr", "Отклонённый и очищенный"),
    ):
        await db.execute(
            "INSERT INTO items(project_id, url_hash, title, published_at, status, cluster_id, title_embedding) "
            "VALUES (%s, %s, %s, now(), 'clustered', %s, %s)",
            (pid, h, title, cid, vec),
        )

    await db.execute(
        "INSERT INTO drafts(project_id, cluster_ids, status, instant, approved_by) VALUES (%s, %s, 'approved', false, 1)",
        (pid, [c_app["id"]]),
    )
    await db.execute(
        "INSERT INTO drafts(project_id, cluster_ids, status, instant) VALUES (%s, %s, 'rejected', false)",
        (pid, [c_rej["id"]]),
    )

    await drafts_service.clear(pid)
    assert not await db.fetchall("SELECT 1 FROM drafts WHERE project_id = %s AND status = 'rejected'", (pid,))

    await em.sync_examples(pid)
    rows = await db.fetchall("SELECT hook_text, label, source_kind FROM editorial_examples WHERE project_id = %s", (pid,))
    by_hook = {r["hook_text"]: (int(r["label"]), r["source_kind"]) for r in rows}
    assert by_hook == {
        "Одобренный без отправки": (1, "editor_approved"),
        "Исключённый сюжет": (0, "editor_rejected"),
        "Отклонённый и очищенный": (0, "editor_rejected"),
    }

    summary = await em.live_editorial_summary(pid)
    assert summary["n_pos"] == 1
    assert summary["n_neg"] == 2


def test_tie_aware_average_precision_and_precision_at_k_match_sklearn():
    from sklearn.metrics import average_precision_score, roc_auc_score

    # 1. Константные оценки должны давать AP = P@k = доле позитивов (~0.1887 на 10/53), независимо от порядка строк
    y_const = np.array([1] * 10 + [0] * 43, dtype=int)
    s_const = np.full(53, 5.0, dtype=float)
    expected_prev = 10.0 / 53.0
    assert abs(tm.prevalence_baseline(y_const) - expected_prev) < 1e-12
    assert abs(tm.average_precision(y_const, s_const) - expected_prev) < 1e-12
    assert abs(tm.average_precision(y_const, s_const) - average_precision_score(y_const, s_const)) < 1e-12
    assert abs(tm.pr_auc_trapezoid(y_const, s_const) - expected_prev) < 1e-12
    assert abs(tm.precision_at_k(y_const, s_const, 5) - expected_prev) < 1e-12
    assert abs(tm.precision_at_k(y_const, s_const, 10) - expected_prev) < 1e-12
    assert abs(tm.roc_auc(y_const, s_const) - 0.5) < 1e-12

    # 2. Инвариантность к перестановкам строк при наличии одинаковых оценок (связок)
    rng = np.random.default_rng(123)
    for _ in range(30):
        y = rng.integers(0, 2, size=53)
        if y.sum() == 0 or y.sum() == len(y):
            y[0], y[1] = 1, 0
        # Дискретные оценки с множественными связками (как у LLM 1..10 или квантованных моделей)
        s = rng.integers(0, 6, size=53).astype(float)
        ap_ref = float(average_precision_score(y, s))
        roc_ref = float(roc_auc_score(y, s))
        ap_val = tm.average_precision(y, s)
        roc_val = tm.roc_auc(y, s)
        p5_val = tm.precision_at_k(y, s, 5)
        p10_val = tm.precision_at_k(y, s, 10)
        assert abs(ap_val - ap_ref) < 1e-12
        assert abs(roc_val - roc_ref) < 1e-12

        perm = rng.permutation(len(y))
        assert abs(tm.average_precision(y[perm], s[perm]) - ap_val) < 1e-12
        assert abs(tm.pr_auc_trapezoid(y[perm], s[perm]) - tm.pr_auc_trapezoid(y, s)) < 1e-12
        assert abs(tm.roc_auc(y[perm], s[perm]) - roc_val) < 1e-12
        assert abs(tm.precision_at_k(y[perm], s[perm], 5) - p5_val) < 1e-12
        assert abs(tm.precision_at_k(y[perm], s[perm], 10) - p10_val) < 1e-12


def test_confidence_shrink_factor_preserves_ranking_above_half():
    assert tm.confidence_shrink_factor(None) == 0.0
    assert tm.confidence_shrink_factor({"stage": "untrained"}) == 0.0
    assert tm.confidence_shrink_factor({
        "stage": "trained",
        "metrics": {"cv": {"roc_auc": 0.72, "roc_auc_ci": [0.55, 0.88]}},
    }) == 1.0
    assert tm.confidence_shrink_factor({
        "stage": "trained",
        "metrics": {"cv": {"roc_auc": 0.45, "roc_auc_ci": [0.25, 0.65]}},
    }) == 0.0
    mid = tm.confidence_shrink_factor({
        "stage": "trained",
        "metrics": {"cv": {"roc_auc": 0.575, "roc_auc_ci": [0.42, 0.73]}},
    })
    assert abs(mid - 0.5) < 1e-4


def test_grouped_cv_falls_back_to_stratified_when_temporal_blocks_degenerate():
    # Имитируем пакетную разметку (как в проекте «Игры»): 89 записей (19+/70-),
    # где часть временных блоков одноклассовые и доля позитивов резко скачет между днями.
    rng = np.random.default_rng(7)
    rows = []
    # Блок 0: 15 негативов; блок 1: 4+/11-; блок 2: 12+/3-; блок 3: 1+/14-; блок 4: 2+/13-; хвост: 14 негативов
    schedule = (
        [0] * 15
        + [1] * 4 + [0] * 11
        + [1] * 12 + [0] * 3
        + [1] * 1 + [0] * 14
        + [1] * 2 + [0] * 13
        + [0] * 14
    )
    assert len(schedule) == 89 and sum(schedule) == 19
    for idx, label in enumerate(schedule):
        day = 1 + (idx // 5)
        rows.append({
            "cluster_id": 1000 + idx,
            "event_group": f"eg_{idx}",
            "label": label,
            "published_at": f"2026-12-{min(28, day):02d}T12:00:00+00:00",
            "meta": {"vector_source": "title", "decided_at": f"2026-12-{min(28, day):02d}T12:00:00+00:00"},
        })
    y = np.asarray(schedule, dtype=int)
    splits, split_kind = tm.build_grouped_cv_splits_with_kind(rows, y, n_splits=5)
    assert split_kind == "stratified_group by event_group on dev"
    covered = set()
    for tr_idx, va_idx in splits:
        tr_groups = {rows[i]["event_group"] for i in tr_idx}
        va_groups = {rows[i]["event_group"] for i in va_idx}
        assert not (tr_groups & va_groups)
        covered.update(va_idx.tolist())
    assert len(covered) >= int(0.8 * len(rows))

    signal = np.zeros(64, dtype=np.float64)
    signal[0] = 1.0
    vecs = np.asarray([
        rng.normal(scale=0.8, size=64) + (1.2 if r["label"] == 1 else -0.4) * signal
        for r in rows
    ], dtype=np.float32)
    state = tm.fit_taste_model(rows, vecs, seed=42)
    cv = state["metrics"]["cv"]
    assert cv["split"] == "stratified_group by event_group on dev"
    assert cv["roc_auc"] > 0.65
    assert cv["roc_auc_ci"][0] > 0.50


def test_meta_model_selection_falls_back_to_l1_when_l2_degrades(monkeypatch):
    rng = np.random.default_rng(11)
    rows = [
        {
            "cluster_id": i,
            "event_group": f"g_{i}",
            "label": 1 if i % 3 == 0 else 0,
            "published_at": f"2026-10-{(i % 28) + 1:02d}T12:00:00+00:00",
            "meta": {"vector_source": "title", "source_id": 1 + (i % 4)},
        }
        for i in range(60)
    ]
    signal = np.zeros(64, dtype=np.float64)
    signal[0] = 1.0
    vecs = np.asarray([
        rng.normal(scale=0.7, size=64) + (1.5 if r["label"] == 1 else -1.0) * signal
        for r in rows
    ], dtype=np.float32)

    orig_build = tm.build_meta_features

    def _corrupted_meta(z_lin, top3_pos, top3_neg, source_priors, topic_fits, source_counts, titles):
        mat = orig_build(z_lin, top3_pos, top3_neg, source_priors, topic_fits, source_counts, titles)
        # Инвертируем z_lin, имитируя переобученный / инвертированный 2-й уровень
        mat[:, 0] = -mat[:, 0]
        return mat

    monkeypatch.setattr(tm, "build_meta_features", _corrupted_meta)
    state = tm.fit_taste_model(rows, vecs, seed=42)
    assert state["stage"] == "trained"
    assert state["model_type"] == "logreg_l2"
    assert state["meta_model"] is None
    assert state["metrics"]["cv"]["roc_auc"] > 0.70


@pytest.mark.usefixtures("clean")
async def test_train_taste_project_keeps_validated_champion_on_regression():
    pid = await make_project(channel=False)
    w_champ = np.zeros(256, dtype=float)
    w_champ[0] = 1.0
    champion = {
        "stage": "trained",
        "model_type": "logreg_l2",
        "version": "20261201000000",
        "trained_at": "2026-12-01T00:00:00+00:00",
        "dim": 256,
        "w": w_champ.tolist(),
        "b": 0.0,
        "window_z": [0.0] * 25,
        "metrics": {
            "n_pos": 20,
            "n_neg": 20,
            "cv": {"roc_auc": 0.78, "roc_auc_ci": [0.62, 0.90], "n_test": 40, "n_folds": 4},
        },
    }
    await db.execute(
        "UPDATE projects SET editorial_model_state = %s, editorial_actions_since_train = 7 WHERE id = %s",
        (Jsonb(champion), pid),
    )

    # Добавляем полностью неразделимые шумовые векторы (одинаковые для обоих классов -> ROC-AUC ~ 0.50)
    rng = np.random.default_rng(19)
    for i in range(15):
        v = rng.normal(size=256).astype(np.float32)
        await db.execute(
            "INSERT INTO editorial_examples(project_id, label, source_kind, hook_text, hook_embedding, meta) "
            "VALUES (%s, 1, 'editor_approved', %s, %s, %s)",
            (pid, f"Шумовой плюс {i}", v, Jsonb({"vector_source": "title", "decided_at": f"2026-12-{(i % 20) + 1:02d}T10:00:00+00:00"})),
        )
        await db.execute(
            "INSERT INTO editorial_examples(project_id, label, source_kind, hook_text, hook_embedding, meta) "
            "VALUES (%s, 0, 'editor_rejected', %s, %s, %s)",
            (pid, f"Шумовой минус {i}", v, Jsonb({"vector_source": "title", "decided_at": f"2026-12-{(i % 20) + 1:02d}T11:00:00+00:00"})),
        )

    result = await tm.train_taste_project(pid, seed=42)
    assert result["version"] == "20261201000000"
    assert result["metrics"]["cv"]["roc_auc"] == 0.78
    assert isinstance(result.get("last_retrain_rejected"), dict)
    assert result["last_retrain_rejected"]["reason"] in {"challenger_roc_at_or_below_chance", "cv_regression"}

    proj = await db.fetchone("SELECT editorial_model_state, editorial_actions_since_train FROM projects WHERE id = %s", (pid,))
    assert proj["editorial_actions_since_train"] == 0
    assert proj["editorial_model_state"]["version"] == "20261201000000"


@pytest.mark.usefixtures("clean")
async def test_auto_publish_does_not_trigger_retrain_by_default_and_retrain_debounces(monkeypatch):
    monkeypatch.delenv("EDITORIAL_INCLUDE_AUTO_PUBLISHED", raising=False)
    assert em.include_auto_published_enabled() is False

    pid = await make_project(channel=False)
    await db.execute(
        "UPDATE projects SET editorial_model_state = %s WHERE id = %s",
        (Jsonb({"stage": "trained", "version": "20261201000000", "dim": 256, "w": [0.1] * 256}), pid),
    )

    for _ in range(8):
        await em.register_editorial_action(pid)

    jobs_rows = await db.fetchall(
        "SELECT id, status, run_at > now() + interval '10 seconds' AS delayed FROM jobs "
        "WHERE kind = 'train_editorial_model' AND payload->>'project_id' = %s",
        (str(pid),),
    )
    assert len(jobs_rows) == 1
    assert jobs_rows[0]["status"] == "queued"
    assert jobs_rows[0]["delayed"] is True

    proj = await db.fetchone("SELECT editorial_actions_since_train FROM projects WHERE id = %s", (pid,))
    # После постановки задачи на 5-м действии ещё 3 клика увеличили счётчик до 3,
    # но дублирующая задача в очередь не добавилась.
    assert proj["editorial_actions_since_train"] == 3
