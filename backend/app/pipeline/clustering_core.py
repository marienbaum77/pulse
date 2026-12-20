"""Инкрементальная кластеризация по косинусному сходству.

Один и тот же код используется в конвейере (app.pipeline.process) и в скрипте оценки
(scripts/eval_clustering.py), поэтому метрики на размеченном наборе описывают именно то, что работает в продукте.
"""
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np

SAME_SOURCE_BONUS = 0.12
SAME_SOURCE_MIN = 0.86
SAME_SOURCE_TITLE_MIN = 0.78
TITLE_SIM_SLACK = 0.10
TITLE_SIM_FLOOR = 0.58
STRONG_FULL_BONUS = 0.08
STRONG_FULL_TITLE_SLACK = 0.18
STRONG_FULL_TITLE_FLOOR = 0.50
MEMBER_COHERENCE_SLACK = 0.07
MAX_REPRESENTATIVES = 8


@dataclass(eq=False)
class Cluster:
    id: int | None
    sum: np.ndarray  # сумма единичных векторов членов
    n: int
    first_seen: datetime
    last_seen: datetime
    is_new: bool = False
    touched: bool = False
    _unit: np.ndarray | None = None
    title_sum: np.ndarray | None = None
    _title_unit: np.ndarray | None = None
    sources: set[str] = field(default_factory=set)
    members: list[np.ndarray] = field(default_factory=list)

    @property
    def unit(self) -> np.ndarray:
        if self._unit is None:
            norm = float(np.linalg.norm(self.sum))
            self._unit = self.sum / norm if norm > 0 else self.sum
        return self._unit

    @property
    def title_unit(self) -> np.ndarray | None:
        if self.title_sum is None:
            return None
        if self._title_unit is None:
            norm = float(np.linalg.norm(self.title_sum))
            self._title_unit = self.title_sum / norm if norm > 0 else self.title_sum
        return self._title_unit

    @property
    def centroid(self) -> np.ndarray:
        """Среднее единичных векторов; именно оно хранится в БД."""
        return self.sum / max(self.n, 1)

    @classmethod
    def from_db(
        cls,
        cid: int,
        centroid: np.ndarray,
        n: int,
        first_seen: datetime,
        last_seen: datetime,
        *,
        title_centroid: np.ndarray | None = None,
        sources: Iterable[str] = (),
        members: Iterable[np.ndarray] = (),
    ) -> "Cluster":
        count = max(n, 1)
        title_sum = np.asarray(title_centroid, dtype=np.float32) * count if title_centroid is not None else None
        return cls(
            cid,
            np.asarray(centroid, dtype=np.float32) * n,
            n,
            first_seen,
            last_seen,
            title_sum=title_sum,
            sources={s for s in sources if s},
            members=[unit_vector(m) for m in list(members)[:MAX_REPRESENTATIVES]],
        )


def unit_vector(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


class OnlineClusterer:
    """Single-pass кластеризация в скользящем временном окне.

    Материал присоединяется к ближайшему кластеру, если сходство с его центроидом >= threshold,
    соблюдены защита от склейки разных новостей одного издателя, близость заголовков и
    когерентность с участниками кластера, и кластер обновлялся не раньше, чем window назад;
    иначе создаётся новый кластер.
    """

    def __init__(
        self,
        threshold: float,
        window: timedelta,
        clusters: list[Cluster] | None = None,
        *,
        strict_guards: bool = True,
    ):
        self.threshold = threshold
        self.window = window
        self.clusters: list[Cluster] = list(clusters or [])
        self.strict_guards = strict_guards

    def add(
        self,
        vec: np.ndarray,
        ts: datetime,
        *,
        title_vec: np.ndarray | None = None,
        source_key: str | None = None,
        threshold_override: float | None = None,
    ) -> tuple[Cluster, float]:
        v = unit_vector(vec)
        tv = unit_vector(title_vec) if title_vec is not None else None
        eff_threshold = self.threshold if threshold_override is None else threshold_override
        best: Cluster | None = None
        best_sim = -1.0
        max_seen_sim = -1.0
        floor = ts - self.window
        for c in self.clusters:
            if c.last_seen < floor:
                continue
            sim = float(c.unit @ v)
            if sim > max_seen_sim:
                max_seen_sim = sim

            if self.strict_guards:
                same_src = bool(source_key and source_key in c.sources)
                req_sim = max(eff_threshold + SAME_SOURCE_BONUS, SAME_SOURCE_MIN) if same_src else eff_threshold
                if sim < req_sim:
                    continue

                if tv is not None and c.title_unit is not None:
                    title_sim = float(c.title_unit @ tv)
                    if same_src:
                        req_title = max(eff_threshold + 0.06, SAME_SOURCE_TITLE_MIN)
                    elif sim >= eff_threshold + STRONG_FULL_BONUS:
                        req_title = max(STRONG_FULL_TITLE_FLOOR, eff_threshold - STRONG_FULL_TITLE_SLACK)
                    else:
                        req_title = max(TITLE_SIM_FLOOR, eff_threshold - TITLE_SIM_SLACK)
                    if title_sim < req_title:
                        continue

                if c.members:
                    min_member_sim = min(float(m @ v) for m in c.members)
                    if min_member_sim < eff_threshold - MEMBER_COHERENCE_SLACK:
                        continue
            elif sim < eff_threshold:
                continue

            if sim > best_sim:
                best, best_sim = c, sim

        if best is not None:
            best.sum = best.sum + v
            best.n += 1
            best.last_seen = max(best.last_seen, ts)
            best.first_seen = min(best.first_seen, ts)
            best._unit = None
            best.touched = True
            if tv is not None:
                best.title_sum = (best.title_sum + tv) if best.title_sum is not None else tv.copy()
                best._title_unit = None
            if source_key:
                best.sources.add(source_key)
            if len(best.members) < MAX_REPRESENTATIVES:
                best.members.append(v)
            return best, best_sim

        c = Cluster(
            None,
            v.copy(),
            1,
            ts,
            ts,
            is_new=True,
            touched=True,
            title_sum=tv.copy() if tv is not None else None,
            sources={source_key} if source_key else set(),
            members=[v],
        )
        self.clusters.append(c)
        return c, max(max_seen_sim, 0.0)
