"""County split, map sidecars, edit/save round-trip and the editor server."""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import tempfile
import threading
import unittest

from openpilot.selfdrive.navigation.route_learning import counties as C
from openpilot.selfdrive.navigation.route_learning import map_data as M
from openpilot.selfdrive.navigation.route_learning import map_server as S
from openpilot.selfdrive.navigation.route_learning import osm_extract as X
from openpilot.selfdrive.navigation.route_learning.tests.test_osm_extract import (
  EXPECTED_IDS, EXPECTED_RECORDS,
)


def _square(x0, y0, x1, y1):
  return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


class TestCountyIndex(unittest.TestCase):
  def setUp(self):
    self.west = C.county_from_rings("West", "r1", [_square(0, 0, 1, 1)])
    # East has a hole where an independent city sits.
    self.east = C.county_from_rings("East", "r2", [_square(1, 0, 2, 1), _square(1.4, 0.4, 1.6, 0.6)])
    self.city = C.county_from_rings("City", "w3", [_square(1.4, 0.4, 1.6, 0.6)])
    self.idx = C.CountyIndex([self.west, self.east, self.city], (-0.5, -0.5, 2.5, 1.5), cell_deg=0.01)

  def name(self, lon, lat):
    c = self.idx.lookup(lon, lat)
    return c.name if c else None

  def test_interior_points(self):
    self.assertEqual(self.name(0.5, 0.5), "West")
    self.assertEqual(self.name(1.2, 0.8), "East")

  def test_hole_belongs_to_the_city_not_the_county(self):
    self.assertEqual(self.name(1.5, 0.5), "City")
    self.assertFalse(self.east.contains(1.5, 0.5))

  def test_outside_everything(self):
    self.assertIsNone(self.name(2.4, 1.4))

  def test_point_just_outside_coast_snaps_to_neighbour(self):
    self.assertEqual(self.name(-0.015, 0.5), "West")

  def test_grid_agrees_with_exact_test(self):
    import random
    rnd = random.Random(1)
    for _ in range(2000):
      lon, lat = rnd.uniform(0.02, 1.98), rnd.uniform(0.02, 0.98)
      if min(abs(lon - 1), abs(lon - 1.4), abs(lon - 1.6), abs(lat - 0.4), abs(lat - 0.6)) < 0.02:
        continue  # within a cell of a boundary
      exact = next(c.name for c in (self.city, self.west, self.east) if c.contains(lon, lat))
      self.assertEqual(self.name(lon, lat), exact, (lon, lat))


class TestChainRings(unittest.TestCase):
  def test_ways_in_any_order_and_direction_close(self):
    loc = {1: (0, 0), 2: (1, 0), 3: (1, 1), 4: (0, 1)}
    rings, gap, perim = C.chain_rings([[3, 2], [1, 2], [3, 4, 1]], loc)
    self.assertEqual(len(rings), 1)
    self.assertEqual(gap, 0.0)
    self.assertEqual(rings[0][0], rings[0][-1])
    self.assertGreater(perim, 0)

  def test_missing_way_is_bridged_and_measured(self):
    loc = {1: (0, 0), 2: (0.01, 0), 3: (0.01, 0.01), 4: (0, 0.01)}
    rings, gap, perim = C.chain_rings([[1, 2, 3], [4, 1]], loc)   # 3-4 edge clipped away
    self.assertEqual(len(rings), 1)
    self.assertAlmostEqual(gap, C._dist_m((0.01, 0.01), (0, 0.01)), delta=1)

  def test_safe_filename(self):
    self.assertEqual(C.safe_filename('St. Mary\'s / "Test"'), "St. Mary's _ _Test_")
    self.assertEqual(C.safe_filename("..."), "county")


def _write_county_pbf(path: str) -> None:
  """The end-to-end road PBF plus two counties split at lon 9.52+0.001:
  'Westshire' as a boundary relation, 'Eastham' as a closed boundary way."""
  import osmium
  from openpilot.selfdrive.navigation.route_learning.tests import test_osm_extract as T
  roads = path + ".roads.pbf"
  T._write_test_pbf(roads)
  N, W, R = osmium.osm.mutable.Node, osmium.osm.mutable.Way, osmium.osm.mutable.Relation
  lon0, lat0, mid = 9.52, 47.14, 9.521
  nodes = [(n.id, (n.location.lon, n.location.lat)) for n in osmium.FileProcessor(roads, osmium.osm.NODE)]
  ways = [(x.id, [n.ref for n in x.nodes], dict(x.tags)) for x in osmium.FileProcessor(roads, osmium.osm.WAY)]
  w = osmium.SimpleWriter(path)
  try:
    for nid, loc in nodes:
      w.add_node(N(id=nid, location=loc))
    corners = {9001: (lon0 - 0.05, lat0 - 0.05), 9002: (mid, lat0 - 0.05), 9003: (mid, lat0 + 0.05),
               9004: (lon0 - 0.05, lat0 + 0.05), 9005: (lon0 + 0.05, lat0 - 0.05), 9006: (lon0 + 0.05, lat0 + 0.05)}
    for nid, loc in corners.items():
      w.add_node(N(id=nid, location=loc))
    for wid, refs, tags in ways:
      w.add_way(W(id=wid, nodes=refs, tags=tags))
    w.add_way(W(id=9101, nodes=[9001, 9002, 9003]))
    w.add_way(W(id=9102, nodes=[9003, 9004, 9001]))
    w.add_way(W(id=9103, nodes=[9002, 9005, 9006, 9003, 9002],
                tags={"boundary": "administrative", "admin_level": "6", "name": "Eastham"}))
    w.add_relation(R(id=9201, members=[("w", 9101, "outer"), ("w", 9102, "outer")],
                     tags={"type": "boundary", "boundary": "administrative", "admin_level": "6",
                           "name": "Westshire"}))
  finally:
    w.close()
  os.remove(roads)


@unittest.skipUnless(X.HAVE_OSMIUM, "pyosmium not installed")
class TestCountySplitEndToEnd(unittest.TestCase):
  def test_read_counties_relation_and_closed_way(self):
    with tempfile.TemporaryDirectory() as d:
      pbf = os.path.join(d, "c.osm.pbf")
      _write_county_pbf(pbf)
      found = {c.name: c for c in C.read_counties(pbf)}
      self.assertEqual(set(found), {"Westshire", "Eastham"})
      self.assertEqual(found["Westshire"].osm_id, "r9201")
      self.assertEqual(found["Eastham"].osm_id, "w9103")
      self.assertTrue(found["Westshire"].contains(9.50, 47.14))
      self.assertTrue(found["Eastham"].contains(9.53, 47.14))
      # cache round-trip
      again = C.load_counties_cached(pbf, d)
      self.assertEqual(sorted(c.name for c in again), ["Eastham", "Westshire"])
      self.assertTrue(pathlib.Path(d, "c.osm.pbf.counties.json").exists())

  def test_run_splits_by_county_and_writes_sidecars(self):
    with tempfile.TemporaryDirectory() as d:
      pbf = os.path.join(d, "c.osm.pbf")
      out = os.path.join(d, "set")
      _write_county_pbf(pbf)
      n = X.run((9.52, 47.14), 5, out, emit=lambda k, p: None, stop=threading.Event(), pbf_paths=[pbf])
      self.assertEqual(n, EXPECTED_RECORDS)
      index = json.loads(pathlib.Path(out, "index.json").read_text())
      self.assertEqual(index["format"], M.SEEDSET_FORMAT)
      by_name = {c["name"]: c for c in index["counties"]}
      self.assertEqual(sum(c["records"] for c in by_name.values()), EXPECTED_RECORDS)
      self.assertTrue(set(by_name) <= {"Westshire", "Eastham"})
      ids, bundle_ids = set(), set()
      for c in by_name.values():
        header, recs = M.read_bundle(pathlib.Path(out, c["bundle"]))
        self.assertEqual(header["osm_county"], c["name"])
        self.assertEqual(header["record_count"], len(recs))
        bundle_ids.add(header["bundle_id"])
        doc = M.load_map(pathlib.Path(out, c["map"]))
        self.assertEqual(doc["bundle"], c["bundle"])
        for row in doc["ways"]:
          coords = row[M.F["coords"]]
          self.assertGreaterEqual(len(coords), 4)
          self.assertEqual(len(coords) % 2, 0)
          ids.add(row[M.F["id"]])
        # sidecar regenerates the exact bundle records
        raw, count = M.encode_bundle(header, doc["ways"])
        self.assertEqual(count, len(recs))
        self.assertEqual([json.loads(x) for x in raw.decode().splitlines()[1:]], recs)
      self.assertEqual(sorted(ids), sorted(EXPECTED_IDS))
      # the PBF source carries all five OSM factors and their evidence
      doc = M.load_map(pathlib.Path(out, next(iter(by_name.values()))["map"]))
      self.assertTrue(all(sc is not None for r in doc["ways"] for sc in r[M.F["f"]]))
      self.assertTrue(all("speed_mph" in r[M.F["attrs"]] for r in doc["ways"]))
      self.assertEqual(len(bundle_ids), len(by_name), "county bundles need distinct bundle_ids")

  def test_single_file_output_still_gets_a_sidecar(self):
    with tempfile.TemporaryDirectory() as d:
      pbf = os.path.join(d, "c.osm.pbf")
      out = os.path.join(d, "seed.jsonl")
      _write_county_pbf(pbf)
      X.run((9.52, 47.14), 5, out, emit=lambda k, p: None, stop=threading.Event(), pbf_paths=[pbf])
      doc = M.load_map(os.path.join(d, "seed.map.json"))
      self.assertEqual(sorted(r[0] for r in doc["ways"]), sorted(EXPECTED_IDS))
      self.assertFalse(os.path.exists(os.path.join(d, "index.json")))


def _make_set(folder: pathlib.Path) -> pathlib.Path:
  """A tiny hand-made county set: two roads, one one-way."""
  from openpilot.selfdrive.navigation.route_learning.osm_seed import build_header_dict, way_priors_from_tags
  folder.mkdir(parents=True, exist_ok=True)
  rows, priors = [], []
  for wid, tags, coords in ((101, {"highway": "primary", "lanes": "4"}, [9.5, 47.1, 9.51, 47.1]),
                            (102, {"highway": "residential", "oneway": "yes"}, [9.5, 47.1, 9.5, 47.11])):
    ps = way_priors_from_tags(wid, tags, 800)
    priors.extend(ps)
    rows.append(M.way_row(wid, ps[0].highway, len(ps) == 1, 800, ps[0].factors, coords))
  header = build_header_dict((9.5, 47.1), 5, len(priors), 1_700_000_000, source="test")
  raw, _ = M.encode_bundle(header, rows)
  M.write_bundle_bytes(folder / "Testshire.jsonl", raw)
  M.write_map(folder / "Testshire.map.json", M.build_map_doc("Testshire.jsonl", header, rows, "Testshire"))
  return folder / "Testshire.map.json"


class TestEdits(unittest.TestCase):
  def test_edit_exclude_reset_round_trip(self):
    with tempfile.TemporaryDirectory() as d:
      mp = _make_set(pathlib.Path(d))
      orig_bytes = pathlib.Path(d, "Testshire.jsonl").read_bytes()
      orig = M.load_map(mp)["ways"][0][M.F["f"]]

      r = M.save_edits(mp, {"101": {"set": {"lane_markings": [90, 70]}}})
      self.assertEqual((r["changed"], r["edited"], r["records"]), (1, 1, 3))
      _, recs = M.read_bundle(pathlib.Path(d, "Testshire.jsonl"))
      lm = [x["factors"]["lane_markings"] for x in recs if x["osm_way_id"] == 101]
      self.assertEqual(lm, [{"score": 90, "confidence": 70}] * 2)        # both directions
      self.assertEqual(pathlib.Path(d, M.BACKUP_DIR, "Testshire.jsonl").read_bytes(), orig_bytes)

      r = M.save_edits(mp, {102: {"x": True}})
      self.assertEqual((r["records"], r["excluded"]), (2, 1))
      _, recs = M.read_bundle(pathlib.Path(d, "Testshire.jsonl"))
      self.assertNotIn(102, {x["osm_way_id"] for x in recs})

      r = M.save_edits(mp, {"101": {"reset": True}, "102": {"reset": True}})
      self.assertEqual((r["edited"], r["excluded"], r["records"]), (0, 0, 3))
      doc = M.load_map(mp)
      self.assertEqual(doc["ways"][0][M.F["f"]], orig)
      self.assertIsNone(doc["ways"][0][M.F["orig"]])
      # backup is still the very first version
      self.assertEqual(pathlib.Path(d, M.BACKUP_DIR, "Testshire.jsonl").read_bytes(), orig_bytes)

  def test_setting_values_back_to_osm_clears_edited_flag(self):
    with tempfile.TemporaryDirectory() as d:
      mp = _make_set(pathlib.Path(d))
      row = M.load_map(mp)["ways"][0]
      M.save_edits(mp, {"101": {"set": {"road_layout": [5, 95]}}})
      r = M.save_edits(mp, {"101": {"set": {"road_layout": row[M.F["f"]][0]}}})
      self.assertEqual(r["edited"], 0)

  def test_factor_can_be_cleared_and_restored(self):
    with tempfile.TemporaryDirectory() as d:
      mp = _make_set(pathlib.Path(d))
      M.save_edits(mp, {"101": {"set": {"lane_markings": None}}})
      _, recs = M.read_bundle(pathlib.Path(d, "Testshire.jsonl"))
      self.assertTrue(all("lane_markings" not in x["factors"] for x in recs if x["osm_way_id"] == 101))
      M.save_edits(mp, {"101": {"reset": True}})
      _, recs = M.read_bundle(pathlib.Path(d, "Testshire.jsonl"))
      self.assertTrue(all("lane_markings" in x["factors"] for x in recs if x["osm_way_id"] == 101))

  def test_v1_sidecars_are_upgraded_on_load(self):
    with tempfile.TemporaryDirectory() as d:
      p = pathlib.Path(d, "Old.map.json")
      p.write_text(json.dumps({"format": "route-learning-map-v1", "bundle": "Old.jsonl", "county": "Old",
                               "header": {"record_count": 2},
                               "fields": ["id", "hw", "oneway", "len", "rl", "rlc", "lm", "lmc", "ed", "x", "orig", "coords"],
                               "ways": [[7, "primary", 0, 100, 60, 95, 90, 70, 1, 0, [85, 95, 80, 60], [0, 0, 0, 0.001]]]}))
      doc = M.load_map(p)
      row = doc["ways"][0]
      self.assertEqual(row[M.F["f"]][:2], [[60, 95], [90, 70]])
      self.assertEqual(row[M.F["orig"]][:2], [[85, 95], [80, 60]])
      self.assertEqual(doc["factors"], M.FACTORS)

  def test_overall_matches_route_scorer_formula(self):
    f = [[100, 100], [50, 50], None, None, None]
    expect = (0.22 * 1.0 * 100 + 0.20 * 0.5 * 50) / (0.22 * 1.0 + 0.20 * 0.5)
    self.assertAlmostEqual(M.overall_score(f), expect)
    self.assertIsNone(M.overall_score([None] * 5))

  def test_invalid_edits_change_nothing(self):
    with tempfile.TemporaryDirectory() as d:
      mp = _make_set(pathlib.Path(d))
      before = mp.read_bytes()
      for bad in ({"101": {"set": {"road_layout": [150, 50]}}}, {"999": {"set": {"road_layout": [5, 5]}}},
                  {"abc": {}}, {"101": {"set": {"road_layout": ["high", 50]}}},
                  {"101": {"set": {"nonsense": [1, 1]}}}, {"101": {"set": {"road_layout": [1]}}},
                  {"101": {"set": {"road_layout": [50, 50]}}, "102": {"set": {"lane_markings": [-1, 50]}}}):
        with self.assertRaises(M.MapError):
          M.save_edits(mp, bad)
        self.assertEqual(mp.read_bytes(), before)


class TestServer(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = pathlib.Path(self.tmp.name)
    _make_set(self.root / "run1")
    self.srv = S.EditorServer(self.root).start()

  def tearDown(self):
    self.srv.stop()
    self.tmp.cleanup()

  def req(self, method, path, body=None, token=True, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=5)
    headers = {"Host": host or f"127.0.0.1:{self.srv.port}"}
    if token:
      headers["X-Editor-Token"] = self.srv.token
    data = None
    if body is not None:
      data = json.dumps(body).encode()
      headers["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=headers)
    r = conn.getresponse()
    out = r.status, r.read()
    conn.close()
    return out

  def test_state_lists_sets(self):
    code, body = self.req("GET", "/api/state")
    self.assertEqual(code, 200)
    st = json.loads(body)
    self.assertEqual([s["folder"] for s in st["sets"]], ["run1"])
    self.assertEqual(st["sets"][0]["files"][0]["path"], "run1/Testshire.map.json")

  def test_requires_token_and_local_host(self):
    self.assertEqual(self.req("GET", "/api/state", token=False)[0], 403)
    self.assertEqual(self.req("GET", "/api/state", host="evil.example:80")[0], 403)
    self.assertEqual(self.req("POST", "/api/save", {"path": "run1/Testshire.map.json",
                                                    "edits": {"101": {"set": {"road_layout": [1, 1]}}}}, token=False)[0], 403)
    self.assertEqual(self.req("GET", "/", host="evil.example")[0], 403)

  def test_path_traversal_refused(self):
    outside = self.root.parent / "outside.map.json"
    for p in ("../outside.map.json", str(outside), "run1/../../outside.map.json"):
      code, _ = self.req("GET", "/api/map?path=" + p)
      self.assertEqual(code, 403, p)
    self.assertEqual(self.req("GET", "/api/map?path=run1/Testshire.jsonl")[0], 403)

  def test_load_and_save(self):
    code, body = self.req("GET", "/api/map?path=run1/Testshire.map.json")
    self.assertEqual(code, 200)
    self.assertEqual(json.loads(body)["county"], "Testshire")
    code, body = self.req("POST", "/api/save", {"path": "run1/Testshire.map.json", "edits": {"101": {"set": {"road_layout": [12, 90]}}}})
    self.assertEqual(code, 200, body)
    self.assertEqual(json.loads(body)["edited"], 1)
    code, body = self.req("POST", "/api/save", {"path": "run1/Testshire.map.json", "edits": {"101": {"set": {"road_layout": [999, 90]}}}})
    self.assertEqual(code, 400)

  def test_viewer_served_with_csp(self):
    conn = http.client.HTTPConnection("127.0.0.1", self.srv.port, timeout=5)
    conn.request("GET", "/")
    r = conn.getresponse()
    self.assertEqual(r.status, 200)
    self.assertIn("connect-src 'self'", r.getheader("Content-Security-Policy"))
    self.assertIn(b"leaflet@1.9.4", r.read())
    conn.close()


class TestCli(unittest.TestCase):
  def test_negative_longitude_after_center_flag(self):
    from unittest import mock
    from openpilot.selfdrive.navigation.route_learning import osm_seed
    with mock.patch.object(osm_seed, "run_seed") as run_seed:
      osm_seed.main(["--center", "-87.65,41.88", "--radius-km", "1", "--out", "x.jsonl", "--source", "overpass"])
    self.assertEqual(run_seed.call_args.args[0], (-87.65, 41.88))

  def test_folder_vs_file_output(self):
    self.assertTrue(X.is_folder_output(r"C:\seeds\chicago"))
    self.assertFalse(X.is_folder_output("chicago.jsonl.zst"))
    self.assertFalse(X.is_folder_output("chicago.JSONL"))


if __name__ == "__main__":
  unittest.main()
