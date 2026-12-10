"""Merge/decay algorithm regimes.

Three invariants the handoff asked for:
  1. A fresh OSM prior dominates when there are no (or few) visits.
  2. Many recent visits override the prior ("priority flip").
  3. A segment that was once well-driven but is now old falls back toward
     the prior, i.e. stale data is forgotten.

Plus a fourth: the decay rate depends on the amount of evidence, so a
10-sample visit resists forgetting much longer than a 1-sample visit.
"""
from __future__ import annotations

import math
import unittest

from openpilot.selfdrive.navigation.route_learning.merge import (
  PriorEvidence, VisitEvidence, SECONDS_PER_DAY, blend,
  canonical_segment_key_osm,
)


NOW = 1_780_000_000  # arbitrary reference now


def _prior(score=80.0, conf=95.0, age_days=0.0, factor="road_layout",
           key="osm:1:0"):
  return PriorEvidence(segment_key=key, factor=factor, score=score,
                        confidence=conf,
                        created_unix=NOW - int(age_days * SECONDS_PER_DAY))


def _visit(score=40.0, n=5, age_days=0.0, factor="road_layout",
           key="osm:1:0"):
  return VisitEvidence(segment_key=key, factor=factor, score=score,
                        sample_count=n,
                        created_unix=NOW - int(age_days * SECONDS_PER_DAY))


class TestMergeRegimes(unittest.TestCase):
  def test_fresh_prior_dominates_with_no_visits(self):
    res = blend([_prior(score=80.0)], [], NOW)
    b = res[("osm:1:0", "road_layout")]
    self.assertAlmostEqual(b.score, 80.0, delta=0.01)
    self.assertFalse(b.visit_wins)
    self.assertEqual(b.visit_weight, 0.0)
    self.assertGreater(b.prior_weight, 0.9)

  def test_single_recent_visit_nudges_but_does_not_dominate(self):
    # One visit shouldn't completely override a high-confidence prior.
    res = blend([_prior(score=80.0)], [_visit(score=10.0, n=1)], NOW)
    b = res[("osm:1:0", "road_layout")]
    # Score moves toward 10 but stays closer to 80.
    self.assertGreater(b.score, 60.0)
    self.assertLess(b.score, 80.0)
    self.assertFalse(b.visit_wins)

  def test_many_recent_visits_dominate_prior(self):
    # Four fresh, well-sampled visits should flip priority.
    visits = [_visit(score=20.0, n=10) for _ in range(4)]
    res = blend([_prior(score=80.0)], visits, NOW)
    b = res[("osm:1:0", "road_layout")]
    self.assertTrue(b.visit_wins)
    self.assertLess(b.score, 40.0)

  def test_stale_visits_fall_back_toward_prior(self):
    # Visits from 2 years ago should be almost completely forgotten, even
    # if there were many of them.
    stale = [_visit(score=20.0, n=10, age_days=720) for _ in range(4)]
    res = blend([_prior(score=80.0)], stale, NOW)
    b = res[("osm:1:0", "road_layout")]
    self.assertFalse(b.visit_wins)
    self.assertGreater(b.score, 70.0)

  def test_high_sample_visit_persists_longer_than_low_sample(self):
    # Same age, same score, different sample count.  The high-sample visit
    # should contribute MORE weight (tau grows with sample_count).
    age = 180  # days
    res_low = blend([], [_visit(score=10.0, n=1, age_days=age)], NOW)
    res_high = blend([], [_visit(score=10.0, n=10, age_days=age)], NOW)
    w_low = res_low[("osm:1:0", "road_layout")].visit_weight
    w_high = res_high[("osm:1:0", "road_layout")].visit_weight
    self.assertGreater(w_high, w_low * 2)

  def test_low_confidence_prior_overridden_quickly(self):
    # A sparse OSM region (confidence=30) with two 5-sample visits
    # flips priority to visits.  A high-confidence prior would still hold.
    res = blend([_prior(score=80.0, conf=30.0)],
                [_visit(score=20.0, n=5), _visit(score=20.0, n=5)],
                NOW)
    b = res[("osm:1:0", "road_layout")]
    self.assertTrue(b.visit_wins)

  def test_same_evidence_high_conf_prior_still_wins(self):
    # Flip side of the test above: two 5-sample visits against a
    # high-confidence prior should NOT flip priority.
    res = blend([_prior(score=80.0, conf=95.0)],
                [_visit(score=20.0, n=5), _visit(score=20.0, n=5)],
                NOW)
    b = res[("osm:1:0", "road_layout")]
    self.assertFalse(b.visit_wins)

  def test_no_evidence_returns_empty(self):
    self.assertEqual(blend([], [], NOW), {})

  def test_non_osm_prior_factor_ignored(self):
    # Defense-in-depth: a prior for a non-OSM-sourceable factor is dropped.
    res = blend([_prior(factor="historical_reliability", score=50.0)],
                [], NOW)
    self.assertEqual(res, {})

  def test_separate_segments_do_not_cross_contaminate(self):
    a = _prior(score=80.0, key=canonical_segment_key_osm(1, 0))
    b = _prior(score=20.0, key=canonical_segment_key_osm(2, 0))
    res = blend([a, b], [], NOW)
    self.assertAlmostEqual(res[("osm:1:0", "road_layout")].score, 80.0, delta=0.01)
    self.assertAlmostEqual(res[("osm:2:0", "road_layout")].score, 20.0, delta=0.01)


if __name__ == "__main__":
  unittest.main()
