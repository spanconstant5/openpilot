"""Aggregator correctness: visit boundaries, labels, and the cancel/brake
rule from the handoff (stdlib unittest)."""
from __future__ import annotations

import math
import unittest

from openpilot.selfdrive.navigation.route_learning.aggregator import (
  Aggregator, Observation, _direction_bit,
)
from openpilot.selfdrive.navigation.route_learning.schema import (
  AlertCategory, DisengageSource, ManeuverType, RouteMode, SegmentId,
)


SEG_A = SegmentId(z=14, x=4210, y=6141, i=37)
SEG_B = SegmentId(z=14, x=4210, y=6141, i=38)


def _obs(seg, *, t=0, heading=0.0, speed=20.0,
         laneline=0.9, lead=0.0, lac_sat=False, steer_sat=False,
         brake=False, cancel=False, dis=DisengageSource.NONE,
         alerts=0, on_route=True, score=70, conf=80,
         mode=RouteMode.BLENDED, dev=0.0, maneuver=ManeuverType.STRAIGHT,
         low=False) -> Observation:
  return Observation(
    unix_ns=int(1_765_000_000_000_000_000 + t * 1_000_000_000),
    seg=seg, heading_rad=heading, speed_mps=speed,
    laneline_prob=laneline, lead_prob=lead,
    lac_saturated=lac_sat, steer_sat_alert=steer_sat,
    user_brake=brake, user_cancel_latched=cancel,
    disengage_source=dis, alert_bits=alerts, on_planned_route=on_route,
    planned_score=score, planned_confidence=conf, route_mode=mode,
    route_deviation_m=dev, maneuver_type=maneuver, low_speed_behavior=low,
  )


class TestAggregator(unittest.TestCase):
  def test_single_segment_visit_emits_once_on_flush(self):
    emitted = []
    agg = Aggregator(emitted.append)
    for t in range(5):
      agg.ingest(_obs(SEG_A, t=t))
    self.assertEqual(emitted, [])
    agg.flush_all()
    self.assertEqual(len(emitted), 1)
    v = emitted[0]
    self.assertEqual(v.seg, SEG_A)
    self.assertEqual(v.sample_count, 5)
    self.assertEqual(v.speed_mps_p50, 200)  # 20.0 * 10

  def test_segment_change_emits_previous_visit(self):
    emitted = []
    agg = Aggregator(emitted.append)
    for t in range(3):
      agg.ingest(_obs(SEG_A, t=t))
    for t in range(3, 5):
      agg.ingest(_obs(SEG_B, t=t))
    self.assertEqual(len(emitted), 1)
    self.assertEqual(emitted[0].seg, SEG_A)

  def test_offmap_sample_flushes_but_adds_no_visit(self):
    emitted = []
    agg = Aggregator(emitted.append)
    agg.ingest(_obs(SEG_A, t=0))
    agg.ingest(_obs(None, t=1))
    agg.ingest(_obs(SEG_B, t=2))
    self.assertEqual(len(emitted), 1)
    self.assertEqual(emitted[0].seg, SEG_A)

  def test_user_cancel_is_not_a_nav_failure_label(self):
    emitted = []
    agg = Aggregator(emitted.append)
    agg.ingest(_obs(SEG_A, t=0))
    agg.ingest(_obs(SEG_A, t=1, cancel=True,
                    dis=DisengageSource.USER_CANCEL))
    agg.flush_all()
    v = emitted[0]
    self.assertTrue(v.user_cancel)
    self.assertEqual(v.disengage_source, DisengageSource.USER_CANCEL.value)
    # No system alert bit was set by the cancel itself:
    self.assertEqual(v.alerts_u16, 0)
    self.assertEqual(v.steer_sat_alert_ticks, 0)

  def test_system_critical_handoff_distinguishable_from_user_brake(self):
    emitted = []
    agg = Aggregator(emitted.append)
    agg.ingest(_obs(SEG_A, t=0, brake=True))
    agg.ingest(_obs(SEG_A, t=1, dis=DisengageSource.SYSTEM_CRITICAL,
                    alerts=(1 << AlertCategory.STEER_SATURATED), steer_sat=True))
    agg.flush_all()
    v = emitted[0]
    self.assertEqual(v.user_brake_ticks, 1)
    self.assertEqual(v.disengage_source, DisengageSource.SYSTEM_CRITICAL.value)
    self.assertEqual(v.steer_sat_alert_ticks, 1)
    self.assertEqual(v.alerts_u16, 1 << AlertCategory.STEER_SATURATED)

  def test_percentiles_sorted_and_clamped(self):
    emitted = []
    agg = Aggregator(emitted.append)
    for i, sp in enumerate([30.0, 10.0, 20.0, 40.0, 50.0]):
      agg.ingest(_obs(SEG_A, t=i, speed=sp))
    agg.flush_all()
    v = emitted[0]
    self.assertEqual(v.speed_mps_p50, 300)
    self.assertEqual(v.speed_mps_p90, 500)

  def test_direction_bit_consistent_within_half_circle(self):
    self.assertEqual(_direction_bit(0.1), _direction_bit(0.5))
    self.assertNotEqual(_direction_bit(0.1),
                        _direction_bit(0.1 + math.pi / 2 + 0.01))

  def test_route_mode_change_splits_visit(self):
    emitted = []
    agg = Aggregator(emitted.append)
    agg.ingest(_obs(SEG_A, t=0, mode=RouteMode.FASTEST))
    agg.ingest(_obs(SEG_A, t=1, mode=RouteMode.BLENDED))
    agg.flush_all()
    self.assertEqual(len(emitted), 2)
    self.assertEqual(emitted[0].route_mode, RouteMode.FASTEST.value)
    self.assertEqual(emitted[1].route_mode, RouteMode.BLENDED.value)

  def test_unknown_probs_encoded_as_negative_one(self):
    emitted = []
    agg = Aggregator(emitted.append)
    agg.ingest(_obs(SEG_A, t=0, laneline=None, lead=None))
    agg.flush_all()
    v = emitted[0]
    self.assertEqual(v.laneline_prob_p50_u7, -1)
    self.assertEqual(v.lead_prob_p50_u7, -1)


if __name__ == "__main__":
  unittest.main()
