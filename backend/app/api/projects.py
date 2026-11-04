"""Проекты."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, field_validator

from .. import db, jobs
from ..pipeline import aspects, editorial_model
from ..pipeline.connectors import telegram
from ..pipeline.generate import FORMAT_PROMPTS, FORMATTING_RULE
from ..pipeline.scoring import COMPONENTS, DEFAULT_WEIGHTS
from ..security import audit, editor, viewer

router = APIRouter(tags=["projects"])

PROJECT_COLS = (
    "id, name, topic, topic_aspects, language, tone, max_length, prompt_template, prompt_version, generation_mode, publish_mode, window_hours, "
    "sim_threshold, topic_threshold, weights, context_items, context_sentences, min_items, auto_retry_unknown, show_sources, active, "
    "content_profile, curated_window_hours, source_cooldown_hours, instant_interest, instant_daily_limit, single_min_interest, "
    "slot_min_interest, topic_aspects_auto, interest_criteria, interest_mode, reference_tg_channels, reply_related_days, article_max_length, created_at"
)


# ---------- projects ----------
class ProjectBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    topic: str = Field("", max_length=1000)
    topic_aspects: list[str] = Field(default_factory=list, max_length=50)
    language: str = Field("ru", max_length=10)
    tone: str = Field("нейтральный, информативный", max_length=200)
    max_length: int = Field(900, ge=200, le=3500)
    # Пост-разбор статьи (длинная статья из одного источника или статья в подборке) длиннее новости.
    article_max_length: int = Field(1500, ge=300, le=3500)
    prompt_template: str = Field("", max_length=6000)
    generation_mode: Literal["llm", "extractive", "auto"] = "llm"
    publish_mode: Literal["review", "auto", "full_auto"] = "review"
    window_hours: int = Field(48, ge=1, le=720)
    sim_threshold: float = Field(0.72, ge=0.1, le=0.99)
    topic_threshold: float = Field(0.40, ge=0, le=1)
    weights: dict[str, float] | None = None
    context_items: int = Field(6, ge=1, le=15)
    context_sentences: int = Field(3, ge=1, le=8)
    min_items: int = Field(2, ge=1, le=50)
    auto_retry_unknown: bool = False
    show_sources: bool = True
    active: bool = True
    # news — сюжеты из нескольких источников; curated — каждый материал (видео, статья) сам по себе кандидат; mixed — по источнику.
    content_profile: Literal["news", "curated", "mixed"] = "news"
    curated_window_hours: int = Field(336, ge=24, le=2160)
    source_cooldown_hours: int = Field(0, ge=0, le=168)
    # Порог интересности (0–10) для публикации сразу после оценки; None — только по слотам расписания.
    instant_interest: float | None = Field(None, ge=0, le=10)
    instant_daily_limit: int = Field(3, ge=1, le=50)
    # Новостной сюжет из меньшего числа материалов, чем min_items, публикуется при оценке не ниже порога; None — нет.
    single_min_interest: float | None = Field(None, ge=0, le=10)
    # Слот берёт сюжет, только если модель оценила его не ниже порога, иначе слот пустой; None — лучший из имеющихся.
    slot_min_interest: float | None = Field(None, ge=0, le=10)
    # Чем канал считает материал сильным и слабым; пусто — стандартные критерии модели.
    interest_criteria: str = Field("", max_length=2000)
    interest_mode: Literal["llm", "hybrid", "local"] = "llm"
    reference_tg_channels: list[str] = Field(default_factory=list, max_length=5)
    # Новый пост — ответ на связанный пост за последние N дней; 0 — не отвечать.
    reply_related_days: int = Field(14, ge=0, le=60)

    @field_validator("reference_tg_channels")
    @classmethod
    def _reference_channels(cls, v):
        return list(dict.fromkeys(telegram.normalize_channel(item) for item in v))

    @field_validator("weights")
    @classmethod
    def _weights(cls, v):
        if v is None:
            return v
        bad = set(v) - set(COMPONENTS)
        if bad:
            raise ValueError(f"Неизвестные веса: {', '.join(sorted(bad))}")
        if any(not (0 <= x <= 1) for x in v.values()):
            raise ValueError("Веса должны быть в диапазоне 0..1")
        return v

    @field_validator("topic_aspects")
    @classmethod
    def _aspects(cls, v):
        out: list[str] = []
        seen: set[str] = set()
        for item in v:
            aspect = str(item).strip()[:120]
            key = aspect.casefold()
            if aspect and key not in seen:
                seen.add(key)
                out.append(aspect)
        return out


@router.get("/prompt-defaults")
async def prompt_defaults(user=Depends(viewer)):
    """Стандартные инструкции модели по формату поста: настройки показывают их, когда своя инструкция пуста."""
    return {"formats": FORMAT_PROMPTS, "formatting": FORMATTING_RULE}


@router.get("/projects")
async def list_projects(user=Depends(viewer)):
    return await db.fetchall(f"SELECT {PROJECT_COLS} FROM projects ORDER BY id")


@router.get("/projects/{pid}")
async def get_project(pid: int, user=Depends(viewer)):
    row = await db.fetchone(f"SELECT {PROJECT_COLS} FROM projects WHERE id = %s", (pid,))
    if not row:
        raise HTTPException(404, "Проект не найден")
    return row


@router.post("/projects", status_code=201)
async def create_project(body: ProjectBody, user=Depends(editor)):
    d = body.model_dump()
    d["weights"] = Jsonb({**DEFAULT_WEIGHTS, **(d["weights"] or {})})
    d["topic_aspects"] = Jsonb(d["topic_aspects"])
    cols = list(d)
    row = await db.fetchone(
        f"INSERT INTO projects({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING {PROJECT_COLS}", [d[c] for c in cols]
    )
    if not body.topic_aspects and body.topic.strip():
        await aspects.schedule(row["id"])
    if body.reference_tg_channels:
        await editorial_model.schedule_training(row["id"])
    await audit(user, "create", "project", row["id"], {"name": body.name})
    return row


@router.put("/projects/{pid}")
async def update_project(pid: int, body: ProjectBody, user=Depends(editor)):
    old = await db.fetchone(
        "SELECT topic, topic_aspects, topic_aspects_auto, prompt_template, prompt_version, interest_criteria, reference_tg_channels "
        "FROM projects WHERE id = %s", (pid,)
    )
    if not old:
        raise HTTPException(404, "Проект не найден")
    d = body.model_dump()
    old_aspects = list(old["topic_aspects"] or [])
    edited = body.topic_aspects != old_aspects
    new_aspects = body.topic_aspects
    # Аспекты, составленные моделью для прежней темы, к новой не подходят: модель составит их заново.
    if old["topic_aspects_auto"] and not edited and body.topic != old["topic"]:
        new_aspects = []
    d["topic_aspects_auto"] = old["topic_aspects_auto"] and not edited and bool(new_aspects)
    regenerate = not new_aspects and bool(body.topic.strip()) and (body.topic != old["topic"] or edited)
    d["weights"] = Jsonb({**DEFAULT_WEIGHTS, **(d["weights"] or {})})
    d["topic_aspects"] = Jsonb(new_aspects)
    d["prompt_version"] = old["prompt_version"] + (1 if body.prompt_template != old["prompt_template"] else 0)
    sets = [f"{k} = %s" for k in d]
    topic_changed = body.topic != old["topic"] or new_aspects != old_aspects
    if topic_changed:
        sets.append("topic_embedding = NULL")
    row = await db.fetchone(f"UPDATE projects SET {', '.join(sets)} WHERE id = %s RETURNING {PROJECT_COLS}", [*d.values(), pid])
    if topic_changed:
        # Тема изменилась — старые topic_score недействительны, пересчитываем и обновляем рейтинг сюжетов.
        await db.execute("UPDATE items SET topic_score = NULL WHERE project_id = %s", (pid,))
        await jobs.enqueue("process_project", {"project_id": pid}, dedupe_key=f"process:{pid}")
    if regenerate:
        await aspects.schedule(pid, reset=True)
    if body.interest_criteria.strip() != old["interest_criteria"].strip():
        # Оценки по прежним критериям неверны: открытые сюжеты модель оценит заново на следующих проходах.
        await db.execute(
            "UPDATE clusters SET interest = NULL, interest_reason = NULL, interest_items = NULL WHERE project_id = %s AND state = 'open'", (pid,)
        )
        await jobs.enqueue("process_project", {"project_id": pid}, dedupe_key=f"process:{pid}")
    if body.reference_tg_channels != list(old["reference_tg_channels"] or []):
        await editorial_model.schedule_training(pid)
    await audit(user, "update", "project", pid)
    return row


async def _editorial_state(pid: int) -> dict:
    row = await db.fetchone("SELECT editorial_model_state, interest_mode FROM projects WHERE id = %s", (pid,))
    if not row:
        raise HTTPException(404, "Проект не найден")
    state = row["editorial_model_state"] or {}
    metrics = state.get("metrics") or {}
    cv = metrics.get("cv") or {}
    from ..pipeline import interest

    ready = interest.thresholds_allowed(row)
    ab_ready = bool(state.get("stage") == "AB" and state.get("t8") is not None)
    return {"stage": state.get("stage", "untrained"),
            "interest_mode": row.get("interest_mode") or "llm",
            "blend_weight": state.get("blend_weight", 1.0 if state.get("stage", "untrained") == "untrained" else 0.7),
            "thresholds_ready": ready,
            "recommend_local": bool(ab_ready and (row.get("interest_mode") or "llm") != "local"),
            "metrics_status": cv.get("metrics_status") or metrics.get("metrics_status", "н/д, недостаточно данных"),
            "pr_auc": cv.get("pr_auc") if cv else metrics.get("pr_auc"),
            "pr_auc_ci": cv.get("pr_auc_ci") if cv else metrics.get("pr_auc_ci"),
            "roc_auc": cv.get("roc_auc") if cv else metrics.get("roc_auc"),
            "roc_auc_ci": cv.get("roc_auc_ci") if cv else metrics.get("roc_auc_ci"),
            "positive_rate": cv.get("positive_rate") if cv else metrics.get("positive_rate"),
            "positive_rate_ci": cv.get("positive_rate_ci") if cv else metrics.get("positive_rate_ci"),
            "precision_at_5": cv.get("precision_at_5") if cv else metrics.get("precision_at_5"),
            "precision_at_5_ci": cv.get("precision_at_5_ci") if cv else metrics.get("precision_at_5_ci"),
            "precision_at_8": metrics.get("precision_at_8"),
            "precision_at_8_ci": metrics.get("precision_at_8_ci"),
            "paired_roc_auc": metrics.get("paired_roc_auc"),
            "llm_roc_auc": metrics.get("llm_roc_auc"), "llm_roc_auc_ci": metrics.get("llm_roc_auc_ci"),
            "n_pos": metrics.get("n_pos", 0), "n_neg": metrics.get("n_neg", 0),
            "n_gold": metrics.get("n_gold", 0),
            "n_gold_human": metrics.get("n_gold_human", metrics.get("n_human_gold", 0)),
            "n_human_gold": metrics.get("n_human_gold", metrics.get("n_gold_human", 0)),
            "n_reference": metrics.get("n_reference", 0), "n_vector_title": metrics.get("n_vector_title", 0),
            "n_fit_pos": metrics.get("n_fit_pos", 0), "n_fit_neg": metrics.get("n_fit_neg", 0),
            "n_test": cv.get("n_test", metrics.get("n_test", 0)),
            "n_folds": cv.get("n_folds", 0),
            "n_compared": metrics.get("n_compared", 0),
            "trained_at": state.get("trained_at"), "top_features": state.get("top_features") or []}


@router.get("/projects/{pid}/editorial-model")
async def get_editorial_model(pid: int, user=Depends(viewer)):
    return await _editorial_state(pid)


@router.post("/projects/{pid}/editorial-model/retrain", status_code=202)
async def retrain_editorial_model(pid: int, user=Depends(editor)):
    state = await _editorial_state(pid)
    await editorial_model.schedule_training(pid)
    await audit(user, "retrain", "project", pid)
    return state


@router.delete("/projects/{pid}", status_code=204)
async def delete_project(pid: int, user=Depends(editor)):
    await db.execute("DELETE FROM projects WHERE id = %s", (pid,))
    await audit(user, "delete", "project", pid)


