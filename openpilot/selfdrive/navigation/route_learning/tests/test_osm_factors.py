"""Per-road traffic-control, curve and lane factors (osm_factors)."""
from __future__ import annotations

import math
import os
import tempfile
import threading
import unittest

import numpy as np

from openpilot.selfdrive.navigation.route_learning import map_data as M
from openpilot.selfdrive.navigation.route_learning import osm_extract as X
from openpilot.selfdrive.navigation.route_learning import osm_factors as OF


def _arc(radius: float, degrees: float, step_m: float = 2.0):
  n = max(2, int(radius * math.radians(degrees) / step_m))
  return [(radius * math.sin(math.radians(degrees) * i / n), radius * (1 - math.cos(math.radians(degrees) * i / n)))
          for i in range(n + 1)]


class TestTags(unittest.TestCase):
  def test_control_kinds(self):
    k = OF.node_control_kind
    self.assertEqual(k({"highway": "traffic_signals"}), OF.SIGNAL)
    self.assertEqual(k({"highway": "stop"}), OF.STOP)
    self.assertEqual(k({"highway": "stop", "stop": "all"}), OF.STOP_ALL)
    self.assertEqual(k({"highway": "give_way"}), OF.GIVE_WAY)
    self.assertEqual(k({"railway": "level_crossing"}), OF.RAIL)
    self.assertEqual(k({"highway": "crossing", "crossing": "traffic_signals"}), OF.CROSS_SIGNAL)
    self.assertEqual(k({"highway": "crossing", "crossing": "unmarked"}), OF.CROSSING)
    self.assertIsNone(k({"highway": "crossing", "crossing": "no"}))
    self.assertIsNone(k({"amenity": "bench"}))

  def test_speeds(self):
    self.assertAlmostEqual(OF.parse_speed("35 mph"), 35 * 0.44704)
    self.assertAlmostEqual(OF.parse_speed("50"), 50 / 3.6)
    self.assertIsNone(OF.parse_speed("signals"))
    self.assertEqual(OF.design_speed({"highway": "primary", "maxspeed": "45 mph", "maxspeed:advisory": "25 mph"})[1], "advisory")
    self.assertEqual(OF.design_speed({"highway": "primary"})[1], "default")

  def test_lanes(self):
    self.assertEqual(OF.lanes_per_direction({"lanes": "4"}), (2, True))
    self.assertEqual(OF.lanes_per_direction({"lanes": "3", "oneway": "yes"}), (3, True))
    self.assertEqual(OF.lanes_per_direction({"lanes:forward": "3", "lanes:backward": "1"}), (3, True))
    self.assertEqual(OF.lanes_per_direction({"highway": "motorway"}), (3, False))


class TestCurves(unittest.TestCase):
  def test_straight_line_has_no_curvature(self):
    k, turn = OF.curve_stats([(i * 5.0, 0.0) for i in range(50)])
    self.assertEqual((k, turn), (0.0, 0.0))

  def test_arc_radius_recovered(self):
    k, turn = OF.curve_stats(_arc(200.0, 60.0))
    self.assertAlmostEqual(1 / k, 200.0, delta=25.0)
    self.assertAlmostEqual(turn, 60.0, delta=8.0)

  def test_dense_noise_is_not_a_hairpin(self):
    pts = [(i * 1.0, 0.3 * (-1) ** i) for i in range(200)]     # 0.6 m zig-zag every metre
    k, _ = OF.curve_stats(pts)
    self.assertLess(k, 0.01)

  def test_curve_score_follows_lateral_accel(self):
    ctx = lambda r: OF.WayContext(max_curvature=1.0 / r, turn_deg=30)
    hw = {"highway": "primary", "maxspeed": "45 mph"}           # 20.1 m/s
    easy, _ = OF.maneuver_simplicity(hw, 1000, ctx(1000.0))       # 0.4 m/s^2
    mid, _ = OF.maneuver_simplicity(hw, 1000, ctx(200.0))         # 2.0 m/s^2
    hard, _ = OF.maneuver_simplicity(hw, 1000, ctx(110.0))        # 3.7 m/s^2
    self.assertEqual(easy, 100)
    self.assertTrue(20 < mid < 100)
    self.assertLess(hard, 20)

  def test_corners_score_as_turns_not_as_impossible_curves(self):
    score, _ = OF.maneuver_simplicity({"highway": "residential"}, 300, OF.WayContext(max_curvature=1 / 10.0))
    self.assertEqual(score, OF.TIGHT_CORNER_SCORE)
    score, _ = OF.maneuver_simplicity({"highway": "primary", "maxspeed": "45 mph"}, 300,
                                      OF.WayContext(max_curvature=1 / 30.0))   # 13 m/s^2 at 45 mph
    self.assertEqual(score, OF.TIGHT_CORNER_SCORE)
    self.assertTrue(OF.is_corner(20.0, 1 / 30.0))
    self.assertFalse(OF.is_corner(20.0, 1 / 500.0))


class TestLaneChange(unittest.TestCase):
  def test_ordering(self):
    s = lambda t: OF.lane_change_simplicity(t)[0]
    simple = s({"highway": "secondary", "lanes": "2"})
    wide = s({"highway": "motorway", "lanes": "5", "oneway": "yes"})
    ramp = s({"highway": "motorway_link"})
    turny = s({"highway": "primary", "lanes": "4", "turn:lanes:forward": "left|through|through;right"})
    drop = s({"highway": "primary", "turn:lanes": "through|merge_to_left"})
    self.assertGreater(simple, wide)
    self.assertGreater(simple, ramp)
    self.assertGreater(simple, turny)
    self.assertGreater(simple, drop)
    self.assertLess(s({"highway": "primary", "junction": "roundabout"}), 50)

  def test_confidence_reflects_tagging(self):
    self.assertLess(OF.lane_change_simplicity({"highway": "secondary"})[1],
                    OF.lane_change_simplicity({"highway": "secondary", "lanes": "2", "turn:lanes": "left|through"})[1])


class TestJunctions(unittest.TestCase):
  """   A(1)───2───3(B)        main road: way 1 = [1,2,3]
              │              side road: way 2 = [2,4] (stop sign on 2, the junction)
              4              way 3 = [3,5] continues the main road end-to-end at 3
  """
  def ways(self):
    return [(np.array([1, 2, 3]), "primary"), (np.array([2, 4]), "residential"), (np.array([3, 5]), "primary")]

  def ctx(self, i, controls):
    ways = self.ways()
    table = OF.junction_table(ways)
    ids = ways[i][0]
    return OF.way_context(ids, ways[i][1], controls, table.lookup(ids), (0.0, 0.0))

  def test_valence(self):
    table = OF.junction_table(self.ways())
    self.assertEqual(list(table.ids), [2])          # 3 is a road continuing, not a junction

  def test_stop_on_junction_counts_for_the_minor_road_only(self):
    main = self.ctx(0, {2: OF.STOP})
    side = self.ctx(1, {2: OF.STOP})
    self.assertEqual(main.controls[OF.STOP], 0)
    self.assertEqual(main.junctions, 1.0)                      # interior junction, uncontrolled for the main road
    self.assertEqual(side.controls[OF.STOP], OF.ENDPOINT_SHARE)  # on the side road's end node

  def test_signal_counts_for_both(self):
    self.assertEqual(self.ctx(0, {2: OF.SIGNAL}).controls[OF.SIGNAL], 1.0)
    self.assertEqual(self.ctx(1, {2: OF.SIGNAL}).controls[OF.SIGNAL], OF.ENDPOINT_SHARE)

  def test_ramp_meeting_motorway_is_not_cross_traffic(self):
    ways = [(np.array([1, 2, 3]), "motorway"), (np.array([2, 9]), "motorway_link")]
    table = OF.junction_table(ways)
    ctx = OF.way_context(ways[0][0], "motorway", {}, table.lookup(ways[0][0]), (0, 0))
    self.assertEqual(ctx.junctions, 0)

  def test_traffic_control_ordering(self):
    tc = lambda ctx: OF.traffic_control({"highway": "primary"}, 1000, ctx)[0]
    clear = tc(OF.WayContext())
    signals = tc(OF.WayContext(controls=[2, 0, 0, 0, 0, 0, 0, 0]))
    allway = tc(OF.WayContext(controls=[0, 0, 0, 2, 0, 0, 0, 0]))
    self.assertEqual(clear, 100)
    self.assertGreater(signals, allway)


def _write_network_pbf(path: str) -> None:
  """A signalled crossroads with a stop-controlled side street and a rail crossing."""
  import osmium
  N, W = osmium.osm.mutable.Node, osmium.osm.mutable.Way
  lon0, lat0 = 9.52, 47.14
  d = 0.002
  w = osmium.SimpleWriter(path)
  try:
    w.add_node(N(id=1, location=(lon0 - d, lat0)))
    w.add_node(N(id=2, location=(lon0, lat0), tags={"highway": "traffic_signals"}))
    w.add_node(N(id=3, location=(lon0 + d, lat0), tags={"railway": "level_crossing"}))
    w.add_node(N(id=4, location=(lon0 + 2 * d, lat0)))
    w.add_node(N(id=5, location=(lon0, lat0 + d)))
    w.add_node(N(id=6, location=(lon0, lat0 - d)))
    w.add_node(N(id=7, location=(lon0 + 2 * d, lat0 + d), tags={"highway": "stop"}))
    w.add_node(N(id=8, location=(lon0 + 2 * d, lat0 + 2 * d)))
    w.add_way(W(id=20, nodes=[1, 2, 3, 4], tags={"highway": "primary", "maxspeed": "35 mph", "lanes": "4"}))
    w.add_way(W(id=21, nodes=[5, 2, 6], tags={"highway": "secondary"}))
    w.add_way(W(id=22, nodes=[4, 7, 8], tags={"highway": "residential"}))
  finally:
    w.close()


@unittest.skipUnless(X.HAVE_OSMIUM, "pyosmium not installed")
class TestEndToEnd(unittest.TestCase):
  def test_controls_and_junctions_reach_the_sidecar(self):
    with tempfile.TemporaryDirectory() as d:
      pbf = os.path.join(d, "n.osm.pbf")
      out = os.path.join(d, "seed.jsonl")
      _write_network_pbf(pbf)
      X.run((9.52, 47.14), 3, out, emit=lambda k, p: None, stop=threading.Event(), pbf_paths=[pbf])
      rows = {r[M.F["id"]]: r for r in M.load_map(os.path.join(d, "seed.map.json"))["ways"]}
      main, cross, side = rows[20][M.F["attrs"]], rows[21][M.F["attrs"]], rows[22][M.F["attrs"]]
      self.assertEqual(main.get("signal"), 1.0)
      self.assertEqual(main.get("rail_crossing"), 1.0)
      self.assertEqual(cross.get("signal"), 1.0)
      self.assertEqual(side.get("stop"), 1.0)
      self.assertEqual(main["speed_mph"], 35)
      tc = M.FACTORS.index("traffic_control")
      self.assertLess(rows[20][M.F["f"]][tc][0], 100)
      self.assertGreater(rows[21][M.F["f"]][tc][0], rows[20][M.F["f"]][tc][0])   # rail crossing costs more


if __name__ == "__main__":
  unittest.main()
