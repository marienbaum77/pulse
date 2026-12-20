import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { api } from "../lib/api";
import { ago, plural } from "../lib/format";
import { useToast } from "../lib/context";
import type { PipelineStatus } from "../lib/types";
import { Badge } from "./ui";

const STAGES = [
  { id: "dedup", label: "Сбор" },
  { id: "embedding", label: "Эмбеддинги" },
  { id: "clustering", label: "Кластеризация" },
  { id: "scoring", label: "Оценка" },
] as const;

export function usePipelineStatus(projectId?: number) {
  return useQuery({
    queryKey: ["pipeline-status", projectId],
    queryFn: () => api<PipelineStatus>(`/projects/${projectId}/pipeline-status`),
    enabled: !!projectId,
    refetchInterval: (query) => {
      const d = query.state.data;
      if (!d || !d.progress) return 15_000;
      const active =
        d.progress.stage !== "idle" ||
        (d.active_jobs?.length ?? 0) > 0 ||
        (d.queue?.new ?? 0) > 0 ||
        (d.queue?.enriching ?? 0) > 0;
      return active ? 2500 : 20_000;
    },
  });
}

function activeLabel(d: PipelineStatus): { text: string; pct: number | null } {
  const stage = d.progress?.stage ?? "idle";
  const done = d.progress?.done ?? 0;
  const total = d.progress?.total ?? 0;
  if (stage === "embedding") {
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : null;
    return { text: total > 0 ? `Эмбеддинги ${done}/${total}` : "Эмбеддинги…", pct };
  }
  if (stage === "clustering") return { text: "Кластеризация…", pct: null };
  if (stage === "dedup") return { text: "Дедупликация…", pct: null };
  if (stage === "scoring") return { text: "Оценка сюжетов…", pct: null };
  if (d.active_jobs?.some((j) => j.kind === "train_editorial_model")) return { text: "Обучение модели…", pct: null };
  if ((d.queue?.enriching ?? 0) > 0) return { text: `Загрузка статей (${d.queue.enriching})`, pct: null };
  if ((d.queue?.new ?? 0) > 0) return { text: `В очереди (${d.queue.new})`, pct: null };
  return { text: "Обработка…", pct: null };
}

export function SidebarPipelinePill({ projectId }: { projectId?: number }) {
  const { data: d } = usePipelineStatus(projectId);
  if (!d || !d.progress) return null;
  const isActive =
    d.progress.stage !== "idle" ||
    (d.active_jobs?.length ?? 0) > 0 ||
    (d.queue?.new ?? 0) > 0 ||
    (d.queue?.enriching ?? 0) > 0;
  if (!isActive) return null;

  const { text, pct } = activeLabel(d);

  return (
    <Link
      to="/trends"
      className="block rounded-xl border border-rule/80 bg-sunken/50 hover:bg-sunken px-3 py-2 transition-colors"
      title="Нажмите, чтобы перейти к сюжетам"
    >
      <div className="flex items-center gap-2 text-[11.5px] font-mono text-ink">
        <span className="relative flex h-2 w-2 shrink-0">
          <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-accent opacity-75" />
          <span className="relative inline-flex rounded-full h-2 w-2 bg-accent" />
        </span>
        <span className="truncate flex-1">{text}</span>
        {pct !== null && <span className="num text-muted">{pct}%</span>}
      </div>
      {pct !== null && (
        <div className="mt-1.5 h-[2px] w-full rounded-full bg-rule overflow-hidden">
          <div className="h-full bg-accent transition-all duration-300" style={{ width: `${pct}%` }} />
        </div>
      )}
    </Link>
  );
}

export function PipelineMonitorCard({
  projectId,
  compact = false,
  canEdit = false,
}: {
  projectId: number;
  compact?: boolean;
  canEdit?: boolean;
}) {
  const { data: d } = usePipelineStatus(projectId);
  const toast = useToast();
  const qc = useQueryClient();
  const recluster = useMutation({
    mutationFn: () => api(`/projects/${projectId}/recluster`, { method: "POST" }),
    onSuccess: () => {
      toast("Пересборка сюжетов поставлена в очередь", "info");
      qc.invalidateQueries({ queryKey: ["pipeline-status", projectId] });
      qc.invalidateQueries({ queryKey: ["clusters"] });
    },
    onError: (e: Error) => toast(e.message, "bad"),
  });

  if (!d || !d.progress) return null;

  const stage = d.progress.stage ?? "idle";
  const done = d.progress.done ?? 0;
  const total = d.progress.total ?? 0;
  const ips = d.progress.items_per_sec;
  const isRunning =
    stage !== "idle" ||
    (d.active_jobs?.length ?? 0) > 0 ||
    (d.queue?.new ?? 0) > 0 ||
    (d.queue?.enriching ?? 0) > 0;

  if (compact) {
    if (!isRunning) return null;
    const { text, pct } = activeLabel(d);
    return (
      <div className="rounded-xl border border-rule bg-surface px-4 py-2.5 mb-4 space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-3 text-[12.5px] font-mono">
          <div className="flex items-center gap-2.5 text-ink">
            <span className="relative flex h-2 w-2 shrink-0">
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-accent opacity-75" />
              <span className="relative inline-flex rounded-full h-2 w-2 bg-accent" />
            </span>
            <span className="font-medium">{text}</span>
            {ips ? <span className="text-muted num">{ips} шт/с</span> : null}
          </div>
          {d.embed_model && (
            <span className="px-2 py-0.5 rounded-full border border-rule/80 bg-sunken/60 text-[11px] text-muted">
              {d.embed_model}
            </span>
          )}
        </div>
        {pct !== null && (
          <div className="h-1 w-full rounded-full bg-sunken overflow-hidden">
            <div className="h-full bg-accent transition-all duration-300" style={{ width: `${pct}%` }} />
          </div>
        )}
      </div>
    );
  }

  const stageIdx = STAGES.findIndex((s) => s.id === stage);
  const cstats = d.clustering_stats ?? {
    open_clusters: 0,
    multi_item_clusters: 0,
    multi_source_clusters: 0,
    avg_cluster_size: 0,
    recent_merges: [],
  };
  const lastRun = d.progress.last_run;

  return (
    <section className="rounded-2xl border border-rule bg-surface p-5 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5 flex-wrap">
          <h2 className="text-lg font-semibold">Конвейер и кластеризация</h2>
          <Badge tone={isRunning ? "warn" : d.worker_online ? "ok" : "bad"}>
            {isRunning ? activeLabel(d).text : d.worker_online ? "готов" : "воркер не отвечает"}
          </Badge>
          {d.embed_model && (
            <span className="px-2 py-0.5 rounded-full border border-rule/80 bg-sunken/50 text-[11px] font-mono text-muted">
              {d.embed_model}
            </span>
          )}
        </div>
        {canEdit && (
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => recluster.mutate()}
            disabled={recluster.isPending || stage === "clustering"}
            title="Пересобрать открытые сюжеты без черновиков с текущим порогом"
          >
            <RefreshCw size={13} className={recluster.isPending ? "animate-spin" : ""} />
            {recluster.isPending ? "Ставим в очередь…" : "Пересобрать сюжеты"}
          </button>
        )}
      </div>

      {/* 4-этапная линейка конвейера */}
      <div className="grid grid-cols-4 gap-2">
        {STAGES.map((st, idx) => {
          const isCurrent = st.id === stage || (stage === "idle" && st.id === "dedup" && ((d.queue?.new ?? 0) > 0 || (d.queue?.enriching ?? 0) > 0));
          const isDone = stageIdx > idx;
          return (
            <div
              key={st.id}
              className={`rounded-xl border px-3 py-2 transition-colors ${
                isCurrent
                  ? "border-accent/60 bg-accent/5"
                  : isDone
                  ? "border-rule bg-sunken/50"
                  : "border-rule/60 bg-surface"
              }`}
            >
              <div className="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider">
                <span
                  className={`inline-block w-1.5 h-1.5 rounded-full shrink-0 ${
                    isCurrent ? "bg-accent animate-pulse" : isDone ? "bg-ok" : "bg-rule"
                  }`}
                />
                <span className={isCurrent ? "text-ink font-semibold" : "text-muted"}>{st.label}</span>
              </div>
            </div>
          );
        })}
      </div>

      {/* Живой прогресс генерации эмбеддингов */}
      {stage === "embedding" && total > 0 && (
        <div className="space-y-1.5">
          <div className="flex items-center justify-between text-[12px] font-mono text-muted">
            <span>
              Обработано материалов: <b className="text-ink num">{done}</b> из <b className="text-ink num">{total}</b>
            </span>
            <span>{ips ? `${ips} шт/с` : ""}</span>
          </div>
          <div className="h-1.5 w-full rounded-full bg-sunken overflow-hidden">
            <div
              className="h-full bg-accent transition-all duration-300"
              style={{ width: `${Math.min(100, Math.round((done / total) * 100))}%` }}
            />
          </div>
        </div>
      )}

      {/* Сводка последнего прогона или состояния очереди */}
      {!isRunning && lastRun && (
        <p className="text-[12.5px] font-mono text-muted">
          Последний прогон ({ago(lastRun.finished_at)}): {lastRun.duration_sec} с ·{" "}
          {lastRun.embedded} {plural(lastRun.embedded, "эмбеддинг", "эмбеддинга", "эмбеддингов")} ·{" "}
          {lastRun.new_clusters} новых, {lastRun.merged} объединено
        </p>
      )}

      {/* Метрики кластеризации */}
      <div className="grid grid-cols-3 gap-3 pt-1">
        <div className="rounded-xl bg-sunken/40 border border-rule/60 px-3 py-2">
          <div className="text-[11px] font-mono uppercase tracking-wider text-muted">Сюжетов</div>
          <div className="text-[17px] font-mono font-semibold num mt-0.5">{cstats.open_clusters}</div>
        </div>
        <div className="rounded-xl bg-sunken/40 border border-rule/60 px-3 py-2">
          <div className="text-[11px] font-mono uppercase tracking-wider text-muted">Из 2+ истоков</div>
          <div className="text-[17px] font-mono font-semibold num mt-0.5">{cstats.multi_source_clusters}</div>
        </div>
        <div className="rounded-xl bg-sunken/40 border border-rule/60 px-3 py-2">
          <div className="text-[11px] font-mono uppercase tracking-wider text-muted">Дубли отсеяны</div>
          <div className="text-[17px] font-mono font-semibold num mt-0.5">{d.queue?.duplicate ?? 0}</div>
        </div>
      </div>

      {/* Недавние объединения для быстрой визуальной проверки качества кластеризации */}
      {(cstats.recent_merges?.length ?? 0) > 0 && (
        <div className="pt-1">
          <div className="text-[11px] font-mono uppercase tracking-wider text-muted mb-2">
            Недавние объединения материалов
          </div>
          <ul className="divide-y divide-rule/60">
            {cstats.recent_merges.slice(0, 4).map((m) => (
              <li key={m.id}>
                <Link
                  to={`/trends?open=${m.id}`}
                  className="flex items-center justify-between gap-3 py-2 hover:bg-sunken/50 -mx-2 px-2 rounded-lg transition-colors"
                >
                  <span className="min-w-0 flex-1 truncate text-[13.5px] font-medium">{m.title}</span>
                  <span className="flex items-center gap-2 shrink-0 text-[11.5px] font-mono text-muted">
                    <span className="num">
                      {m.item_count} мат. · {m.source_count} ист.
                    </span>
                    {m.cohesion != null && (
                      <span
                        className={`px-1.5 py-0.5 rounded border text-[11px] num ${
                          m.cohesion >= 0.78
                            ? "border-ok/30 bg-ok/10 text-ok"
                            : m.cohesion >= 0.7
                            ? "border-rule bg-sunken text-ink"
                            : "border-warn/40 bg-warn/10 text-warn"
                        }`}
                        title="Плотность объединения материалов в сюжете"
                      >
                        {m.cohesion.toFixed(2)}
                      </span>
                    )}
                  </span>
                </Link>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
