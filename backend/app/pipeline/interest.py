"""Оценка интересности сюжета языковой или гибридной редакционной моделью, с кешем в clusters."""
from collections.abc import Sequence
from datetime import datetime
import json
import logging
import re

import numpy as np

from .. import db
from ..config import get_settings
from ..providers import LLMUnavailable
from ..textutil import split_sentences, utcnow

log = logging.getLogger("pulse.interest")
MAX_RATINGS_PER_RUN = 12  # новых оценок за проход: каждая — вызов модели, остальные ждут следующего прохода
RERATE_GROWTH = 1.5
HYBRID_MODEL_TAG = "hybrid:v1"
RANK_WINDOW_HOURS = 72
RANK_WINDOW_LIMIT = 100
RANK_WINDOW_MIN = 20
FEW_SHOT_MIN_PER_CLASS = 10
FEW_SHOT_TOP_K = 3


def mode_for(project: dict | None = None) -> str:
    proj_mode = (project or {}).get("interest_mode")
    if proj_mode in {"hybrid", "local", "llm"}:
        return str(proj_mode)
    cfg_mode = get_settings().interest_mode
    if cfg_mode in {"hybrid", "local", "llm"}:
        return str(cfg_mode)
    return "local"


def local_enabled(project: dict | None = None) -> bool:
    return mode_for(project) == "local"


def hybrid_enabled(project: dict | None = None) -> bool:
    return mode_for(project) == "hybrid"


def interest_model_tag(project: dict | None = None) -> str:
    return HYBRID_MODEL_TAG if hybrid_enabled(project) else "llm"


def enabled(provider, project: dict | None = None) -> bool:
    return local_enabled(project) or bool(getattr(provider, "supports_chat", False))


def _has_valid_roc_ci(state: dict) -> bool:
    if state.get("stage") != "trained":
        return False
    cv = (state.get("metrics") or {}).get("cv") or state.get("cv") or {}
    ci = cv.get("roc_auc_ci") or (cv.get("ci95") or {}).get("roc_auc")
    return bool(isinstance(ci, (list, tuple)) and len(ci) == 2 and float(ci[0]) > 0.5)


def thresholds_allowed(project: dict | None = None) -> bool:
    obj = project or {}
    if "editorial_model_state" not in obj and "stage" in obj:
        state = obj
        mode = obj.get("interest_mode") if obj.get("interest_mode") in {"hybrid", "local", "llm"} else "hybrid"
    else:
        state = obj.get("editorial_model_state") or {}
        mode = mode_for(obj)
    if mode == "local":
        if state.get("stage") == "AB" and state.get("t8") is not None:
            return True
        return _has_valid_roc_ci(state)
    if mode == "hybrid":
        return _has_valid_roc_ci(state)
    return True


def compute_rank_score(raw_score: float, window_scores: Sequence[float]) -> float:
    """Переводит сырую оценку LLM в ранговый перцентиль (0..10) по скользящему окну проекта.
    При окне < 20 возвращает исходную оценку; при сырой оценке < 5 ранг не превышает 5."""
    raw = max(0.0, min(10.0, float(raw_score)))
    clean = [float(x) for x in window_scores if x is not None and not np.isnan(float(x))]
    if len(clean) < RANK_WINDOW_MIN:
        return raw
    arr = np.asarray(clean, dtype=float)
    less = float(np.sum(arr < raw - 1e-9))
    equal = float(np.sum(np.abs(arr - raw) <= 1e-9))
    if equal >= 1.0 and len(arr) > 1:
        pct = (less + 0.5 * (equal - 1.0)) / float(len(arr) - 1)
    else:
        pct = (less + 0.5 * equal) / float(len(arr))
    rank = round(max(0.0, min(10.0, 10.0 * pct)), 4)
    if raw < 5.0:
        rank = min(rank, 5.0)
    return rank


async def fetch_rank_window(
    project_id: int,
    model_tag: str,
    hours: int = RANK_WINDOW_HOURS,
    limit: int = RANK_WINDOW_LIMIT,
) -> list[float]:
    """Возвращает оценки последних 50–100 сюжетов проекта за 48–72 ч одной и той же версии interest_model."""
    rows = await db.fetchall(
        "SELECT interest FROM clusters "
        "WHERE project_id = %s AND interest IS NOT NULL AND COALESCE(interest_model, 'llm') = %s "
        "AND COALESCE(last_seen, first_seen) >= now() - make_interval(hours => %s) "
        "ORDER BY COALESCE(last_seen, first_seen) DESC, id DESC LIMIT %s",
        (project_id, model_tag, hours, limit),
    )
    return [float(r["interest"]) for r in rows if r["interest"] is not None]


def _extract_quoted_titles(hint_text: str) -> set[str]:
    if not hint_text:
        return set()
    return {m.strip().casefold() for m in re.findall(r"«([^»]+)»", hint_text) if m.strip()}


async def editorial_few_shot(
    project_id: int,
    cluster_id: int,
    candidate_title: str,
    candidate_time: datetime | None = None,
    provider=None,
    exclude_titles: set[str] | None = None,
) -> str:
    """Подбирает до 3 ближайших одобренных и 3 отклонённых решений редактора (pgvector, <= времени сюжета).
    Включается только при >= 10 примерах каждого класса и не дублирует подсказку audience_hint."""
    cutoff = candidate_time or utcnow()
    counts = await db.fetchall(
        "SELECT label, count(*) AS n FROM editorial_examples "
        "WHERE project_id = %s AND source_kind IN ('editor_approved', 'editor_rejected') "
        "AND COALESCE(meta->>'manual_label', '') <> 'true' "
        "AND COALESCE(meta->>'excluded', '') <> 'true' "
        "AND COALESCE(meta->>'vector_source', 'title') = 'title' "
        "AND hook_embedding IS NOT NULL "
        "AND (cluster_id IS NULL OR cluster_id <> %s) "
        "AND COALESCE(NULLIF(meta->>'decided_at', '')::timestamptz, created_at) <= %s "
        "GROUP BY label",
        (project_id, cluster_id, cutoff),
    )
    by_label = {int(r["label"]): int(r["n"]) for r in counts}
    if by_label.get(1, 0) < FEW_SHOT_MIN_PER_CLASS or by_label.get(0, 0) < FEW_SHOT_MIN_PER_CLASS:
        return ""

    emb_row = await db.fetchone(
        "SELECT i.title_embedding AS vec FROM items i "
        "WHERE i.cluster_id = %s AND i.title_embedding IS NOT NULL "
        "ORDER BY i.published_at ASC NULLS LAST, i.id ASC LIMIT 1",
        (cluster_id,),
    )
    vec = emb_row["vec"] if emb_row and emb_row["vec"] is not None else None
    if vec is None and provider is not None and hasattr(provider, "embed") and candidate_title.strip():
        try:
            embedded = await provider.embed([candidate_title.strip()], project_id=project_id)
            if embedded is not None and len(embedded):
                vec = np.asarray(embedded[0], dtype=np.float32)
        except Exception:
            vec = None

    if vec is not None:
        dim_row = await db.fetchone(
            "SELECT vector_dims(hook_embedding) AS d FROM editorial_examples "
            "WHERE project_id = %s AND hook_embedding IS NOT NULL LIMIT 1",
            (project_id,),
        )
        if not dim_row or int(dim_row["d"]) != int(np.asarray(vec).shape[0]):
            vec = None

    blocked = set(exclude_titles or set())
    if candidate_title.strip():
        blocked.add(candidate_title.strip().casefold())

    picked: dict[int, list[str]] = {1: [], 0: []}
    for label in (1, 0):
        if vec is not None:
            rows = await db.fetchall(
                "SELECT hook_text FROM editorial_examples "
                "WHERE project_id = %s AND label = %s AND source_kind IN ('editor_approved', 'editor_rejected') "
                "AND COALESCE(meta->>'manual_label', '') <> 'true' "
                "AND COALESCE(meta->>'excluded', '') <> 'true' "
                "AND COALESCE(meta->>'vector_source', 'title') = 'title' "
                "AND hook_embedding IS NOT NULL "
                "AND (cluster_id IS NULL OR cluster_id <> %s) "
                "AND COALESCE(NULLIF(meta->>'decided_at', '')::timestamptz, created_at) <= %s "
                "ORDER BY hook_embedding <=> %s ASC, id DESC LIMIT %s",
                (project_id, label, cluster_id, cutoff, vec, FEW_SHOT_TOP_K * 4),
            )
        else:
            rows = await db.fetchall(
                "SELECT hook_text FROM editorial_examples "
                "WHERE project_id = %s AND label = %s AND source_kind IN ('editor_approved', 'editor_rejected') "
                "AND COALESCE(meta->>'manual_label', '') <> 'true' "
                "AND COALESCE(meta->>'excluded', '') <> 'true' "
                "AND COALESCE(meta->>'vector_source', 'title') = 'title' "
                "AND hook_embedding IS NOT NULL "
                "AND (cluster_id IS NULL OR cluster_id <> %s) "
                "AND COALESCE(NULLIF(meta->>'decided_at', '')::timestamptz, created_at) <= %s "
                "ORDER BY COALESCE(NULLIF(meta->>'decided_at', '')::timestamptz, created_at) DESC, id DESC LIMIT %s",
                (project_id, label, cluster_id, cutoff, FEW_SHOT_TOP_K * 4),
            )
        for r in rows:
            title = str(r["hook_text"] or "").strip()
            key = title.casefold()
            if not title or key in blocked:
                continue
            blocked.add(key)
            picked[label].append(title)
            if len(picked[label]) >= FEW_SHOT_TOP_K:
                break

    if not picked[1] or not picked[0]:
        return ""
    pos_str = "; ".join(f"«{t}»" for t in picked[1])
    neg_str = "; ".join(f"«{t}»" for t in picked[0])
    return (
        "Примеры решений редактора канала по похожим сюжетам:\n"
        f"- Одобрены к публикации: {pos_str}.\n"
        f"- Отклонены редактором: {neg_str}."
    )


SYSTEM = """Ты — главный редактор новостного канала. Тематика: {topic}. Оцени, насколько сюжет интересен и полезен этой аудитории, по шкале от 0 до 10.
{criteria}
{self_promo}
Ответь ТОЛЬКО JSON без пояснений вокруг: {{"score": число от 0 до 10, "reason": "одно короткое предложение"}}"""
CRITERIA = """Высокие оценки: важные события, новые факты и цифры, последствия для читателя, громкие релизы и инциденты.
Низкие оценки: мелкие обновления, реклама и анонсы без новизны, самопродвижение, слухи, повторы известного, тема вне интересов канала."""
CURATED_SYSTEM = """Ты — главный редактор тематического канала. Тематика: {topic}. Оцени, насколько этот материал (статья, видео или пост) ценен для аудитории канала, по шкале от 0 до 10.
{criteria}
{self_promo}{video_ads}
Ответь ТОЛЬКО JSON без пояснений вокруг: {{"score": число от 0 до 10, "reason": "одно короткое предложение"}}"""
CURATED_CRITERIA = """Высокие оценки: полезные разборы и руководства, глубокие обзоры, оригинальные идеи и опыт, качественные видео точно по теме канала.
Низкие оценки: реклама и продающие тексты, самопродвижение, кликбейт, поверхностные заметки без содержания, тема вне интересов канала."""
# Действует и при своих критериях канала: «инструмент, который можно попробовать» иначе пропускает анонс автором своего продукта.
SELF_PROMO = """Самопродвижение — автор или компания представляет собственный продукт, репозиторий, сервис, курс или канал. Такой материал оценивай не выше 4, \
если в нём нет независимых фактов: цифр, сравнения с аналогами, отзывов пользователей. Слова «ИИ», «агент», «инструмент» в заголовке сами по себе не делают материал интересным."""
# Только для видео: в расшифровках вставки рекламы — норма. В статье и посте реклама оценку снижает.
VIDEO_ADS = """
Рекламные вставки, промокоды и призывы подписаться в расшифровке видео — обычное дело: не снижай за них оценку, оценивай основное содержание. \
Видео, которое целиком реклама или самопродвижение, оценивай низко."""


def criteria_for(project: dict, curated: bool) -> str:
    """Критерии канала из настроек проекта заменяют стандартные; материал вне темы оценивается низко в любом случае."""
    own = (project.get("interest_criteria") or "").strip()
    if not own:
        return CURATED_CRITERIA if curated else CRITERIA
    return f"Критерии этого канала (важнее любых общих представлений о «важных новостях»):\n{own}\nМатериал вне темы канала — низкая оценка."
KIND_LABELS = {"video": "видео", "post": "пост", "article": "статья"}


def parse_rating(raw: str) -> tuple[float, str] | None:
    match = re.search(r"\{.*\}", raw or "", re.S)
    if match:
        try:
            data = json.loads(match.group(0))
            score = float(data["score"])
            return max(0.0, min(10.0, score)), str(data.get("reason") or "").strip()[:200]
        except (ValueError, KeyError, TypeError):
            pass
    number = re.search(r"(?<![\d.])(10|\d)(?:[.,]\d)?(?![\d])", raw or "")
    return (float(number.group(1)), "") if number else None


def rating_prompt(project: dict, row: dict, items: list[dict], few_shot: str = "") -> tuple[str, str]:
    """Системный промпт и текст запроса оценки: row — сюжет (title, item_count, mode), items — его материалы."""
    if row["mode"] == "curated":
        # У одиночного материала охвата нет — модель судит по содержанию, поэтому текста даём больше.
        lines = [
            f"- {KIND_LABELS.get(i['kind'], 'материал')}, {i['source'] or 'Источник'}: {i['title']}. {' '.join(split_sentences(i['text'])[:6])[:900]}"
            for i in items
        ]
        system = CURATED_SYSTEM.format(
            topic=project["topic"] or "без ограничений", criteria=criteria_for(project, True), self_promo=SELF_PROMO,
            video_ads=VIDEO_ADS if any(i["kind"] == "video" for i in items) else "",
        )
        if few_shot:
            system = f"{system}\n{few_shot}"
        return system, f"Материал: {row['title']}\n" + "\n".join(lines)
    lines = [f"- {i['source'] or 'Источник'}: {i['title']}. {' '.join(split_sentences(i['text'])[:2])[:300]}" for i in items]
    system = SYSTEM.format(topic=project["topic"] or "новости", criteria=criteria_for(project, False), self_promo=SELF_PROMO)
    if few_shot:
        system = f"{system}\n{few_shot}"
    return system, f"Сюжет: {row['title']}\nМатериалов: {row['item_count']}\n" + "\n".join(lines)


async def rate_cluster(project: dict, provider, cluster_id: int) -> float | None:
    """Возвращает сырую оценку 0-10 или None, если модель недоступна; кеш обновляется, только если сюжет вырос."""
    row = await db.fetchone(
        "SELECT title, item_count, interest, interest_items, interest_model, mode, first_seen, last_seen FROM clusters WHERE id = %s",
        (cluster_id,),
    )
    if not row:
        return None
    model_tag = interest_model_tag(project)
    if ((row["interest_model"] or "llm") == model_tag and row["interest"] is not None
            and row["item_count"] < (row["interest_items"] or 0) * RERATE_GROWTH):
        return float(row["interest"])
    if not getattr(provider, "supports_chat", False):
        return None
    items = await db.fetchall(
        "SELECT i.title, i.text, i.kind, s.name AS source FROM items i LEFT JOIN sources s ON s.id = i.source_id "
        "WHERE i.cluster_id = %s AND i.status = 'clustered' ORDER BY i.published_at DESC LIMIT 4",
        (cluster_id,),
    )
    from .stats import audience_hint  # stats тянет коннекторы и ingest: импорт здесь не создаёт цикла при загрузке

    # Какие посты канала зашли аудитории: те же вызовы модели, только на пару строк длиннее.
    hint = await audience_hint(project["id"])
    few_shot = ""
    if hybrid_enabled(project):
        candidate_time = row.get("last_seen") or row.get("first_seen") or utcnow()
        few_shot = await editorial_few_shot(
            project["id"],
            cluster_id,
            row["title"],
            candidate_time=candidate_time,
            provider=provider,
            exclude_titles=_extract_quoted_titles(hint),
        )
    system, prompt = rating_prompt(project, row, items, few_shot=few_shot)
    if hint:
        system = f"{system}\n{hint}"
    try:
        raw = await provider.chat(system, prompt, max_tokens=80, temperature=0.1, project_id=project["id"])
    except LLMUnavailable as e:
        log.info("interest rating skipped for cluster %s: %s", cluster_id, e)
        return None
    parsed = parse_rating(raw)
    if not parsed:
        return None
    score, reason = parsed
    rank_score: float | None = None
    if hybrid_enabled(project):
        window = await fetch_rank_window(project["id"], model_tag)
        if score not in window:
            window = [score, *window[: RANK_WINDOW_LIMIT - 1]]
        rank_score = compute_rank_score(score, window)
    await db.execute(
        "UPDATE clusters SET interest = %s, interest_rank = %s, interest_reason = %s, interest_items = item_count, interest_model = %s WHERE id = %s",
        (score, rank_score, reason, model_tag, cluster_id),
    )
    return score


async def _rank_local(project: dict, candidates: list[dict], limit: int) -> list[dict]:
    from . import editorial_model

    ids = [c["id"] for c in candidates]
    rows = await db.fetchall(
        "SELECT id, interest, interest_items, item_count, interest_model FROM clusters WHERE id = ANY(%s)", (ids,)
    ) if ids else []
    cached = {r["id"]: r for r in rows}
    state = project.get("editorial_model_state") or {}
    model = f"local:{state['version']}" if state.get("version") else "local:cold"
    needs = []
    rated: dict[int, float] = {}
    for c in candidates:
        row = cached.get(c["id"])
        if not row:
            continue
        stale = row["interest_model"] != model
        grown = row["item_count"] >= (row["interest_items"] or 0) * RERATE_GROWTH
        if row["interest"] is None or stale or grown:
            needs.append(c["id"])
        else:
            rated[c["id"]] = float(row["interest"])
    scores = await editorial_model.evaluate_interest_local(project, needs) if needs else {}
    if scores:
        if getattr(db, "pool", None) is not None:
            async with db.pool.connection() as conn:
                for cid, (score, reason) in scores.items():
                    await conn.execute(
                        "UPDATE clusters SET interest = %s, interest_reason = %s, interest_items = item_count, interest_model = %s WHERE id = %s",
                        (score, reason, model, cid),
                    )
                    rated[cid] = score
        else:
            for cid, (score, reason) in scores.items():
                await db.execute(
                    "UPDATE clusters SET interest = %s, interest_reason = %s, interest_items = item_count, interest_model = %s WHERE id = %s",
                    (score, reason, model, cid),
                )
                rated[cid] = score
    for c in candidates:
        c["interest"] = rated.get(c["id"])
    order = {c["id"]: i for i, c in enumerate(candidates)}
    return sorted(candidates, key=lambda c: (-rated.get(c["id"], 5.0), order[c["id"]]))[:limit]


async def rank_by_interest(project: dict, provider, candidates: list[dict], limit: int) -> list[dict]:
    """Ранжирует кандидатов актуальной оценкой выбранной модели; сюжеты без оценки идут с нейтральными 5.
    Сырая оценка всегда остаётся в c['interest'] для проверки порогов публикации."""
    if local_enabled(project):
        return await _rank_local(project, candidates, limit)
    model_tag = interest_model_tag(project)
    rated: dict[int, float] = {}
    fresh = 0
    for c in candidates:
        cached = await db.fetchone("SELECT interest, interest_items, item_count, interest_model FROM clusters WHERE id = %s", (c["id"],))
        if not cached:
            continue
        needs = ((cached["interest_model"] or "llm") != model_tag or cached["interest"] is None
                 or cached["item_count"] >= (cached["interest_items"] or 0) * RERATE_GROWTH)
        if needs and fresh >= MAX_RATINGS_PER_RUN:
            if cached["interest"] is not None:
                rated[c["id"]] = float(cached["interest"])
            continue
        fresh += 1 if needs else 0
        score = await rate_cluster(project, provider, c["id"])
        if score is not None:
            rated[c["id"]] = score
        elif cached["interest"] is not None:
            rated[c["id"]] = float(cached["interest"])
    for c in candidates:
        c["interest"] = rated.get(c["id"])
    order = {c["id"]: i for i, c in enumerate(candidates)}
    if not hybrid_enabled(project):
        return sorted(candidates, key=lambda c: (-rated.get(c["id"], 5.0), order[c["id"]]))[:limit]

    window = await fetch_rank_window(project["id"], model_tag)
    if len(window) < RANK_WINDOW_MIN and len(rated) >= RANK_WINDOW_MIN:
        window = list(rated.values())[:RANK_WINDOW_LIMIT]
    from . import taste_model

    taste_pcts = await taste_model.score_candidates_taste(project, list(rated))
    state = project.get("editorial_model_state") or {}
    hybrid_scores: dict[int, float] = {}
    for c in candidates:
        cid = c["id"]
        if cid in rated:
            r_score = compute_rank_score(rated[cid], window)
            t_pct = taste_pcts.get(cid)
            h_score = taste_model.blend_hybrid_score(r_score, t_pct, state)
            c["interest_rank"] = r_score
            c["taste_percentile"] = t_pct
            c["hybrid_score"] = h_score
            hybrid_scores[cid] = h_score
            await db.execute("UPDATE clusters SET interest_rank = %s WHERE id = %s", (h_score, cid))
    return sorted(candidates, key=lambda c: (-hybrid_scores.get(c["id"], 5.0), order[c["id"]]))[:limit]
