import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, RefreshCw } from "lucide-react";
import { api } from "../lib/api";
import { ago, plural } from "../lib/format";
import { useToast } from "../lib/context";
import type { EditorialModelState } from "../lib/types";
import { Badge } from "./ui";

function SegmentMeter({
  label,
  count,
  target,
  tone,
}: {
  label: string;
  count: number;
  target: number;
  tone: "ok" | "accent";
}) {
  const reached = count >= target;
  const filled = Math.min(target, Math.max(0, count));
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between text-[12.5px]">
        <span className="text-muted font-medium">{label}</span>
        <span className="inline-flex items-center gap-1 font-mono font-semibold num">
          {reached && <Check size={13} className={tone === "ok" ? "text-ok" : "text-accent"} />}
          {count} / {target}
        </span>
      </div>
      <div className="grid gap-1" style={{ gridTemplateColumns: `repeat(${target}, minmax(0, 1fr))` }}>
        {Array.from({ length: target }).map((_, i) => (
          <span
            key={i}
            className={`h-2 rounded-xs transition-colors ${
              i < filled ? (tone === "ok" ? "bg-ok" : "bg-accent") : "bg-sunken border border-rule/60"
            }`}
          />
        ))}
      </div>
    </div>
  );
}

export function EditorialModelCard({
  projectId,
  interestMode,
  canEdit,
  compact = false,
  onSelectLocal,
}: {
  projectId: number;
  interestMode: "llm" | "hybrid" | "local";
  canEdit: boolean;
  compact?: boolean;
  onSelectLocal?: () => void;
}) {
  const toast = useToast();
  const qc = useQueryClient();

  const { data: ed } = useQuery({
    queryKey: ["editorial-model", projectId],
    queryFn: () => api<EditorialModelState>(`/projects/${projectId}/editorial-model`),
    enabled: !!projectId,
    refetchInterval: (query) => {
      const status = query.state.data?.training_status;
      return status && status !== "idle" ? 3000 : false;
    },
  });

  const retrain = useMutation({
    mutationFn: () => api<EditorialModelState>(`/projects/${projectId}/editorial-model/retrain`, { method: "POST" }),
    onSuccess: () => {
      toast("Обновление модели поставлено в очередь", "info");
      qc.invalidateQueries({ queryKey: ["editorial-model", projectId] });
    },
    onError: (e: Error) => toast(e.message, "bad"),
  });

  const minPerClass = ed?.min_per_class ?? 15;
  const nPos = ed?.n_pos ?? 0;
  const nNeg = ed?.n_neg ?? 0;
  const autoCount = ed?.auto_approved_count ?? 0;
  const trainingStatus = ed?.training_status ?? "idle";
  const stage = ed?.stage ?? "untrained";
  const qualityLevel = ed?.quality_level ?? (stage === "untrained" ? "collecting" : "learning");
  const shrinkFactor = ed?.shrink_factor ?? (qualityLevel === "ready" ? 1 : 0);
  const flattenedToNeutral = qualityLevel === "learning" && shrinkFactor <= 0.01;
  const actionsUntil = ed?.actions_until_retrain ?? 5;

  const badgeTone =
    trainingStatus !== "idle"
      ? "warn"
      : qualityLevel === "ready"
      ? "ok"
      : qualityLevel === "learning"
      ? "warn"
      : "muted";
  const badgeLabel =
    trainingStatus !== "idle"
      ? "Обучается…"
      : qualityLevel === "ready"
      ? "Готова к работе"
      : qualityLevel === "learning"
      ? (flattenedToNeutral ? "На проверке (балл 5.0)" : "На проверке")
      : "Собирает примеры";

  const needPos = Math.max(0, minPerClass - nPos);
  const needNeg = Math.max(0, minPerClass - nNeg);

  const statusText = (() => {
    if (trainingStatus !== "idle") {
      return "Модель прямо сейчас анализирует ваши одобрения и отклонения…";
    }
    if (stage === "untrained") {
      if (needPos > 0 && needNeg > 0) {
        return `Нужно ещё ${needPos} ${plural(needPos, "одобрение", "одобрения", "одобрений")} и ${needNeg} ${plural(needNeg, "отклонение", "отклонения", "отклонений")} (или исключений сюжетов), чтобы модель обучилась автоматически.`;
      }
      if (needPos > 0) {
        return `Отклонений достаточно. Осталось ещё ${needPos} ${plural(needPos, "одобрение", "одобрения", "одобрений")} черновиков для запуска обучения.`;
      }
      if (needNeg > 0) {
        return `Одобрений достаточно. Отклоните ещё ${needNeg} ${plural(needNeg, "черновик", "черновика", "черновиков")} или исключите сюжеты в разделе «Сюжеты».`;
      }
      return "Примеров достаточно — нажмите «Обновить модель», чтобы обучить её сейчас.";
    }
    if (qualityLevel === "learning") {
      const updatedPart = ed?.trained_at ? `Обновлена ${ago(ed.trained_at)}` : "Модель обучена";
      if (flattenedToNeutral) {
        return `${updatedPart}, но качество на кросс-валидации не выше случайного — выставлен нейтральный балл 5.0. Одобрите и отклоните ещё несколько свежих сюжетов.`;
      }
      return `${updatedPart}. Модель уже сортирует сюжеты со сглаживанием, но жёсткие автопороги отключены до подтверждения качества на кросс-валидации.`;
    }
    const updatedPart = ed?.trained_at ? `Обновлена ${ago(ed.trained_at)}` : "Модель обучена";
    const autoPart =
      actionsUntil === 0
        ? "автообновление поставлено в очередь"
        : `автообновление через ${actionsUntil} ${plural(actionsUntil, "решение", "решения", "решений")}`;
    return `${updatedPart} · ${autoPart}`;
  })();

  const recentApproved = ed?.recent_approved ?? [];
  const recentRejected = ed?.recent_rejected ?? [];
  const affinities = ed?.source_affinities ?? [];

  return (
    <div className="rounded-2xl border border-rule bg-surface p-5 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5 flex-wrap">
          <h3 className="text-[16px] font-semibold">Локальная модель вкуса</h3>
          <Badge tone={badgeTone}>{badgeLabel}</Badge>
        </div>
        {canEdit && (
          <button
            type="button"
            className="btn btn-sm"
            disabled={retrain.isPending || trainingStatus !== "idle"}
            onClick={() => retrain.mutate()}
          >
            <RefreshCw size={13} className={trainingStatus !== "idle" || retrain.isPending ? "animate-spin" : ""} />
            {retrain.isPending ? "Ставим в очередь…" : "Обновить модель"}
          </button>
        )}
      </div>

      <p className="text-[13.5px] text-muted leading-relaxed">{statusText}</p>

      {/* Две сегментированные шкалы готовности */}
      <div className="grid sm:grid-cols-2 gap-4 pt-1">
        <SegmentMeter label="Одобрено вручную" count={nPos} target={minPerClass} tone="ok" />
        <SegmentMeter label="Отклонено и исключено" count={nNeg} target={minPerClass} tone="accent" />
      </div>

      {autoCount > 0 && nPos < minPerClass && (
        <p className="text-[12.5px] text-muted/90 bg-sunken/50 border border-rule/60 rounded-xl px-3.5 py-2.5">
          У вас <b className="num text-ink">{autoCount}</b> {plural(autoCount, "автопубликация", "автопубликации", "автопубликаций")}, но они не учитываются: модель учится только на ваших ручных решениях — одобрениях, отклонениях черновиков и исключённых сюжетах.
        </p>
      )}

      {ed?.recommend_local && interestMode === "llm" && onSelectLocal && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-ok/30 bg-ok/5 px-3.5 py-2.5 text-[13px]">
          <span>Модель накопила достаточно примеров и готова оценивать сюжеты локально.</span>
          {canEdit && (
            <button type="button" className="btn btn-sm" onClick={onSelectLocal}>
              Включить локальный режим
            </button>
          )}
        </div>
      )}

      {(interestMode === "local" || interestMode === "hybrid") && ed && !ed.thresholds_ready && stage !== "untrained" && (
        <p className="text-[12.5px] text-muted">
          Пока модель доучивается, она сортирует сюжеты по вашему вкусу, но не блокирует публикации по жёстким порогам.
        </p>
      )}

      {!compact && stage !== "untrained" && ed?.roc_auc != null && (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11.5px] font-mono text-muted">
          <span>CV ROC-AUC {ed.roc_auc.toFixed(2)}</span>
          {ed.model_type && <span>{ed.model_type}</span>}
          {ed.last_retrain_rejected && (
            <span className="text-warn">
              Последнее переобучение отклонено — сохранена прошлая проверенная модель
              {ed.last_retrain_rejected.challenger_roc_auc != null
                ? ` (кандидат: ${ed.last_retrain_rejected.challenger_roc_auc.toFixed(2)})`
                : ""}
            </span>
          )}
        </div>
      )}

      {/* Визуализация памяти и предпочтений модели (в полном виде) */}
      {!compact && (recentApproved.length > 0 || recentRejected.length > 0) && (
        <div className="grid sm:grid-cols-2 gap-4 pt-2 border-t border-rule/60">
          <div>
            <div className="text-[11px] font-mono uppercase tracking-wider text-muted mb-2">
              Нравится каналу
            </div>
            {recentApproved.length === 0 ? (
              <p className="text-[12.5px] text-muted/70">Одобренных вручную пока нет</p>
            ) : (
              <ul className="space-y-1.5">
                {recentApproved.slice(0, 4).map((it, idx) => (
                  <li key={`${it.cluster_id ?? "m"}-${idx}`} className="flex items-start gap-2 text-[12.5px] leading-snug">
                    <span className="mt-1.5 w-1.5 h-1.5 rounded-full bg-ok shrink-0" />
                    <span className="line-clamp-2 text-ink/90">{it.title}</span>
                  </li>
                ))}
              </ul>
            )}
          </div>
          <div>
            <div className="text-[11px] font-mono uppercase tracking-wider text-muted mb-2">
              Отсеивает модель
            </div>
            {recentRejected.length === 0 ? (
              <p className="text-[12.5px] text-muted/70">Отклонённых примеров пока нет</p>
            ) : (
              <ul className="space-y-1.5">
                {recentRejected.slice(0, 4).map((it, idx) => (
                  <li key={`${it.cluster_id ?? "r"}-${idx}`} className="flex items-start gap-2 text-[12.5px] leading-snug">
                    <span className="mt-1.5 w-1.5 h-1.5 rounded-full bg-accent shrink-0" />
                    <span className="line-clamp-2 text-ink/90">{it.title}</span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}

      {!compact && affinities.length > 0 && (
        <div className="pt-2 border-t border-rule/60 space-y-2">
          <div className="text-[11px] font-mono uppercase tracking-wider text-muted">
            Доверие к источникам по вашим решениям
          </div>
          <div className="space-y-1.5">
            {affinities.map((src) => {
              const maxMag = Math.max(0.25, ...affinities.map((a) => Math.abs(a.bonus)));
              const widthPct = Math.min(100, Math.round((Math.abs(src.bonus) / maxMag) * 100));
              const positive = src.bonus >= 0;
              return (
                <div key={src.source_id} className="grid grid-cols-[minmax(0,140px)_1fr_44px] items-center gap-3 text-[12px]">
                  <span className="truncate text-ink/90">{src.name}</span>
                  <div className="h-1.5 rounded-full bg-sunken overflow-hidden">
                    <div
                      className={`h-full rounded-full ${positive ? "bg-ok" : "bg-accent"}`}
                      style={{ width: `${widthPct}%` }}
                    />
                  </div>
                  <span className={`text-right font-mono num ${positive ? "text-ok" : "text-accent"}`}>
                    {positive ? "+" : ""}
                    {(src.bonus * 10).toFixed(1)}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
