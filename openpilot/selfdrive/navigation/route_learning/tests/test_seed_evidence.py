"""On-car seed evidence: route ↔ seeded road matching and aggregation."""
from __future__ import annotations

import os
import pathlib
import tempfile
import time
import unittest

import numpy as np

from openpilot.selfdrive.navigation.route_learning import map_data as M
from openpilot.selfdrive.navigation.route_learning import seed_evidence as SE
from openpilot.selfdrive.navigation.route_learning.schema import FactorPrior

LAT = 41.88
KX = 111_320.0 * np.cos(np.radians(LAT))


def _line(x0, y0, x1, y1, n=20):
  """lon/lat polyline from local metres around (-87.65, 41.88)."""
  xs, ys = np.linspace(x0, x1, n), np.linspace(y0, y1, n)
  return [v for x, y in zip(xs, ys) for v in (-87.65 + x / KX, LAT + y / SE.KY)]


def _factors(score, conf=80):
  return {n: FactorPrior(score, conf) for n in M.FACTORS}


def _write(folder: pathlib.Path, name: str, rows: list[list]) -> pathlib.Path:
  folder.mkdir(parents=True, exist_ok=True)
  p = folder / f"{name}.map.json"
  M.write_map(p, M.build_map_doc(f"{name}.jsonl", {"record_count": 0}, rows, name))
  return p


def _route(x0, y0, x1, y1):
  return np.array(_line(x0, y0, x1, y1, 50)).reshape(-1, 2)


class TestProvider(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = pathlib.Path(self.tmp.name)
    # East-west avenue (two-way, score 90) from x=0..2000 at y=0; a one-way
    # northbound street (score 30) at x=3000; an excluded road at y=500.
    self.map = _write(self.root / "set", "Testshire", [
      M.way_row(1, "primary", False, 2000, _factors(90), _line(0, 0, 2000, 0)),
      M.way_row(2, "residential", True, 1000, _factors(30), _line(3000, 0, 3000, 1000)),
      M.way_row(3, "secondary", False, 1000, _factors(10), _line(0, 500, 1000, 500)),
    ])
    doc = M.load_map(self.map)
    doc["ways"][2][M.F["x"]] = 1
    M.write_map(self.map, doc)
    self.p = SE.SeedEvidenceProvider(self.root)

  def tearDown(self):
    self.tmp.cleanup()

  def test_full_match_reports_the_seeded_values(self):
    ev = self.p.evidence({}, _route(100, 5, 1900, 5))           # 5 m off the centreline
    self.assertEqual(set(ev), set(M.FACTORS))
    self.assertAlmostEqual(ev["road_layout"].value, 90)
    self.assertAlmostEqual(ev["road_layout"].confidence, 0.8, delta=0.02)
    self.assertEqual(self.p.last_stats["matched"], self.p.last_stats["samples"])

  def test_two_way_road_matches_both_directions(self):
    self.assertTrue(self.p.evidence({}, _route(1900, 0, 100, 0)))

  def test_one_way_road_only_matches_forwards(self):
    self.assertAlmostEqual(self.p.evidence({}, _route(3000, 50, 3000, 950))["road_layout"].value, 30)
    self.assertEqual(self.p.evidence({}, _route(3000, 950, 3000, 50)), {})

  def test_far_or_perpendicular_routes_do_not_match(self):
    self.assertEqual(self.p.evidence({}, _route(100, 60, 1900, 60)), {})      # 60 m away
    crossing = self.p.evidence({}, _route(1000, -400, 1000, 400))            # crosses the avenue at right angles
    self.assertLess(crossing.get("road_layout", SE.FactorEvidence(0, 0)).confidence, 0.1)

  def test_excluded_roads_count_as_no_evidence(self):
    self.assertEqual(self.p.evidence({}, _route(100, 500, 900, 500)), {})

  def test_partial_coverage_scales_confidence(self):
    ev = self.p.evidence({}, _route(0, 0, 4000, 0))      # first half on the avenue, then nothing
    self.assertAlmostEqual(ev["road_layout"].value, 90)
    self.assertAlmostEqual(ev["road_layout"].confidence, 0.8 * 0.5, delta=0.05)

  def test_cache_is_rebuilt_after_an_edit(self):
    self.p.evidence({}, _route(100, 0, 1900, 0))
    M.save_edits(self.map, {"1": {"set": {"road_layout": [20, 100]}}})
    st = self.map.stat()
    os.utime(self.map, (st.st_atime, st.st_mtime + 2))   # coarse-mtime filesystems
    self.p._scanned = 0                                   # skip the 60 s rescan hold-off
    self.assertAlmostEqual(self.p.evidence({}, _route(100, 0, 1900, 0))["road_layout"].value, 20)
    fresh = SE.SeedEvidenceProvider(self.root)            # and a cold start reads the new cache
    self.assertAlmostEqual(fresh.evidence({}, _route(100, 0, 1900, 0))["road_layout"].value, 20)

  def test_no_seed_folder_or_bad_files_never_raise(self):
    self.assertEqual(SE.SeedEvidenceProvider(self.root / "missing").evidence({}, _route(0, 0, 100, 0)), {})
    (self.root / "set" / "Broken.map.json").write_text("{not json")
    self.p._scanned = 0
    self.assertTrue(self.p.evidence({}, _route(100, 0, 1900, 0)))
    self.assertEqual(self.p.evidence({}, np.zeros((0, 2))), {})
    self.assertEqual(self.p.evidence({}, "garbage"), {})

  def test_prewarm_builds_caches(self):
    t = self.p.prewarm()
    t.join(10)
    self.assertTrue(any(self.p.cache_dir.glob("*.npz")))

  def test_only_overlapping_files_are_loaded(self):
    _write(self.root / "far", "Farshire", [M.way_row(9, "primary", False, 1000, _factors(50),
                                                     [10.0, 50.0, 10.01, 50.0])])
    self.p._scanned = 0
    self.p.evidence({}, _route(100, 0, 1900, 0))
    self.assertEqual(self.p.last_stats["files"], 1)


class TestResample(unittest.TestCase):
  def test_spacing_and_heading(self):
    pts, heading = SE.resample(np.array(_line(0, 0, 1000, 0, 3)).reshape(-1, 2))
    self.assertEqual(len(pts), 41)
    self.assertTrue(np.allclose(heading, np.pi / 2))      # due east

  def test_degenerate_input(self):
    self.assertEqual(len(SE.resample(np.zeros((1, 2)))[0]), 0)
    self.assertEqual(len(SE.resample(np.zeros((3, 2)))[0]), 0)


if __name__ == "__main__":
  unittest.main()
