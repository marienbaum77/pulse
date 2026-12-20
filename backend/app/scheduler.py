"""Планировщик: опрос источников, cron-расписания публикаций, обслуживание."""
import asyncio
import logging
import os
import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from croniter import croniter
from psycopg.types.json import Jsonb

from . import db, images, jobs, publisher
from .config import get_settings
from .pipeline import generate, stats
from .textutil import utcnow

log = logging.getLogger("pulse.scheduler")
GRACE = timedelta(minutes=10)  # пропущенный запуск старше этого срока не «догоняем»
MAINTENANCE_EVERY = timedelta(minutes=10)
# Случайный сдвиг при старте: не запускаем maintenance немедленно, чтобы при перезапуске
# нескольких воркеров одновременно не создавать пиковую нагрузку на все проекты сразу.
_last_maintenance: datetime | None = utcnow() - MAINTENANCE_EVERY * random.uniform(0.0, 0.5)


def last_fire(cron: str, tz: str, now: datetime) -> datetime:
    local = now.astimezone(ZoneInfo(tz))
    return croniter(cron, local).get_prev(datetime).astimezone(timezone.utc)


def next_fire(cron: str, tz: str, now: datetime) -> datetime:
    local = now.astimezone(ZoneInfo(tz))
    return croniter(cron, local).get_next(datetime).astimezone(timezone.utc)


async def fire_schedules(now: datetime) -> int:
    fired = 0
    rows = await db.fetchall("SELECT s.* FROM schedules s JOIN projects p ON p.id = s.project_id WHERE s.enabled AND p.active")
    for s in rows:
        # Слот с заблаговременной подготовкой срабатывает за lead_minutes до своего времени: черновик успевают проверить,
        # а публикация всё равно уйдёт ко времени слота (drafts.scheduled_for).
        horizon = now + timedelta(minutes=s["lead_minutes"])
        try:
            slot = last_fire(s["cron"], s["tz"], horizon)
        except Exception:
            log.warning("bad schedule %s", s["id"])
            continue
        if horizon - slot > GRACE:
            continue
        # UNIQUE (schedule_id, fire_time): даже при двух воркерах запуск произойдёт один раз
        ins = await db.fetchone(
            "INSERT INTO schedule_fires(schedule_id, fire_time, slot_at) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING fire_time",
            (s["id"], slot, slot),
        )
        if ins:
            await jobs.enqueue(
                "generate",
                {"project_id": s["project_id"], "kind": s["kind"], "top_n": s["top_n"], "scheduled": True, "schedule_id": s["id"],
                 "slot_at": slot.isoformat(), "content_kinds": list(s["content_kinds"])},
                dedupe_key=f"schedule:{s['id']}",
            )
            await db.execute("UPDATE schedules SET last_fired_at = now() WHERE id = %s", (s["id"],))
            fired += 1
    return fired


async def poll_sources() -> int:
    due = await db.fetchall(
        "UPDATE sources SET next_poll_at = now() + make_interval(mins => poll_minutes) "
        "WHERE enabled AND type <> 'manual' AND next_poll_at <= now() AND project_id IN (SELECT id FROM projects WHERE active) RETURNING id"
    )
    for s in due:
        await jobs.enqueue("ingest_source", {"source_id": s["id"]}, dedupe_key=f"ingest:{s['id']}")
    return len(due)


async def maintenance() -> None:
    settings = get_settings()
    days = settings.retention_days
    await db.execute("DELETE FROM items WHERE published_at < now() - make_interval(days => %s)", (days,))
    await db.execute(
        "DELETE FROM clusters c WHERE c.state IN ('closed', 'excluded') AND c.last_seen < now() - make_interval(days => %s) "
        "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE c.id = ANY(d.cluster_ids))",
        (days,),
    )
    # У проигнорированных и дублирующих материалов векторы больше не используются — освобождаем память и место в БД.
    await db.execute(
        "UPDATE items SET embedding = NULL, title_embedding = NULL "
        "WHERE status IN ('ignored', 'duplicate') AND (embedding IS NOT NULL OR title_embedding IS NOT NULL)"
    )
    # То же для старых закрытых сюжетов без черновиков, вышедших за пределы окна кластеризации и модели вкуса.
    await db.execute(
        "UPDATE items i SET embedding = NULL, title_embedding = NULL "
        "FROM clusters c JOIN projects p ON p.id = c.project_id "
        "WHERE i.cluster_id = c.id AND (i.embedding IS NOT NULL OR i.title_embedding IS NOT NULL) "
        "AND c.state IN ('closed', 'excluded') "
        "AND c.last_seen < now() - make_interval(hours => CASE WHEN c.mode = 'curated' THEN GREATEST(p.curated_window_hours, 72) ELSE GREATEST(p.window_hours, 72) END) "
        "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE c.id = ANY(d.cluster_ids))"
    )
    await db.execute(
        "UPDATE clusters c SET centroid = NULL "
        "FROM projects p WHERE c.project_id = p.id AND c.centroid IS NOT NULL "
        "AND c.state IN ('closed', 'excluded') "
        "AND c.last_seen < now() - make_interval(hours => CASE WHEN c.mode = 'curated' THEN GREATEST(p.curated_window_hours, 72) ELSE GREATEST(p.window_hours, 72) END) "
        "AND NOT EXISTS (SELECT 1 FROM drafts d WHERE c.id = ANY(d.cluster_ids))"
    )
    await db.execute("DELETE FROM jobs WHERE status IN ('done', 'failed') AND finished_at < now() - interval '7 days'")
    # Память о виденном curated-контенте держим год: дольше старые ссылки поиск почти не возвращает.
    await db.execute("DELETE FROM content_seen WHERE seen_at < now() - interval '365 days'")
    await db.execute("DELETE FROM llm_calls WHERE created_at < now() - interval '30 days'")
    await asyncio.to_thread(
        images.prune_cache,
        settings.image_cache_max_age_days,
        settings.image_cache_max_mb * 1024 * 1024,
    )
    # пересчёт свежести и закрытие устаревших сюжетов, даже если новых материалов нет
    for p in await db.fetchall("SELECT id FROM projects WHERE active"):
        await jobs.enqueue("process_project", {"project_id": p["id"]}, dedupe_key=f"process:{p['id']}")
    # просмотры и реакции своих постов — раз в stats.COLLECT_EVERY на канал
    await stats.schedule_due()


async def tick() -> None:
    global _last_maintenance
    now = utcnow()
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES ('worker_heartbeat', %s, now()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        (Jsonb({"pid": os.getpid()}),),
    )
    await jobs.reclaim_expired()
    await publisher.recover_stale()
    await generate.recover_stuck_generations()
    await poll_sources()
    await fire_schedules(now)
    if _last_maintenance is None or now - _last_maintenance > MAINTENANCE_EVERY:
        _last_maintenance = now
        await maintenance()


async def loop(stop: asyncio.Event) -> None:
    interval = get_settings().tick_seconds
    while not stop.is_set():
        try:
            await tick()
        except Exception:
            log.exception("scheduler tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
