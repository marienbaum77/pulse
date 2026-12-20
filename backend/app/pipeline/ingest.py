"""Сбор материалов: RSS/Atom, коннекторы (YouTube, веб-поиск, сайты, Reddit, Telegram) и ручной импорт; дообогащение текста."""
import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import mktime
from urllib.parse import urlencode

import feedparser
import httpx
import numpy as np
import trafilatura
from psycopg.types.json import Jsonb

from .. import db, events, jobs
from ..images import normalize_image_url, feed_entry_image
from ..netguard import guarded_client
from ..providers import refresh_provider
from ..textutil import item_hash, strip_html, utcnow
from . import connectors, media, primary_links
from .clustering_core import SAME_SOURCE_BONUS, SAME_SOURCE_MIN, unit_vector
from .connectors import google_news

log = logging.getLogger("pulse.ingest")
MAX_ENTRIES = 100
MAX_TEXT = 20000
MIN_RSS_TEXT_CHARS = 800
MIN_ARTICLE_TEXT_CHARS = 600
MAX_ARTICLE_BYTES = 2 * 1024 * 1024
ARTICLE_BATCH_SIZE = 20
ARTICLE_FETCH_CONCURRENCY = 4
# Материалы сюжетов в этих состояниях можно дообогащать; так же условие читает и генерация, чтобы они не расходились.
ENRICHABLE_CLUSTER_STATES = "('open','drafted','published','closed')"
# Источники, чьи материалы дообогащаются: короткая заметка — полным текстом статьи, видео — субтитрами.
# Telegram не входит: пост в канале уже и есть полный текст, а ссылка ведёт обратно в t.me.
ENRICHABLE_SOURCE_TYPES = "('rss','youtube','web_search','site','reddit')"
NEEDS_CONTENT_SQL = (
    f"s.type IN {ENRICHABLE_SOURCE_TYPES} AND i.url <> '' "
    f"AND (char_length(btrim(i.text)) < {MIN_RSS_TEXT_CHARS} OR i.kind = 'video')"
)
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
_READ_MORE = re.compile(r"\b(?:читать\s+(?:далее|дальше|полностью)|read\s+more|continue\s+reading)\b.*$", re.I)
_NEWS_LOCALES = {
    "de": ("DE", "de"),
    "en": ("US", "en"),
    "es": ("ES", "es"),
    "fr": ("FR", "fr"),
    "it": ("IT", "it"),
    "ja": ("JP", "ja"),
    "pt": ("BR", "pt-419"),
    "ru": ("RU", "ru"),
    "uk": ("UA", "uk"),
}


@dataclass(frozen=True)
class InsertStats:
    inserted: int
    updated: int
    updated_cluster_ids: tuple[int, ...]


def google_news_search_url(query: str, language: str) -> str:
    """Google News RSS search endpoint, localized to the project's output language."""
    code = (language or "ru").casefold().split("-", 1)[0]
    country, hl = _NEWS_LOCALES.get(code, ("US", code if len(code) == 2 else "en"))
    params = urlencode({"q": query.strip(), "hl": hl, "gl": country, "ceid": f"{country}:{hl}"})
    return f"https://news.google.com/rss/search?{params}"


def _strip_read_more_teaser(text: str) -> str:
    return _READ_MORE.sub("", text).strip()


async def http_get(url: str, headers: dict) -> httpx.Response:
    """GET с ручной обработкой редиректов: каждый адрес проверяется на SSRF (pin IP)."""
    async with guarded_client(timeout=20, follow_redirects=False, headers=headers) as client:
        for _ in range(4):
            r = await client.get(url)
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                url = str(httpx.URL(url).join(r.headers["location"]))
                continue
            return r
    raise ValueError("Слишком много редиректов")


def entry_time(e) -> datetime:
    for key in ("published_parsed", "updated_parsed"):
        t = e.get(key)
        if t:
            return datetime.fromtimestamp(mktime(t), tz=timezone.utc)
    return utcnow()


def parse_feed(content: bytes) -> list[dict]:
    parsed = feedparser.parse(content)
    out = []
    for e in parsed.entries[:MAX_ENTRIES]:
        title = strip_html(e.get("title", ""))
        if not title:
            continue
        body = ""
        if e.get("content"):
            body = e["content"][0].get("value", "")
        body = body or e.get("summary", "") or e.get("description", "")
        entry = {
            "title": title, "url": e.get("link", ""), "text": _strip_read_more_teaser(strip_html(body))[:MAX_TEXT],
            "published_at": entry_time(e), "image_url": feed_entry_image(e, body),
            "publisher_name": strip_html(e.get("source", {}).get("title", "")) or None,
        }
        links = primary_links.extract_from_html(body, entry["url"])
        if links:
            entry["meta"] = {"links": links}
        out.append(entry)
    return out


async def fetch_feed(url: str, etag: str | None = None, last_modified: str | None = None, parser=parse_feed) -> tuple[list[dict], dict]:
    headers = {"User-Agent": "PulseBot/1.0 (+self-hosted)"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    r = await http_get(url, headers)
    if r.status_code == 304:
        return [], {"etag": etag, "last_modified": last_modified, "not_modified": True}
    r.raise_for_status()
    return parser(r.content), {"etag": r.headers.get("etag"), "last_modified": r.headers.get("last-modified")}


def _extract_article(html: str, url: str, title: str = "") -> tuple[str, str | None, list[dict], dict]:
    extracted = trafilatura.extract(html, url=url, include_comments=False, include_tables=False, favor_precision=True)
    image = None
    try:
        meta = trafilatura.extract_metadata(html, default_url=url)
        image = normalize_image_url(getattr(meta, "image", None), url)
    except Exception:
        pass
    try:
        links = primary_links.extract_from_html(html, url)
    except Exception:
        links = []
    try:
        found = media.analyze(html, url, title)
    except Exception:
        found = {}
    return " ".join((extracted or "").split())[:MAX_TEXT], image, links, found


# Сайт закрыт для ботов (Cloudflare у openai.com отвечает 403 и браузерному User-Agent), гео-блок или лимит запросов.
ARCHIVE_FALLBACK_STATUSES = {401, 403, 429, 451, 503}


async def archived_html(url: str) -> tuple[str, str] | None:
    """Последний снимок страницы в Wayback Machine (archive.org) без панели архива (id_): (html, исходный адрес).
    Адрес — исходный, а не архивный: относительные ссылки и картинки статьи разбираются так же, как на сайте."""
    r = await http_get(f"https://archive.org/wayback/available?{urlencode({'url': url})}", {"User-Agent": "PulseBot/1.0 (+self-hosted)"})
    if r.status_code != 200:
        return None
    closest = ((r.json().get("archived_snapshots") or {}).get("closest") or {})
    if not closest.get("available") or str(closest.get("status")) != "200" or not closest.get("timestamp"):
        return None
    page = await fetch_html(f"https://web.archive.org/web/{closest['timestamp']}id_/{url}")
    return (page[0], url) if page else None


async def fetch_html_or_archive(url: str) -> tuple[str, str] | None:
    """fetch_html, а если сайт не отдаёт страницу ботам — её снимок из Wayback Machine. Свежую статью архив мог ещё
    не сохранить: тогда ошибка сайта остаётся, и дозагрузка повторится через сутки, как при любом сбое."""
    try:
        return await fetch_html(url)
    except httpx.HTTPStatusError as e:
        if e.response.status_code not in ARCHIVE_FALLBACK_STATUSES:
            raise
        try:
            archived = await archived_html(url)
        except Exception as archive_error:
            log.info("archive fallback for %s failed: %s", url, archive_error)
            archived = None
        if archived is None:
            raise
        log.info("article %s blocked (HTTP %s), using Wayback Machine snapshot", url, e.response.status_code)
        return archived


async def fetch_article(url: str, title: str = "") -> tuple[str, str | None, list[dict], dict]:
    """Скачивает статью и возвращает (текст, og:image, первичные ссылки, медиа: первоисточник, картинки и видео из текста)."""
    page = await fetch_html_or_archive(url)
    if page is None:
        return "", None, [], {}
    html, final_url = page
    return await asyncio.to_thread(_extract_article, html, final_url, title)


async def fetch_html(url: str) -> tuple[str, str] | None:
    """Скачивает ограниченный HTML-документ с проверкой SSRF на каждом редиректе; возвращает (html, итоговый адрес) или None, если это не HTML."""
    headers = {"User-Agent": "PulseBot/1.0 (+self-hosted)", "Accept": "text/html,application/xhtml+xml"}
    current_url = url
    timeout = httpx.Timeout(12.0, connect=5.0)
    async with guarded_client(timeout=timeout, follow_redirects=False, headers=headers) as client:
        for _ in range(4):
            async with client.stream("GET", current_url) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        return None
                    current_url = str(httpx.URL(current_url).join(location))
                    continue
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").lower()
                if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
                    return None
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > MAX_ARTICLE_BYTES:
                    raise ValueError("Страница статьи превышает лимит 2 МБ")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_ARTICLE_BYTES:
                        raise ValueError("Страница статьи превышает лимит 2 МБ")
                    chunks.append(chunk)
                html = b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
            return html, current_url
    raise ValueError("Слишком много редиректов при загрузке статьи")


async def _claim_short_articles(source_id: int, include_clustered: bool = False) -> list[dict]:
    async with db.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(
                "WITH candidates AS ("
                "SELECT i.id FROM items i JOIN sources s ON s.id = i.source_id "
                f"WHERE i.source_id = %s AND {NEEDS_CONTENT_SQL} AND i.status IN ('new','clustered') "
                f"AND (i.status = 'new' OR (%s AND EXISTS (SELECT 1 FROM clusters c WHERE c.id = i.cluster_id AND c.state IN {ENRICHABLE_CLUSTER_STATES}))) "
                "AND (i.article_content_status = 'pending' OR "
                "(i.article_content_status = 'failed' AND i.article_content_started_at < now() - interval '1 day') OR "
                "(i.article_content_status = 'running' AND i.article_content_started_at < now() - interval '10 minutes')) "
                "ORDER BY i.published_at DESC, i.id LIMIT %s FOR UPDATE OF i SKIP LOCKED) "
                "UPDATE items i SET article_content_status = 'running', article_content_started_at = now() "
                "FROM candidates c WHERE i.id = c.id RETURNING i.id, i.title, i.url, i.text, i.status, i.cluster_id, i.image_url, i.kind",
                (source_id, include_clustered, ARTICLE_BATCH_SIZE),
            )
            return await cur.fetchall()


async def _enrich_video(item: dict, result: dict, language: str) -> dict:
    """Текст видео — субтитры; описание (часто это ссылки и реклама) остаётся хвостом для контекста."""
    vid = connectors.youtube.video_id(item["url"])
    try:
        captions = await connectors.youtube.transcript(vid, language) if vid else ""
    except Exception as e:
        log.info("transcript fetch failed for item %s: %s", item["id"], e)
        result["error"] = f"{type(e).__name__}: {e}"
        return result
    if len(captions) >= MIN_ARTICLE_TEXT_CHARS:
        description = item["text"].strip()
        result["article"] = (f"{captions}\n\n{description[:1500]}" if description else captions)[:MAX_TEXT]
    return result


async def _enrich_article(item: dict, semaphore: asyncio.Semaphore, language: str = "ru") -> dict:
    result = {"id": item["id"], "title": item["title"], "status": item["status"], "cluster_id": item["cluster_id"], "article": None, "image": None,
              "links": [], "media": None, "error": None, "url": None}
    if item.get("kind") == "video":
        async with semaphore:
            return await _enrich_video(item, result, language)
    async with semaphore:
        url = item["url"]
        try:
            if google_news.article_id(url):
                # Ссылка Google News ведёт на заглушку: сначала узнаём адрес самой статьи, его же сохраняем в материал.
                url = result["url"] = await google_news.resolve(url)
                if not url:
                    result["error"] = "Google News не отдал адрес статьи"
                    return result
            article, image, links, found = await fetch_article(url, item["title"])
        except Exception as e:
            log.info("article fetch failed for item %s: %s", item["id"], e)
            result["error"] = f"{type(e).__name__}: {e}"
            return result
    result["image"] = None if item.get("image_url") else image
    result["links"] = links
    result["media"] = found
    if len(article) < MIN_ARTICLE_TEXT_CHARS or len(article) <= len(item["text"].strip()):
        return result
    excerpt = _strip_read_more_teaser(item["text"].strip())
    body = article if not excerpt or excerpt.casefold() in article.casefold() else "\n\n".join((excerpt, article))
    result["article"] = body[:MAX_TEXT]
    return result


@jobs.handler("enrich_articles")
async def enrich_articles(payload: dict) -> None:
    source_id = int(payload["source_id"])
    project_id = int(payload["project_id"])
    include_clustered = bool(payload.get("include_clustered"))
    if include_clustered:
        async with db.advisory_lock(db.AdvisoryLock.PROJECT_PIPELINE, project_id) as got:
            if not got:
                raise jobs.Retry(5)
            await _run_article_enrichment(source_id, project_id, include_clustered)
    else:
        await _run_article_enrichment(source_id, project_id, include_clustered)


async def _run_article_enrichment(source_id: int, project_id: int, include_clustered: bool) -> None:
    rows = await _claim_short_articles(source_id, include_clustered)
    semaphore = asyncio.Semaphore(ARTICLE_FETCH_CONCURRENCY)
    project = await db.fetchone("SELECT language, sim_threshold FROM projects WHERE id = %s", (project_id,))
    language = project["language"] if project else "ru"
    sim_threshold = float(project["sim_threshold"]) if project and project.get("sim_threshold") is not None else 0.72
    results = await asyncio.gather(*(_enrich_article(row, semaphore, language) for row in rows))
    clustered_articles = [(index, r["title"], r["article"]) for index, r in enumerate(results) if r["status"] == "clustered" and r["article"]]
    embeddings: dict[int, np.ndarray] = {}
    strict_guards = False
    if clustered_articles:
        provider = await refresh_provider()
        strict_guards = getattr(provider, "name", "stub") != "stub"
        try:
            vectors = await provider.embed([f"{title}. {article[:250]}" for _, title, article in clustered_articles], project_id=project_id)
            embeddings = {result_index: vector for (result_index, _, _), vector in zip(clustered_articles, vectors)}
        except Exception as e:
            log.warning("failed to embed fetched article batch for source %s: %s", source_id, e)
    affected_clusters: set[int] = set()
    enriched_clustered_ids: set[int] = set()
    for result_index, r in enumerate(results):
        item_id, status, cluster_id, article, error = r["id"], r["status"], r["cluster_id"], r["article"], r["error"]
        if r["url"]:
            # Адрес статьи вместо ссылки Google News: по нему пост ссылается на источник. url_hash остаётся прежним —
            # повтор той же записи в ленте по-прежнему узнаётся.
            await db.execute("UPDATE items SET url = %s WHERE id = %s", (r["url"], item_id))
        if r["image"]:
            await db.execute("UPDATE items SET image_url = COALESCE(image_url, %s) WHERE id = %s", (r["image"], item_id))
        if r["links"]:
            # Ссылки со страницы статьи полнее, чем из анонса в ленте: заменяют их, но адрес самого материала остаётся первым.
            row = await db.fetchone("SELECT url FROM items WHERE id = %s", (item_id,))
            await db.execute(
                "UPDATE items SET meta = meta || jsonb_build_object('links', %s::jsonb) WHERE id = %s",
                (Jsonb(primary_links.merge(row["url"] if row else "", r["links"])), item_id),
            )
        if r["media"] is not None:
            # Первоисточник и картинки статьи нужны при подготовке поста: страницу второй раз не скачиваем.
            await db.execute("UPDATE items SET meta = meta || jsonb_build_object('media', %s::jsonb) WHERE id = %s", (Jsonb(r["media"]), item_id))
        if article:
            embedding = embeddings.get(result_index)
            if status == "clustered" and embedding is None:
                await db.execute(
                    "UPDATE items SET article_content_status = 'failed', article_content_started_at = now() WHERE id = %s",
                    (item_id,),
                )
                continue
            await db.execute(
                "UPDATE items SET text = %s, embedding = COALESCE(%s, embedding), article_content_status = 'done', article_content_started_at = now() "
                "WHERE id = %s AND status = %s",
                (article, embedding, item_id, status),
            )
            if status == "clustered" and cluster_id is not None:
                affected_clusters.add(int(cluster_id))
                enriched_clustered_ids.add(int(item_id))
        else:
            await db.execute("UPDATE items SET article_content_status = 'failed', article_content_started_at = now() WHERE id = %s", (item_id,))
        if error:
            log.info("article extraction skipped for item %s: %s", item_id, error)

    def _item_source_key(m: dict) -> str | None:
        name = (m.get("publisher_name") or "").strip() or (m.get("source_name") or "").strip()
        if name:
            return name.casefold()
        if m.get("source_id") is not None:
            return f"src:{int(m['source_id'])}"
        return None

    for cluster_id in affected_clusters:
        members = await db.fetchall(
            "SELECT i.id, i.embedding, i.source_id, i.publisher_name, s.name AS source_name "
            "FROM items i LEFT JOIN sources s ON s.id = i.source_id "
            "WHERE i.cluster_id = %s AND i.status = 'clustered' AND i.embedding IS NOT NULL "
            "ORDER BY i.published_at ASC, i.id ASC",
            (cluster_id,),
        )
        detached = False
        if len(members) > 1:
            kept = list(members)
            for m in members:
                if int(m["id"]) not in enriched_clustered_ids or len(kept) <= 1:
                    continue
                others = [o for o in kept if int(o["id"]) != int(m["id"])]
                other_centroid = unit_vector(np.mean([unit_vector(o["embedding"]) for o in others], axis=0))
                sim = float(unit_vector(m["embedding"]) @ other_centroid)
                sk = _item_source_key(m)
                same_src = bool(sk and any(_item_source_key(o) == sk for o in others))
                too_far = sim < sim_threshold - 0.05
                same_src_drift = strict_guards and same_src and sim < max(sim_threshold + SAME_SOURCE_BONUS, SAME_SOURCE_MIN)
                if too_far or same_src_drift:
                    await db.execute("UPDATE items SET status = 'embedded', cluster_id = NULL WHERE id = %s", (m["id"],))
                    kept = others
                    detached = True
            members = kept
        if members:
            centroid = np.mean([unit_vector(row["embedding"]) for row in members], axis=0)
            await db.execute("UPDATE clusters SET centroid = %s WHERE id = %s", (centroid, cluster_id))
            if detached:
                await db.execute(
                    "UPDATE clusters c SET item_count = s.n, source_count = GREATEST(s.sc, 1), first_seen = s.f, last_seen = s.l, "
                    "title = COALESCE((SELECT i.title FROM items i WHERE i.cluster_id = c.id AND i.status = 'clustered' "
                    "ORDER BY i.embedding <=> c.centroid LIMIT 1), c.title) "
                    "FROM (SELECT i.cluster_id, count(*) AS n, "
                    "count(DISTINCT COALESCE(NULLIF(i.publisher_name, ''), s.name, 'Источник')) AS sc, "
                    "min(i.published_at) AS f, max(i.published_at) AS l "
                    "FROM items i LEFT JOIN sources s ON s.id = i.source_id "
                    "WHERE i.cluster_id = %s AND i.status IN ('clustered', 'duplicate') GROUP BY i.cluster_id) s "
                    "WHERE c.id = s.cluster_id",
                    (cluster_id,),
                )

    status_filter = "i.status = 'new'" if not include_clustered else f"i.status IN ('new','clustered') AND (i.status = 'new' OR EXISTS (SELECT 1 FROM clusters c WHERE c.id = i.cluster_id AND c.state IN {ENRICHABLE_CLUSTER_STATES}))"
    pending = await db.fetchone(
        f"SELECT 1 FROM items i JOIN sources s ON s.id = i.source_id WHERE i.source_id = %s AND {status_filter} AND {NEEDS_CONTENT_SQL} "
        "AND (i.article_content_status = 'pending' OR "
        "(i.article_content_status = 'failed' AND i.article_content_started_at < now() - interval '1 day') OR "
        "(i.article_content_status = 'running' AND i.article_content_started_at < now() - interval '10 minutes')) LIMIT 1",
        (source_id,),
    )
    if pending:
        dedupe = f"article-backfill:{project_id}:{source_id}" if include_clustered else f"enrich:{project_id}:{source_id}"
        await jobs.enqueue(
            "enrich_articles",
            {"source_id": source_id, "project_id": project_id, "include_clustered": include_clustered},
            dedupe_key=dedupe,
        )
    # Пересчёт сюжетов нужен, только если что-то реально обогатилось; пустой проход не должен запускать полный пересчёт.
    if rows or not include_clustered:
        await jobs.enqueue("process_project", {"project_id": project_id}, dedupe_key=f"process:{project_id}")


async def insert_items(project_id: int, source_id: int | None, items: list[dict], window_hours: int | None = None, mode: str = "news") -> InsertStats:
    """Вставляет материалы; дубликаты обогащают метаданные, не считаясь новыми.
    В curated-режиме окно по дате не применяется: временем материала считается момент, когда его нашли
    (исходная дата — в meta.published_original), а однажды виденная ссылка повторно не добавляется,
    даже если материал уже удалён по сроку хранения."""
    floor = utcnow() - timedelta(hours=window_hours) if window_hours and mode == "news" else None
    now = utcnow()
    inserted = 0
    updated = 0
    updated_cluster_ids: set[int] = set()
    async with db.pool.connection() as conn:
        for it in items:
            if floor and it["published_at"] < floor:
                continue
            url = it.get("url", "")
            vid = connectors.youtube.video_id(url)
            if vid:
                url = connectors.youtube.watch_url(vid)  # youtu.be/ID и watch?v=ID — одно видео, хеш должен совпасть
            kind = it.get("kind") or ("video" if vid else "article")
            meta = dict(it.get("meta") or {})
            links = primary_links.merge(url, meta.get("links") or [])
            if links:
                meta["links"] = links
            published_at = it["published_at"]
            h = item_hash(url, it["title"], it.get("text", ""))
            if mode == "curated":
                meta.setdefault("published_original", published_at.isoformat())
                published_at = now
                cur = await conn.execute(
                    "INSERT INTO content_seen(project_id, url_hash) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING 1", (project_id, h)
                )
                if await cur.fetchone() is None:
                    cur = await conn.execute("SELECT 1 FROM items WHERE project_id = %s AND url_hash = %s", (project_id, h))
                    if await cur.fetchone() is None:
                        continue  # уже встречался и удалён по сроку хранения: не возвращаем его как новый кандидат
            cur = await conn.execute(
                "INSERT INTO items(project_id, source_id, url, url_hash, title, text, published_at, image_url, publisher_name, kind, mode, meta) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (project_id, url_hash) DO UPDATE SET "
                "source_id = COALESCE(items.source_id, EXCLUDED.source_id), "
                "image_url = COALESCE(items.image_url, EXCLUDED.image_url), "
                "publisher_name = COALESCE(items.publisher_name, EXCLUDED.publisher_name) "
                "WHERE (items.source_id IS NULL AND EXCLUDED.source_id IS NOT NULL) "
                "OR (items.image_url IS NULL AND EXCLUDED.image_url IS NOT NULL) "
                "OR (items.publisher_name IS NULL AND EXCLUDED.publisher_name IS NOT NULL) "
                "RETURNING (xmax = 0) AS created, cluster_id",
                (project_id, source_id, url, h, it["title"][:500], it.get("text", "")[:MAX_TEXT],
                 published_at, normalize_image_url(it.get("image_url")), it.get("publisher_name"), kind, mode, Jsonb(meta)),
            )
            row = await cur.fetchone()
            if row and row["created"]:
                inserted += 1
            elif row:
                updated += 1
                if row["cluster_id"] is not None:
                    updated_cluster_ids.add(int(row["cluster_id"]))
    if updated_cluster_ids:
        await db.execute(
            "UPDATE clusters c SET item_count = a.n, source_count = GREATEST(a.sc, 1), first_seen = a.f, last_seen = a.l "
            "FROM (SELECT i.cluster_id, count(*) AS n, "
            "count(DISTINCT COALESCE(NULLIF(i.publisher_name, ''), s.name, 'Источник')) AS sc, "
            "min(i.published_at) AS f, max(i.published_at) AS l FROM items i "
            "LEFT JOIN sources s ON s.id = i.source_id "
            "WHERE i.cluster_id = ANY(%s) AND i.status IN ('clustered', 'duplicate') GROUP BY i.cluster_id) a "
            "WHERE c.id = a.cluster_id",
            (list(updated_cluster_ids),),
        )
    return InsertStats(inserted, updated, tuple(updated_cluster_ids))


@jobs.handler("ingest_source")
async def ingest_source(payload: dict) -> None:
    src = await db.fetchone(
        "SELECT s.*, p.window_hours, p.language, p.content_profile FROM sources s JOIN projects p ON p.id = s.project_id WHERE s.id = %s",
        (payload["source_id"],),
    )
    if not src or not src["enabled"] or src["type"] not in connectors.FETCHERS:
        return
    try:
        entries, meta = await connectors.fetch(src)
    except Exception as e:
        await db.execute("UPDATE sources SET last_fetched_at = now(), last_error = %s WHERE id = %s", (str(e)[:500], src["id"]))
        await events.notify("source", source_id=src["id"], ok=False)
        raise
    mode = connectors.item_mode(src["content_profile"], src["type"], src["config"])
    stats = await insert_items(src["project_id"], src["id"], entries, src["window_hours"], mode)
    inserted = stats.inserted
    await db.execute(
        "UPDATE sources SET last_fetched_at = now(), last_ok_at = now(), last_error = NULL, etag = %s, last_modified = %s, "
        "last_entry_count = CASE WHEN %s THEN last_entry_count ELSE %s END, "
        "last_new_count = CASE WHEN %s THEN last_new_count ELSE %s END WHERE id = %s",
        (meta.get("etag"), meta.get("last_modified"), meta.get("not_modified", False), len(entries),
         meta.get("not_modified", False), inserted, src["id"]),
    )
    log.info("source %s: %d entries, %d new, %d existing items updated", src["id"], len(entries), inserted, stats.updated)
    await events.notify("source", source_id=src["id"], ok=True, new_items=inserted, updated_items=stats.updated)
    if inserted or stats.updated:
        await jobs.enqueue("process_project", {"project_id": src["project_id"]}, dedupe_key=f"process:{src['project_id']}")


async def import_manual(project_id: int, items: list[dict]) -> int:
    """Ручной импорт (API, seed, датасеты): item = {title, text, url, source, authority, published_at | hours_ago}."""
    now = utcnow()
    per_source: dict[str, list[dict]] = {}
    authority: dict[str, float] = {}
    for it in items:
        name = it.get("source") or "Импорт"
        authority.setdefault(name, it.get("authority") if it.get("authority") is not None else 0.5)
        ts = it.get("published_at") or (now - timedelta(hours=it.get("hours_ago") or 0))
        per_source.setdefault(name, []).append({"title": it["title"], "text": it.get("text", ""), "url": it.get("url", ""), "published_at": ts, "image_url": it.get("image_url")})
    inserted = 0
    updated = False
    project = await db.fetchone("SELECT content_profile FROM projects WHERE id = %s", (project_id,))
    mode = connectors.item_mode(project["content_profile"] if project else "news", "manual", {})
    for name, batch in per_source.items():
        row = await db.fetchone("SELECT id FROM sources WHERE project_id = %s AND type = 'manual' AND name = %s", (project_id, name))
        if not row:
            row = await db.fetchone(
                "INSERT INTO sources(project_id, type, name, authority, enabled) VALUES (%s, 'manual', %s, %s, false) RETURNING id",
                (project_id, name, authority[name]),
            )
        stats = await insert_items(project_id, row["id"], batch, mode=mode)
        inserted += stats.inserted
        updated = updated or bool(stats.updated)
    if inserted or updated:
        await jobs.enqueue("process_project", {"project_id": project_id}, dedupe_key=f"process:{project_id}")
    return inserted
