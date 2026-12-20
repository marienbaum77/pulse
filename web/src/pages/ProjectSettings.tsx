import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, ChevronRight } from "lucide-react";
import { api } from "../lib/api";
import { useAuth, useProject, useToast } from "../lib/context";
import type { Project, ProjectInput } from "../lib/types";
import { EditorialModelCard } from "../components/EditorialModelCard";
import { Field, NumberInput, PageHeader, Spinner, Toggle } from "../components/ui";

const BLANK: ProjectInput = {
  name: "", topic: "", topic_aspects: [], language: "ru", tone: "нейтральный, информативный", max_length: 900, prompt_template: "",
  generation_mode: "llm", publish_mode: "review", window_hours: 48, sim_threshold: 0.72, topic_threshold: 0.4,
  weights: { coverage: 0.15, authority: 0.075, freshness: 0.1, velocity: 0.075, topic_fit: 0.6 },
  context_items: 6, context_sentences: 3, min_items: 2, auto_retry_unknown: false, show_sources: true, active: true,
  content_profile: "news", curated_window_hours: 336, source_cooldown_hours: 0,
  instant_interest: null, instant_daily_limit: 3, single_min_interest: null, slot_min_interest: null, interest_criteria: "", interest_mode: "local", reference_tg_channels: [], reply_related_days: 14,
};
const toInput = (p: Project): ProjectInput => {
  const { id: _id, prompt_version: _v, topic_aspects_auto: _a, ...rest } = p;
  return { ...rest, content_profile: "news", interest_mode: "local", topic_aspects: [] };
};

const SIM_PRESETS = [
  { label: "Строгая", value: 0.78, hint: "Реже склеивает похожие анонсы" },
  { label: "Сбалансированная", value: 0.72, hint: "Оптимально для большинства лент" },
  { label: "Широкая", value: 0.66, hint: "Объединяет даже разные пересказы" },
] as const;

export default function ProjectSettings() {
  const { project, loading, setProjectId } = useProject();
  const { can } = useAuth();
  const toast = useToast();
  const qc = useQueryClient();
  const nav = useNavigate();
  const [params, setParams] = useSearchParams();
  const creating = params.get("new") === "1" || (!loading && !project);
  const [f, setF] = useState<ProjectInput>(BLANK);
  const [advancedOpen, setAdvancedOpen] = useState(false);

  useEffect(() => {
    if (creating) setF(BLANK);
    else if (project) setF(toInput(project));
  }, [creating, project?.id, project?.prompt_version]); // eslint-disable-line react-hooks/exhaustive-deps

  const save = useMutation({
    mutationFn: () => (creating ? api<Project>("/projects", { method: "POST", body: f }) : api<Project>(`/projects/${project!.id}`, { method: "PUT", body: f })),
    onSuccess: (p) => {
      toast(creating ? "Проект создан" : "Настройки сохранены");
      qc.invalidateQueries({ queryKey: ["projects"] });
      if (creating) { setProjectId(p.id); setParams({}); nav("/"); }
    },
    onError: (e: Error) => toast(e.message, "bad"),
  });

  const defaults = useQuery({ queryKey: ["prompt-defaults"], queryFn: () => api<{ formats: Record<string, string> }>("/prompt-defaults"), staleTime: Infinity });
  const defaultPrompt = defaults.data?.formats["news"] ?? "";

  const del = useMutation({
    mutationFn: () => api(`/projects/${project!.id}`, { method: "DELETE" }),
    onSuccess: () => { toast("Проект удалён"); qc.invalidateQueries(); nav("/"); },
    onError: (e: Error) => toast(e.message, "bad"),
  });

  if (loading) return <Spinner />;
  const set = <K extends keyof ProjectInput>(k: K, v: ProjectInput[K]) => setF((x) => ({ ...x, [k]: v }));
  const ro = !can("editor");
  const mode = "local" as const;
  const matchedPreset = SIM_PRESETS.find((p) => Math.abs(f.sim_threshold - p.value) < 0.015);

  return (
    <div className="fadein max-w-[860px]">
      <PageHeader
        title={creating ? "Новый проект" : "Настройки проекта"}
        sub="Тема, правила объединения сюжетов, стиль текста и публикация. Изменения действуют на новые материалы."
        actions={!creating && can("editor") && <button className="btn" onClick={() => setParams({ new: "1" })}>Новый проект</button>}
      />

      <form onSubmit={(e) => { e.preventDefault(); save.mutate(); }} className="space-y-6">
        {/* 1. Основное */}
        <CardSection title="Основное" sub="Фокус новостного канала">
          <Field label="Название">
            <input className="field" required value={f.name} onChange={(e) => set("name", e.target.value)} disabled={ro} />
          </Field>
          <Field
            label="Тема и ключевые направления"
            hint="Укажите тему и подтемы через запятую или с новой строки — по ним отбираются релевантные новости."
          >
            <textarea
              className="field"
              rows={3}
              value={f.topic}
              onChange={(e) => set("topic", e.target.value)}
              disabled={ro}
              placeholder={"Например:\nискусственный интеллект и LLM,\nразработка программного обеспечения,\nкибербезопасность и облачная инфраструктура"}
            />
          </Field>
        </CardSection>

        {/* 2. Поиск сюжетов */}
        <CardSection title="Поиск сюжетов" sub="Как материалы объединяются в события">
          <div className="grid sm:grid-cols-2 gap-4">
            <Field label="Окно сюжета, часов" hint="Материалы объединяются, если вышли в пределах этого окна.">
              <NumberInput min={1} max={720} fallback={48} value={f.window_hours} onChange={(v) => set("window_hours", v)} disabled={ro} />
            </Field>
            <Field label="Минимум материалов" hint="Сколько публикаций нужно, чтобы новость попала в отбор.">
              <NumberInput min={1} max={50} fallback={2} value={f.min_items} onChange={(v) => set("min_items", v)} disabled={ro} />
            </Field>
          </div>

          <div className="space-y-2">
            <div className="flex items-center justify-between">
              <span className="label block font-mono uppercase text-[11px] tracking-widest text-muted select-none mb-0">
                Точность объединения
              </span>
              {!matchedPreset && (
                <span className="text-[12px] font-mono text-muted num">своё значение: {f.sim_threshold.toFixed(2)}</span>
              )}
            </div>
            <div className="grid sm:grid-cols-3 gap-2.5">
              {SIM_PRESETS.map((preset) => {
                const active = Math.abs(f.sim_threshold - preset.value) < 0.015;
                return (
                  <button
                    key={preset.label}
                    type="button"
                    disabled={ro}
                    onClick={() => set("sim_threshold", preset.value)}
                    className={`text-left rounded-xl border p-3 transition-colors cursor-pointer disabled:cursor-not-allowed ${
                      active ? "border-ink bg-sunken/70" : "border-rule bg-surface hover:border-muted"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2 text-[13.5px] font-semibold">
                      <span className="inline-flex items-center gap-1.5">
                        <span className={`w-1.5 h-1.5 rounded-full ${active ? "bg-accent" : "bg-rule"}`} />
                        {preset.label}
                      </span>
                      <span className="font-mono text-[11.5px] text-muted num">{preset.value.toFixed(2)}</span>
                    </div>
                    <p className="text-[12px] text-muted mt-1 leading-snug">{preset.hint}</p>
                  </button>
                );
              })}
            </div>
          </div>

          {f.min_items > 1 && (
            <div className="pt-1 space-y-3">
              <Toggle
                checked={f.single_min_interest != null}
                onChange={(v) => set("single_min_interest", v ? 7 : null)}
                label="Пропускать одиночные сюжеты с высокой оценкой"
                disabled={ro}
              />
              {f.single_min_interest != null && (
                <Field label="Минимальная оценка для одиночного сюжета, из 10">
                  <NumberInput
                    className="max-w-[160px]"
                    min={0}
                    max={10}
                    step={0.5}
                    fallback={7}
                    value={f.single_min_interest}
                    onChange={(v) => set("single_min_interest", v)}
                    disabled={ro}
                  />
                </Field>
              )}
            </div>
          )}
        </CardSection>

        {/* 3. Локальная модель вкуса */}
        <CardSection title="Оценка и модель вкуса" sub="Локальный отбор сюжетов по вашим решениям без расхода запросов к LLM">
          {!creating && project ? (
            <EditorialModelCard
              projectId={project.id}
              interestMode={mode}
              canEdit={!ro}
            />
          ) : (
            <p className="text-[13px] text-muted">
              После создания проекта модель обучится на ваших одобрениях и отклонениях черновиков (от 15 примеров каждого класса). До этого сюжеты ранжируются по весу и числу источников.
            </p>
          )}
        </CardSection>

        {/* 4. Генерация и публикация */}
        <CardSection title="Генерация и публикация" sub="Стиль постов и режим выхода в канал">
          <div className="grid sm:grid-cols-2 gap-4">
            <Field label="Способ написания">
              <select
                className="field"
                value={f.generation_mode}
                onChange={(e) => set("generation_mode", e.target.value as ProjectInput["generation_mode"])}
                disabled={ro}
              >
                <option value="llm">Языковая модель всегда</option>
                <option value="auto">Авто (модель только когда нужна)</option>
                <option value="extractive">Без модели (выжимка из текста)</option>
              </select>
            </Field>
            <Field label="Максимальная длина, символов">
              <NumberInput min={200} max={3500} fallback={900} value={f.max_length} onChange={(v) => set("max_length", v)} disabled={ro} />
            </Field>
            <Field label="Язык">
              <input className="field" value={f.language} onChange={(e) => set("language", e.target.value)} disabled={ro} />
            </Field>
            <Field label="Тон">
              <input className="field" value={f.tone} onChange={(e) => set("tone", e.target.value)} disabled={ro} />
            </Field>
          </div>

          <Field label="Режим публикации">
            <select
              className="field max-w-[460px]"
              value={f.publish_mode}
              onChange={(e) => set("publish_mode", e.target.value as ProjectInput["publish_mode"])}
              disabled={ro}
            >
              <option value="review">Ручное утверждение (проверка редактором)</option>
              <option value="auto">Полуавтоматически (спорное — редактору)</option>
              <option value="full_auto">Автопубликация (кроме критических сбоев)</option>
            </select>
          </Field>

          <div className="space-y-3 pt-1">
            <Toggle checked={f.show_sources} onChange={(v) => set("show_sources", v)} label="Список источников в конце поста" disabled={ro} />
            <Toggle
              checked={f.slot_min_interest != null}
              onChange={(v) => set("slot_min_interest", v ? 6 : null)}
              label="Не заполнять слот расписания слабым сюжетом"
              disabled={ro}
            />
            {f.slot_min_interest != null && (
              <Field label="Минимальная оценка для слота, из 10">
                <NumberInput
                  className="max-w-[160px]"
                  min={0}
                  max={10}
                  step={0.5}
                  fallback={6}
                  value={f.slot_min_interest}
                  onChange={(v) => set("slot_min_interest", v)}
                  disabled={ro}
                />
              </Field>
            )}
            <Toggle
              checked={f.instant_interest != null}
              onChange={(v) => set("instant_interest", v ? 8 : null)}
              label="Публиковать самые интересные сюжеты сразу"
              disabled={ro}
            />
            {f.instant_interest != null && (
              <div className="grid sm:grid-cols-2 gap-4">
                <Field label="Порог для срочной публикации, из 10">
                  <NumberInput
                    min={0}
                    max={10}
                    step={0.5}
                    fallback={8}
                    value={f.instant_interest}
                    onChange={(v) => set("instant_interest", v)}
                    disabled={ro}
                  />
                </Field>
                <Field label="Максимум срочных постов за 24 часа">
                  <NumberInput
                    min={1}
                    max={50}
                    fallback={3}
                    value={f.instant_daily_limit}
                    onChange={(v) => set("instant_daily_limit", v)}
                    disabled={ro}
                  />
                </Field>
              </div>
            )}
            <Toggle checked={f.active} onChange={(v) => set("active", v)} label="Проект активен (сбор и расписание работают)" disabled={ro} />
          </div>

          {(f.generation_mode === "llm" || f.generation_mode === "auto") && (
            <details className="rounded-xl border border-rule/70 bg-sunken/30 px-4 py-3" open={Boolean(f.prompt_template.trim())}>
              <summary className="cursor-pointer select-none text-[13.5px] font-medium text-ink">
                Своя инструкция для модели {f.prompt_template.trim() ? "(задана)" : "(используется стандартная)"}
              </summary>
              <div className="mt-3 space-y-3">
                <textarea
                  className="field font-mono text-[13px]"
                  rows={8}
                  value={f.prompt_template}
                  onChange={(e) => set("prompt_template", e.target.value)}
                  disabled={ro}
                  placeholder={defaultPrompt}
                />
                {!ro && !f.prompt_template.trim() && defaultPrompt && (
                  <button type="button" className="btn btn-sm" onClick={() => set("prompt_template", defaultPrompt)}>
                    Взять стандартную за основу
                  </button>
                )}
              </div>
            </details>
          )}
        </CardSection>

        {/* 5. Расширенные настройки */}
        <section className="rounded-2xl border border-rule bg-surface overflow-hidden">
          <button
            type="button"
            onClick={() => setAdvancedOpen((v) => !v)}
            className="w-full px-6 py-4 flex items-center justify-between text-left hover:bg-sunken/40 transition-colors cursor-pointer"
          >
            <div>
              <h2 className="text-[16px] font-semibold">Расширенные настройки</h2>
              <p className="text-[12.5px] text-muted mt-0.5">Точные пороги, объём контекста и правила повторов</p>
            </div>
            {advancedOpen ? <ChevronDown size={18} className="text-muted" /> : <ChevronRight size={18} className="text-muted" />}
          </button>

          {advancedOpen && (
            <div className="px-6 pb-6 pt-2 border-t border-rule/60 space-y-5">
              <Field label={`Точный порог сходства: ${f.sim_threshold.toFixed(2)}`} hint="Выше — сюжеты строже и чище. Ниже — объединяется больше материалов.">
                <input
                  type="range"
                  min={0.3}
                  max={0.95}
                  step={0.01}
                  className="w-full accent-[var(--brand)]"
                  value={f.sim_threshold}
                  onChange={(e) => set("sim_threshold", Number(e.target.value))}
                  disabled={ro}
                />
              </Field>
              <Field label={`Минимальная близость к теме: ${f.topic_threshold.toFixed(2)}`} hint="Отсекает материалы, далёкие от выбранной темы. 0 — отключить фильтр.">
                <input
                  type="range"
                  min={0}
                  max={0.8}
                  step={0.01}
                  className="w-full accent-[var(--brand)]"
                  value={f.topic_threshold}
                  onChange={(e) => set("topic_threshold", Number(e.target.value))}
                  disabled={ro}
                />
              </Field>
              <div className="grid sm:grid-cols-2 gap-4">
                <Field label="Пауза между постами из одного источника, часов" hint="0 — без ограничений.">
                  <NumberInput min={0} max={168} fallback={0} value={f.source_cooldown_hours} onChange={(v) => set("source_cooldown_hours", v)} disabled={ro} />
                </Field>
                <Field label="Отвечать на связанные посты за последние, дней" hint="0 — всегда отдельным постом.">
                  <NumberInput min={0} max={60} fallback={14} value={f.reply_related_days} onChange={(v) => set("reply_related_days", v)} disabled={ro} />
                </Field>
              </div>
              <Toggle
                checked={f.auto_retry_unknown}
                onChange={(v) => set("auto_retry_unknown", v)}
                label="Повторять отправку при неизвестном исходе"
                disabled={ro}
              />
            </div>
          )}
        </section>

        {!ro && (
          <div className="flex items-center gap-3 pt-2 rule-t py-5 sticky bottom-0 bg-paper">
            <button className="btn btn-primary h-10" disabled={save.isPending || !f.name.trim()}>
              {save.isPending ? "Сохраняем…" : creating ? "Создать проект" : "Сохранить"}
            </button>
            {creating && project && (
              <button type="button" className="btn" onClick={() => setParams({})}>
                Отмена
              </button>
            )}
            {!creating && project && (
              <button
                type="button"
                className="btn btn-danger ml-auto"
                onClick={() => confirm(`Удалить проект «${project.name}» со всеми материалами, сюжетами и черновиками? Это нельзя отменить.`) && del.mutate()}
              >
                Удалить проект
              </button>
            )}
          </div>
        )}
      </form>
    </div>
  );
}

function CardSection({ title, sub, children }: { title: string; sub?: string; children: React.ReactNode }) {
  return (
    <section className="rounded-2xl border border-rule bg-surface p-6 space-y-5">
      <div>
        <h2 className="text-[17px] font-semibold">{title}</h2>
        {sub && <p className="text-[13px] text-muted mt-0.5">{sub}</p>}
      </div>
      <div className="space-y-4 min-w-0">{children}</div>
    </section>
  );
}
