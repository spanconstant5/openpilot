"""Evidence-weighted blend of Layer 1 (OSM priors) and Layer 2 (visits).

Design goal (from the handoff): "decide how old each should be before the
other takes priority — one with more data should last longer than one with
limited."  That rules out a fixed half-life.  Instead, each piece of
evidence's time constant **grows** with the evidence count behind it:

  * A 1-year-old OSM prior with high tag coverage still carries weight
    because the road layout almost certainly didn't change.
  * A single driven visit decays quickly; a hundred recent visits keep the
    observation signal alive for months.

For each (segment, factor), the current blended score is::

    S = sum_i(w_i * s_i) / sum_i(w_i)

where each evidence item ``i`` contributes::

    w_i = base_weight(kind) * saturation(n_i) * exp(-age_i / tau(kind, n_i))

* ``base_weight(prior) = 1.0`` — a freshly-seeded OSM prior anchors the score.
* ``base_weight(visit) = 0.5`` — one full-sample visit is worth half a fresh
  prior.  Two accumulate past it; four swing the blend heavily toward the
  visits.  Tuned so the flip happens after a handful of drives rather than
  one, which keeps a single anomalous drive from distorting the score.
* ``saturation(n)`` caps how much a single evidence item can weigh.  Priors
  saturate on their OSM confidence (``evidence.confidence / 100``); visits
  saturate on ``min(1, sample_count / SAMPLE_SATURATION)``.
* ``tau(kind, n)`` is the kind's base half-life stretched by evidence count:

      tau(prior, c) = 365 * sqrt(c / 100)        # days; c = confidence 0..100
      tau(visit, n) = 60 * (1 + log1p(n))        # days; n = sample_count

  A high-confidence prior half-decays in a year; a low-confidence prior in
  a few months.  A singleton visit half-decays in ~60 days; a 10-sample
  visit in ~210 days.

The priority flip the handoff asks for is not an explicit switch.  It is
the regime where ``sum(w_visit) > w_prior``.  The blend is monotonic in
both directions, so visits can take over or be "forgotten" smoothly.

This module is pure stdlib so the host-side recalibrator can import it
without the openpilot env.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable

from .schema import OSM_SOURCEABLE_FACTORS


# ---- Tunable constants (documented above) ----------------------------------
PRIOR_BASE_WEIGHT = 1.0
VISIT_BASE_WEIGHT = 0.5
PRIOR_BASE_TAU_DAYS = 365.0  # for 100-confidence prior
VISIT_BASE_TAU_DAYS = 60.0   # for 1-sample visit
SAMPLE_SATURATION = 10       # visits past this many samples don't grow further
SECONDS_PER_DAY = 86400


# ---- Input dataclasses (Layer-neutral) -------------------------------------
@dataclass(frozen=True)
class PriorEvidence:
  """One (segment, factor) item from a Layer 1 seed bundle."""
  segment_key: str          # canonical key (see canonical_segment_key below)
  factor: str               # e.g. "road_layout"
  score: float              # 0..100
  confidence: float         # 0..100
  created_unix: int         # when Overpass was queried


@dataclass(frozen=True)
class VisitEvidence:
  """One (segment, factor) item from a Layer 2 visit bundle.

  The visit emits scalars per factor — the recalibrator extracts them (e.g.
  ``historical_reliability`` from intervention/alert counts).  This module
  stays agnostic to that extraction; it just blends whatever scores arrive.
  """
  segment_key: str
  factor: str
  score: float              # 0..100
  sample_count: int
  created_unix: int


# ---- Blend ----------------------------------------------------------------
@dataclass
class _Accumulator:
  weighted_sum: float = 0.0
  total_weight: float = 0.0
  prior_weight: float = 0.0
  visit_weight: float = 0.0
  evidence_count: int = 0

  def finalize(self) -> "BlendedFactor":
    if self.total_weight <= 0:
      return BlendedFactor(score=float("nan"), weight=0.0,
                            prior_weight=0.0, visit_weight=0.0,
                            evidence_count=0, visit_wins=False)
    return BlendedFactor(
      score=self.weighted_sum / self.total_weight,
      weight=self.total_weight,
      prior_weight=self.prior_weight,
      visit_weight=self.visit_weight,
      evidence_count=self.evidence_count,
      visit_wins=self.visit_weight > self.prior_weight,
    )


@dataclass(frozen=True)
class BlendedFactor:
  """Result for one (segment, factor) after blending all evidence."""
  score: float             # 0..100, NaN if no evidence survives
  weight: float            # sum of surviving weights
  prior_weight: float      # breakdown: from Layer 1 (OSM priors)
  visit_weight: float      # breakdown: from Layer 2 (driven observations)
  evidence_count: int      # total items that fed this factor
  visit_wins: bool         # True when visits weigh more than priors (the
                            # "priority flip" the handoff asked about)


def _prior_weight(ev: PriorEvidence, now_unix: int) -> float:
  conf = max(1.0, min(100.0, ev.confidence))
  tau_days = PRIOR_BASE_TAU_DAYS * math.sqrt(conf / 100.0)
  age_days = max(0.0, (now_unix - ev.created_unix) / SECONDS_PER_DAY)
  sat = conf / 100.0
  return PRIOR_BASE_WEIGHT * sat * math.exp(-age_days / tau_days)


def _visit_weight(ev: VisitEvidence, now_unix: int) -> float:
  n = max(1, ev.sample_count)
  tau_days = VISIT_BASE_TAU_DAYS * (1.0 + math.log1p(n))
  age_days = max(0.0, (now_unix - ev.created_unix) / SECONDS_PER_DAY)
  sat = min(1.0, n / SAMPLE_SATURATION)
  return VISIT_BASE_WEIGHT * sat * math.exp(-age_days / tau_days)


def blend(priors: Iterable[PriorEvidence],
          visits: Iterable[VisitEvidence],
          now_unix: int) -> dict[tuple[str, str], BlendedFactor]:
  """Return a map from (segment_key, factor) → BlendedFactor."""
  acc: dict[tuple[str, str], _Accumulator] = {}

  for ev in priors:
    if ev.factor not in OSM_SOURCEABLE_FACTORS:
      continue  # defense-in-depth; the seeder should not produce these
    w = _prior_weight(ev, now_unix)
    if w <= 0:
      continue
    a = acc.setdefault((ev.segment_key, ev.factor), _Accumulator())
    a.weighted_sum += w * ev.score
    a.total_weight += w
    a.prior_weight += w
    a.evidence_count += 1

  for ev in visits:
    w = _visit_weight(ev, now_unix)
    if w <= 0:
      continue
    a = acc.setdefault((ev.segment_key, ev.factor), _Accumulator())
    a.weighted_sum += w * ev.score
    a.total_weight += w
    a.visit_weight += w
    a.evidence_count += 1

  return {k: v.finalize() for k, v in acc.items()}


# ---- Segment key canonicalization ------------------------------------------
# Layer 1 keys ways by osm_way_id; Layer 2 keys by PMTiles (z, x, y, i).
# The merger joins them through a segment_map that pairs the two.  This
# helper produces a stable string so Layer 1 and Layer 2 evidence for the
# same physical segment share one key when the mapping is applied.
def canonical_segment_key_osm(way_id: int, direction: int) -> str:
  return f"osm:{way_id}:{direction}"


def canonical_segment_key_pmtiles(z: int, x: int, y: int, i: int, direction: int) -> str:
  return f"pmt:{z}/{x}/{y}/{i}:{direction}"
