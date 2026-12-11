import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

from openpilot.selfdrive.navigation.av_route import (MAJOR, MEDIUM, STREET, FactorEvidence, ProtomapsRoadClassifier,
                                                      RouteMode, in_pilot_region, parse_mode, route_geometry, select_route)


class LatitudeClassifier:
  """The upper test road is an arterial and the lower one is a local street."""
  def classify(self, coordinates: np.ndarray) -> np.ndarray:
    return np.where(coordinates[:, 1] > 0.005, MAJOR, STREET)


class TrafficControlEvidence:
  def evidence(self, route: dict, coordinates: np.ndarray) -> dict[str, FactorEvidence]:
    signaled = bool(len(coordinates) and coordinates[0, 1] > 0.005)
    return {"traffic_control": FactorEvidence(92 if signaled else 25, 0.9,
                                                "signalized intersections" if signaled else "frequent stop signs")}


def candidate(duration: float, latitude: float, *, distance: float = 10_000, maneuvers: int = 4) -> dict:
  steps = [{
    "geometry": {"coordinates": [[0.0, latitude], [0.1, latitude]]},
    "distance": distance,
    "duration": duration,
    "bannerInstructions": [{}],
    "maneuver": {"type": "turn", "modifier": "right"},
  }]
  for _ in range(maneuvers - 1):
    steps.append({
      "geometry": {"coordinates": [[0.1, latitude], [0.1001, latitude]]},
      "distance": 1,
      "duration": 0,
      "bannerInstructions": [{}],
      "maneuver": {"type": "turn", "modifier": "left"},
    })
  return {"duration": duration, "distance": distance, "legs": [{"steps": steps}]}


class TestAvRouteSelection(unittest.TestCase):
  def test_fastest_keeps_stock_eta_priority(self):
    routes = [candidate(600, 0.0), candidate(660, 0.01)]
    chosen, score, _ = select_route(routes, RouteMode.FASTEST, LatitudeClassifier())
    self.assertIs(chosen, routes[0])
    self.assertEqual(score.index, 0)

  def test_blended_spends_a_bounded_delay_for_an_arterial(self):
    routes = [candidate(600, 0.0), candidate(660, 0.01)]
    chosen, score, candidates = select_route(routes, RouteMode.BLENDED, LatitudeClassifier())
    self.assertIs(chosen, routes[1])
    self.assertEqual(score.index, 1)
    self.assertEqual(len(candidates), 2)
    self.assertGreater(candidates[0].road_fractions[STREET], 0.9)
    self.assertGreater(candidates[1].road_fractions[MAJOR], 0.9)

  def test_blended_rejects_an_excessive_detour(self):
    routes = [candidate(600, 0.0), candidate(700, 0.01)]
    chosen, _, candidates = select_route(routes, RouteMode.BLENDED, LatitudeClassifier())
    self.assertIs(chosen, routes[0])
    self.assertEqual([candidate.index for candidate in candidates], [0])

  def test_chill_accepts_more_time_for_the_main_road(self):
    routes = [candidate(600, 0.0), candidate(780, 0.01)]
    chosen, score, _ = select_route(routes, RouteMode.CHILL, LatitudeClassifier())
    self.assertIs(chosen, routes[1])
    self.assertEqual(score.mode, RouteMode.CHILL)

  def test_no_map_data_still_returns_a_route(self):
    routes = [candidate(600, 0.0, maneuvers=8), candidate(650, 0.01, maneuvers=1)]
    chosen, score, _ = select_route(routes, RouteMode.BLENDED, None)
    self.assertIs(chosen, routes[1])
    self.assertEqual(score.road_coverage, 0)

  def test_signalized_route_can_beat_stop_sign_route(self):
    routes = [candidate(600, 0.0, maneuvers=2), candidate(630, 0.01, maneuvers=2)]
    chosen, score, candidates = select_route(routes, RouteMode.BLENDED, LatitudeClassifier(), TrafficControlEvidence())
    self.assertIs(chosen, routes[1])
    self.assertGreater(score.factors["traffic_control"].value, candidates[0].factors["traffic_control"].value)
    self.assertIn("lane_markings", score.log_dict()["missing_factors"])

  def test_complete_evidence_reports_high_confidence(self):
    class CompleteEvidence:
      def evidence(self, route, coordinates):
        return {
          "lane_markings": FactorEvidence(90, 1, "stable lane-line confidence"),
          "traffic_control": FactorEvidence(85, 1, "mostly signalized"),
          "historical_reliability": FactorEvidence(95, 1, "low intervention rate"),
          "dynamic_conditions": FactorEvidence(80, 1, "no current construction"),
        }

    _, score, _ = select_route([candidate(600, 0.01)], RouteMode.CHILL, LatitudeClassifier(), CompleteEvidence())
    self.assertGreater(score.av_confidence, 0.9)
    self.assertEqual(score.log_dict()["missing_factors"], [])

  def test_route_geometry_joins_every_leg_without_duplicate_vertices(self):
    route = {"legs": [
      {"steps": [{"geometry": {"coordinates": [[0, 0], [1, 0]]}}]},
      {"steps": [{"geometry": {"coordinates": [[1, 0], [2, 0]]}}]},
    ]}
    np.testing.assert_array_equal(route_geometry(route), [[0, 0], [1, 0], [2, 0]])

  def test_mode_and_pilot_area_are_defensive(self):
    self.assertEqual(parse_mode(None), RouteMode.FASTEST)
    self.assertEqual(parse_mode(2), RouteMode.CHILL)
    self.assertEqual(parse_mode(99), RouteMode.FASTEST)
    pilot_points = [
      (-87.63, 41.88),  # Cook/Chicago
      (-88.15, 41.75),  # DuPage/Naperville
      (-88.45, 42.10),  # Kane
      (-87.90, 42.36),  # Lake/Waukegan
      (-88.45, 42.27),  # McHenry
      (-88.08, 41.52),  # Will/Joliet
      (-87.91, 43.04),  # Milwaukee
      (-87.78, 42.73),  # Racine
      (-87.82, 42.58),  # Kenosha
      (-84.25, 43.62),  # Midland
    ]
    for longitude, latitude in pilot_points:
      with self.subTest(longitude=longitude, latitude=latitude):
        self.assertTrue(in_pilot_region(np.array([[longitude, latitude], [longitude, latitude]])))
    self.assertFalse(in_pilot_region(np.array([[-122.4, 37.8], [-122.3, 37.9]])))

  def test_protomaps_classifier_matches_the_nearest_road(self):
    archive = MagicMock()
    roads = MagicMock(return_value=(
      np.array([[0.49, 0.50]]), np.array([[0.51, 0.50]]), np.array([MEDIUM]), np.array([0]), np.array([[True, True]]),
    ))
    classifier = ProtomapsRoadClassifier.__new__(ProtomapsRoadClassifier)
    classifier.renderer = SimpleNamespace(zoom=1, archive=archive, roads=roads)
    self.assertEqual(classifier.classify(np.array([[0.0, 0.0]])).tolist(), [MEDIUM])
    archive.prefetch.assert_called_once()
    roads.assert_called_once_with(1, 1)



class SeedBlendTests(unittest.TestCase):
  """Seeded per-road factors (route_learning.seed_evidence) feed select_route."""

  def test_shared_factor_is_blended_by_confidence(self):
    from openpilot.selfdrive.navigation.av_route import _combine
    combined = _combine(FactorEvidence(100, 1.0, "basemap"), FactorEvidence(40, 0.5, "seed"))
    self.assertAlmostEqual(combined.value, (100 * 1.0 + 40 * 0.5) / 1.5)
    self.assertEqual(combined.confidence, 1.0)
    self.assertIn("seed", combined.detail)

  def test_seed_only_factor_is_added_and_raises_confidence(self):
    class Seeds:
      def evidence(self, route, coordinates):
        return {"traffic_control": FactorEvidence(90, 0.7, "seed"),
                "maneuver_simplicity": FactorEvidence(20, 0.6, "seed: tight curves")}
    routes = [candidate(600, 0.01)]
    _, without, _ = select_route(routes, RouteMode.CHILL, LatitudeClassifier())
    _, with_seeds, _ = select_route(routes, RouteMode.CHILL, LatitudeClassifier(), Seeds())
    self.assertIn("traffic_control", with_seeds.factors)
    self.assertGreater(with_seeds.av_confidence, without.av_confidence)
    # the curvy-road seed pulls maneuver_simplicity down from the turn-count score
    self.assertLess(with_seeds.factors["maneuver_simplicity"].value, without.factors["maneuver_simplicity"].value)

  def test_seeds_change_which_route_wins(self):
    # Two equal-time routes; the seed says route B's roads are much worse.
    class Seeds:
      def evidence(self, route, coordinates):
        bad = route.get("tag") == "b"
        return {name: FactorEvidence(10 if bad else 95, 0.9, "seed")
                for name in ("traffic_control", "lane_markings", "maneuver_simplicity")}
    a, b = candidate(600, 0.01), candidate(600, 0.01)
    a["tag"], b["tag"] = "a", "b"
    chosen, _, _ = select_route([b, a], RouteMode.BLENDED, LatitudeClassifier(), Seeds())
    self.assertEqual(chosen["tag"], "a")


if __name__ == "__main__":
  unittest.main()
