import json
from datetime import datetime, timezone

import numpy as np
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
