"""Route selection that trades a bounded amount of ETA for easier roads.

The routing provider still builds every route.  This module only ranks the
alternatives it returns, which keeps navigation failure behavior identical to
stock openpilot: if road metadata is unavailable, duration and maneuver count
remain enough to select a valid route.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Protocol

import numpy as np

from openpilot.selfdrive.navigation.renderer import MAJOR, MEDIUM, STREET, MINOR, TRACK
from openpilot.selfdrive.navigation.route import cumulative_distance, nearest_segment


class RouteMode(IntEnum):
  FASTEST = 0
  BLENDED = 1
  CHILL = 2


MODE_NAMES = {
  RouteMode.FASTEST: "fastest",
  RouteMode.BLENDED: "blended",
  RouteMode.CHILL: "chill",
}

UNKNOWN = -1

# Initial tuning area. The scorer is generic and safely works elsewhere, but
# these are the places whose route choices this first version is intended to
# be evaluated against. Bounds are deliberately padded around county edges.
PILOT_REGIONS = {
  "Cook County, IL": (-88.33, 41.40, -87.45, 42.22),
  "DuPage County, IL": (-88.34, 41.62, -87.84, 42.16),
  "Kane County, IL": (-88.72, 41.65, -88.17, 42.23),
  "Lake County, IL": (-88.27, 42.08, -87.68, 42.55),
  "McHenry County, IL": (-88.78, 42.08, -88.12, 42.55),
  "Will County, IL": (-88.34, 41.12, -87.45, 41.80),
  "Milwaukee County, WI": (-88.15, 42.77, -87.77, 43.27),
  "Racine County, WI": (-88.39, 42.54, -87.70, 42.91),
  "Kenosha County, WI": (-88.39, 42.42, -87.70, 42.73),
  "Midland County, MI": (-84.72, 43.38, -83.92, 43.91),
}


class RoadClassifier(Protocol):
  def classify(self, coordinates: np.ndarray) -> np.ndarray: ...


@dataclass(frozen=True)
class FactorEvidence:
  """A 0-100 component score and how much evidence supports it."""
  value: float
  confidence: float
  detail: str = ""


class SupplementalEvidenceProvider(Protocol):
  def evidence(self, route: dict, coordinates: np.ndarray) -> dict[str, FactorEvidence]: ...


# These weights define "AV friendly" independently of Fastest/Blended/Chill.
# Missing factors are excluded from the weighted mean and reduce confidence;
# they are never silently treated as good roads.
AV_FACTOR_WEIGHTS = {
  "road_layout": 0.22,
  "lane_markings": 0.20,
  "traffic_control": 0.15,       # signals score above all-way stops/uncontrolled crossings
  "maneuver_simplicity": 0.12,
  "lane_change_simplicity": 0.10,
  "historical_reliability": 0.15,  # interventions, saturation and recurring alerts from prior drives
  "dynamic_conditions": 0.06,      # construction, weather and unusual current traffic geometry
}


@dataclass(frozen=True)
class RouteScore:
  index: int
  mode: RouteMode
  duration: float
  distance: float
  score: float
  maneuvers: int
  left_turns: int
  road_fractions: tuple[float, float, float, float, float]
  road_coverage: float
  pilot_region: bool
  av_score: float
  av_confidence: float
  factors: dict[str, FactorEvidence]

  def log_dict(self) -> dict:
    return {
      "index": self.index,
      "mode": MODE_NAMES[self.mode],
      "duration": round(self.duration),
      "distance": round(self.distance),
      "score": round(self.score, 1),
      "maneuvers": self.maneuvers,
      "left_turns": self.left_turns,
      "major_fraction": round(self.road_fractions[MAJOR], 3),
      "arterial_fraction": round(self.road_fractions[MAJOR] + self.road_fractions[MEDIUM], 3),
      "local_fraction": round(self.road_fractions[STREET] + self.road_fractions[MINOR] + self.road_fractions[TRACK], 3),
      "road_coverage": round(self.road_coverage, 3),
      "pilot_region": self.pilot_region,
      "av_score": round(self.av_score, 1),
      "av_confidence": round(self.av_confidence, 3),
      "av_factors": {name: {"score": round(evidence.value, 1), "confidence": round(evidence.confidence, 3),
                            "detail": evidence.detail}
                     for name, evidence in self.factors.items()},
      "missing_factors": sorted(set(AV_FACTOR_WEIGHTS) - set(self.factors)),
    }


def parse_mode(value) -> RouteMode:
  try:
    return RouteMode(int(value or 0))
  except (TypeError, ValueError):
    return RouteMode.FASTEST


def route_steps(route: dict) -> list[dict]:
  return [step for leg in route.get("legs", []) for step in leg.get("steps", [])]


def route_geometry(route: dict) -> np.ndarray:
  pieces = []
  for step in route_steps(route):
    coordinates = np.asarray(step.get("geometry", {}).get("coordinates", []), dtype=np.float64).reshape((-1, 2))
    if len(coordinates):
      if pieces and np.array_equal(pieces[-1][-1], coordinates[0]):
        coordinates = coordinates[1:]
      if len(coordinates):
        pieces.append(coordinates)
  return np.concatenate(pieces) if pieces else np.empty((0, 2), dtype=np.float64)


def _duration(route: dict) -> float:
  return float(route.get("duration") or sum(float(step.get("duration", 0)) for step in route_steps(route)))


def _distance(route: dict, geometry: np.ndarray) -> float:
  stated = route.get("distance")
  if stated is not None:
    return float(stated)
  return float(cumulative_distance(geometry)[-1]) if len(geometry) >= 2 else 0.0


def _maneuvers(route: dict) -> tuple[int, int, int]:
  count = lefts = complex_count = 0
  for step in route_steps(route):
    maneuver = step.get("maneuver") or {}
    kind = str(maneuver.get("type", "")).lower()
    modifier = str(maneuver.get("modifier", "")).lower()
    if kind not in ("", "depart", "arrive", "notification"):
      count += 1
      if "left" in modifier or modifier == "uturn":
        lefts += 1
      if kind in ("merge", "fork", "off ramp", "on ramp", "roundabout", "rotary", "roundabout turn"):
        complex_count += 1
      intersections = step.get("intersections") or []
      if any(len(intersection.get("lanes") or []) >= 3 for intersection in intersections):
        complex_count += 1
  # Some provider responses omit maneuver objects but do provide banners.
  if count == 0:
    count = sum(bool(step.get("bannerInstructions")) for step in route_steps(route))
  return count, lefts, complex_count


def in_pilot_region(coordinates: np.ndarray) -> bool:
  if not len(coordinates):
    return False
  endpoints = coordinates[[0, -1]]
  return any(west <= lon <= east and south <= lat <= north
             for lon, lat in endpoints
             for west, south, east, north in PILOT_REGIONS.values())


def _sample_geometry(geometry: np.ndarray, mode: RouteMode, limit: int = 128) -> tuple[np.ndarray, np.ndarray, float]:
  if len(geometry) < 2:
    return np.empty((0, 2)), np.empty(0), 0.0
  distance = cumulative_distance(geometry)
  total = float(distance[-1])
  if total <= 0:
    return geometry[:1], np.zeros(1), total
  # Approximately one sample every 300 m, bounded so a cross-state route does
  # not turn a navigation request into a large map download.
  count = min(limit, max(2, int(total / 300) + 1))
  along = np.linspace(0.0, total, count)
  samples = np.column_stack([np.interp(along, distance, geometry[:, axis]) for axis in (0, 1)])
  local_allowance = 500.0 if mode == RouteMode.BLENDED else 1000.0
  core = (along >= min(local_allowance, total / 3)) & (along <= total - min(local_allowance, total / 3))
  return samples[core], along[core], total


def _class_fractions(classifier: RoadClassifier | None, geometry: np.ndarray, mode: RouteMode) -> tuple[tuple[float, ...], float]:
  samples, _, _ = _sample_geometry(geometry, mode)
  if classifier is None or not len(samples):
    return (0.0,) * 5, 0.0
  classes = np.asarray(classifier.classify(samples), dtype=int)
  if classes.shape != (len(samples),):
    raise ValueError("road classifier returned an invalid shape")
  known = (classes >= MAJOR) & (classes <= TRACK)
  if not known.any():
    return (0.0,) * 5, 0.0
  fractions = tuple(float(np.mean(classes[known] == style)) for style in range(5))
  return fractions, float(np.mean(known))


def _max_extra(fastest: float, mode: RouteMode) -> float:
  if mode == RouteMode.BLENDED:
    return min(300.0, max(60.0, fastest * 0.12))
  if mode == RouteMode.CHILL:
    return min(900.0, max(180.0, fastest * 0.25))
  return 0.0


def _clamp_score(value: float) -> float:
  return min(100.0, max(0.0, value))


def _score_evidence(factors: dict[str, FactorEvidence]) -> tuple[float, float]:
  weighted = known_weight = confidence_weight = 0.0
  for name, evidence in factors.items():
    weight = AV_FACTOR_WEIGHTS.get(name, 0.0)
    confidence = min(1.0, max(0.0, evidence.confidence))
    if weight <= 0 or confidence <= 0:
      continue
    effective = weight * confidence
    weighted += _clamp_score(evidence.value) * effective
    known_weight += effective
    confidence_weight += weight * confidence
  score = weighted / known_weight if known_weight else 0.0
  return score, confidence_weight / sum(AV_FACTOR_WEIGHTS.values())


def _combine(base: FactorEvidence, extra: FactorEvidence) -> FactorEvidence:
  """Two measurements of one factor (e.g. road class from the basemap and
  from seeded OSM tags; turn count from the directions and curve geometry
  from the seeds): average them by confidence, keep the stronger confidence."""
  cb = min(1.0, max(0.0, base.confidence))
  ce = min(1.0, max(0.0, extra.confidence))
  if cb + ce <= 0:
    return extra
  return FactorEvidence((_clamp_score(base.value) * cb + _clamp_score(extra.value) * ce) / (cb + ce),
                        max(cb, ce), f"{base.detail}; {extra.detail}")


def _base_factors(distance: float, maneuvers: int, left_turns: int, complex_maneuvers: int,
                  fractions: tuple[float, ...], coverage: float) -> dict[str, FactorEvidence]:
  factors: dict[str, FactorEvidence] = {}
  if coverage > 0:
    road_scores = (100.0, 88.0, 48.0, 22.0, 5.0)
    layout = sum(fraction * score for fraction, score in zip(fractions, road_scores, strict=True))
    factors["road_layout"] = FactorEvidence(layout, coverage,
                                              "highway/primary, arterial, street, service, track")

  distance_10km = max(distance / 10_000.0, 0.25)
  maneuver_score = 100.0 - maneuvers / distance_10km * 4.0 - left_turns / distance_10km * 7.0
  factors["maneuver_simplicity"] = FactorEvidence(_clamp_score(maneuver_score), 1.0,
                                                    f"{maneuvers} maneuvers, {left_turns} left/uturn")
  lane_change_score = 100.0 - complex_maneuvers / distance_10km * 12.0
  factors["lane_change_simplicity"] = FactorEvidence(_clamp_score(lane_change_score), 0.75,
                                                       f"{complex_maneuvers} merge/fork/lane-complex events")
  return factors


def _route_score(index: int, route: dict, mode: RouteMode, classifier: RoadClassifier | None,
                 evidence_provider: SupplementalEvidenceProvider | None = None) -> RouteScore:
  geometry = route_geometry(route)
  duration = _duration(route)
  distance = _distance(route, geometry)
  maneuvers, left_turns, complex_maneuvers = _maneuvers(route)
  fractions, coverage = _class_fractions(classifier, geometry, mode)
  factors = _base_factors(distance, maneuvers, left_turns, complex_maneuvers, fractions, coverage)
  if evidence_provider is not None:
    for name, evidence in evidence_provider.evidence(route, geometry).items():
      if name in AV_FACTOR_WEIGHTS:
        factors[name] = _combine(factors[name], evidence) if name in factors else evidence
  av_score, av_confidence = _score_evidence(factors)

  # Mode changes how much ETA we will spend on the same explainable AV score.
  # The first/last neighborhood allowance lets every trip reach the nearest
  # artery and its actual destination without punishing unavoidable side roads.
  allowance = (500.0 if mode == RouteMode.BLENDED else 1000.0) * 2
  scored_km = max(0.0, distance - allowance) / 1000.0
  av_penalty_per_km = 35.0 if mode == RouteMode.BLENDED else 120.0 if mode == RouteMode.CHILL else 0.0
  evidence_penalty_per_km = 3.0 if mode == RouteMode.BLENDED else 8.0 if mode == RouteMode.CHILL else 0.0
  score = duration + scored_km * ((100.0 - av_score) / 100.0 * av_penalty_per_km +
                                  (1.0 - av_confidence) * evidence_penalty_per_km)
  return RouteScore(index, mode, duration, distance, score, maneuvers, left_turns, fractions, coverage,
                    in_pilot_region(geometry), av_score, av_confidence, factors)


def select_route(routes: list[dict], mode: RouteMode, classifier: RoadClassifier | None = None,
                 evidence_provider: SupplementalEvidenceProvider | None = None) -> tuple[dict, RouteScore, list[RouteScore]]:
  if not routes:
    raise ValueError("no routes to select")
  durations = [_duration(route) for route in routes]
  fastest_index = min(range(len(routes)), key=durations.__getitem__)
  if mode == RouteMode.FASTEST:
    score = _route_score(fastest_index, routes[fastest_index], mode, None, evidence_provider)
    return routes[fastest_index], score, [score]

  fastest = durations[fastest_index]
  eligible = [i for i, duration in enumerate(durations) if duration <= fastest + _max_extra(fastest, mode)]
  scores = [_route_score(i, routes[i], mode, classifier, evidence_provider) for i in eligible]
  selected = min(scores, key=lambda candidate: (candidate.score, candidate.duration, candidate.index))
  return routes[selected.index], selected, scores


class ProtomapsRoadClassifier:
  """Classify route samples using openpilot's existing hosted OSM basemap."""

  SCORE_ZOOM = 14
  MAX_SNAP_METERS = 55.0

  def __init__(self):
    from openpilot.selfdrive.navigation.pmtiles import PMTiles
    from openpilot.selfdrive.navigation.renderer import MapRenderer
    from openpilot.selfdrive.navigation.tiles import RemoteTiles

    self.renderer = MapRenderer(PMTiles(RemoteTiles()))
    self.renderer.zoom = min(max(self.SCORE_ZOOM, self.renderer.archive.min_zoom), self.renderer.archive.max_zoom)

  def close(self) -> None:
    self.renderer.archive.close()

  def classify(self, coordinates: np.ndarray) -> np.ndarray:
    from openpilot.selfdrive.navigation.renderer import EARTH_CIRCUMFERENCE, mercator

    points = mercator(coordinates)
    count = 1 << self.renderer.zoom
    tiles = np.floor(points * count).astype(int)
    tiles[:, 0] %= count
    tiles[:, 1] = np.clip(tiles[:, 1], 0, count - 1)
    unique_tiles = {(int(x), int(y)) for x, y in tiles.tolist()}
    self.renderer.archive.prefetch((self.renderer.zoom, x, y) for x, y in unique_tiles)

    result = np.full(len(points), UNKNOWN, dtype=int)
    for tile in unique_tiles:
      loaded = self.renderer.roads(*tile)
      if loaded is None:
        continue
      starts, ends, styles, _, _ = loaded
      if not len(starts):
        continue
      chosen = np.flatnonzero((tiles[:, 0] == tile[0]) & (tiles[:, 1] == tile[1]))
      for sample in chosen:
        segment, _, distance = nearest_segment(starts, ends, points[sample])
        meters = distance * EARTH_CIRCUMFERENCE * np.cos(np.radians(coordinates[sample, 1]))
        if meters <= self.MAX_SNAP_METERS:
          result[sample] = int(styles[segment])
    return result
