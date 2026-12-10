"""Segment-visit aggregator.

Receives ``Observation`` frames (typically at 1-2 Hz) along with a stable
segment id from a map matcher, and emits one ``SegmentVisit`` per contiguous
(segment, direction, hour-bucket) occupancy.  Visits are held in memory, then
flushed to a bundle writer when:

  * the active segment changes,
  * the hour-bucket rolls over,
  * ``flush_all()`` is called (end of trip or quota pressure),
  * the per-bundle record-count limit is hit.

The aggregator never sees raw GPS longitude/latitude after a visit is sealed:
the matched ``SegmentId`` is the only spatial identifier persisted.

Only lightweight data types are used here — the service process (``main()``,
in route_learningd.py, out of v0 scope) wires in cereal services, the queue,
and the map matcher.  That split makes the aggregator fully unit-testable.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from .schema import (AlertCategory, DisengageSource, ManeuverType, RouteMode,
                     SegmentId, SegmentVisit, TimeBucket)


MAX_VISITS_PER_BUNDLE = 20_000  # at ~40 B/line that's < 1 MiB zstd


@dataclass(frozen=True)
class Observation:
  unix_ns: int
  seg: SegmentId | None        # None means off-map (tunnel, no classifier) — ignored
  heading_rad: float           # 0..2pi
  speed_mps: float
  laneline_prob: float | None  # 0..1, None if modelV2 did not publish
  lead_prob: float | None
  lac_saturated: bool
  steer_sat_alert: bool
  user_brake: bool
  user_cancel_latched: bool    # True on the first tick after a user cancel
  disengage_source: DisengageSource
  alert_bits: int              # already in AlertCategory bit positions
  on_planned_route: bool
  planned_score: int | None    # 0..100
  planned_confidence: int | None
  route_mode: RouteMode
  route_deviation_m: float
  maneuver_type: ManeuverType
  low_speed_behavior: bool     # computed by caller (needs road class context)


def _direction_bit(heading_rad: float) -> int:
  """Bucket heading into 2 directions per directional segment.

  A per-segment canonical heading is encoded elsewhere; here we just hash the
  entry heading modulo pi into {0, 1}.  The receiver doesn't know ground truth
  for which way is which; it's enough that both passes through the same
  physical segment in the same direction share the same bit.
  """
  import math
  return 0 if (heading_rad % math.pi) < (math.pi / 2) else 1


def _time_bucket(unix_ns: int, tz_offset_s: int = 0) -> TimeBucket:
  t = time.gmtime(unix_ns / 1e9 + tz_offset_s)
  # gmtime.tm_wday: Mon=0..Sun=6, matches schema.
  return TimeBucket(weekday=t.tm_wday, hour=t.tm_hour)


@dataclass
class _VisitState:
  seg: SegmentId
  direction: int
  time_bucket: TimeBucket
  route_mode: int
  on_planned_route: bool
  planned_score_u7: int
  planned_confidence_u7: int
  sample_count: int = 0
  speed_samples: list[float] = field(default_factory=list)
  laneline_samples: list[float] = field(default_factory=list)
  lead_samples: list[float] = field(default_factory=list)
  lac_saturated_ticks: int = 0
  steer_sat_alert_ticks: int = 0
  user_cancel: bool = False
  user_brake_ticks: int = 0
  disengage_source: int = DisengageSource.NONE.value
  alerts_u16: int = 0
  route_deviation_m: int = 0
  low_speed_behavior: bool = False
  maneuver_type: int = ManeuverType.STRAIGHT.value

  def absorb(self, obs: Observation) -> None:
    self.sample_count += 1
    self.speed_samples.append(obs.speed_mps)
    if obs.laneline_prob is not None:
      self.laneline_samples.append(obs.laneline_prob)
    if obs.lead_prob is not None:
      self.lead_samples.append(obs.lead_prob)
    self.lac_saturated_ticks += int(obs.lac_saturated)
    self.steer_sat_alert_ticks += int(obs.steer_sat_alert)
    self.user_brake_ticks += int(obs.user_brake)
    if obs.user_cancel_latched:
      self.user_cancel = True
    # Keep the most severe disengage source we saw.
    if obs.disengage_source.value > self.disengage_source:
      self.disengage_source = obs.disengage_source.value
    self.alerts_u16 |= (obs.alert_bits & 0xFFFF)
    dev_m = int(min(obs.route_deviation_m, 65535))
    if dev_m > self.route_deviation_m:
      self.route_deviation_m = dev_m
    if obs.low_speed_behavior:
      self.low_speed_behavior = True
    if obs.maneuver_type.value != ManeuverType.STRAIGHT.value and \
       self.maneuver_type == ManeuverType.STRAIGHT.value:
      self.maneuver_type = obs.maneuver_type.value

  def finalize(self) -> SegmentVisit:
    def _percentile(samples: list[float], pct: float) -> int:
      if not samples:
        return 0
      s = sorted(samples)
      k = int(max(0, min(len(s) - 1, round((pct / 100.0) * (len(s) - 1)))))
      return int(s[k] * 10)  # m/s * 10, truncated

    def _prob_p50(samples: list[float]) -> int:
      if not samples:
        return -1
      s = sorted(samples)
      return int(s[len(s) // 2] * 100)

    return SegmentVisit(
      seg=self.seg,
      direction=self.direction,
      time_bucket=self.time_bucket,
      route_mode=self.route_mode,
      on_planned_route=self.on_planned_route,
      planned_score_u7=self.planned_score_u7,
      planned_confidence_u7=self.planned_confidence_u7,
      sample_count=self.sample_count,
      speed_mps_p50=_percentile(self.speed_samples, 50),
      speed_mps_p90=_percentile(self.speed_samples, 90),
      laneline_prob_p50_u7=_prob_p50(self.laneline_samples),
      lead_prob_p50_u7=_prob_p50(self.lead_samples),
      lac_saturated_ticks=self.lac_saturated_ticks,
      steer_sat_alert_ticks=self.steer_sat_alert_ticks,
      user_cancel=self.user_cancel,
      user_brake_ticks=self.user_brake_ticks,
      disengage_source=self.disengage_source,
      alerts_u16=self.alerts_u16,
      route_deviation_m=self.route_deviation_m,
      low_speed_behavior=self.low_speed_behavior,
      maneuver_type=self.maneuver_type,
    )


class Aggregator:
  def __init__(self, emit: Callable[[SegmentVisit], None], *, tz_offset_s: int = 0):
    self._emit = emit
    self._tz_offset_s = tz_offset_s
    self._active: _VisitState | None = None

  def ingest(self, obs: Observation) -> None:
    if obs.seg is None:
      # Off-map: a tunnel, or a region the classifier doesn't cover.  Flush and
      # keep the state cleared until we re-enter the map.  We deliberately drop
      # this sample instead of inventing a segment id.
      self._finalize_active()
      return
    direction = _direction_bit(obs.heading_rad)
    bucket = _time_bucket(obs.unix_ns, self._tz_offset_s)
    key = (obs.seg, direction, bucket, obs.route_mode.value)
    if self._active is None or (self._active.seg, self._active.direction,
                                 self._active.time_bucket,
                                 self._active.route_mode) != key:
      self._finalize_active()
      self._active = _VisitState(
        seg=obs.seg, direction=direction, time_bucket=bucket,
        route_mode=obs.route_mode.value,
        on_planned_route=obs.on_planned_route,
        planned_score_u7=obs.planned_score if obs.planned_score is not None else -1,
        planned_confidence_u7=obs.planned_confidence if obs.planned_confidence is not None else -1,
      )
    self._active.absorb(obs)

  def flush_all(self) -> None:
    self._finalize_active()

  def _finalize_active(self) -> None:
    if self._active is None:
      return
    if self._active.sample_count > 0:
      self._emit(self._active.finalize())
    self._active = None
