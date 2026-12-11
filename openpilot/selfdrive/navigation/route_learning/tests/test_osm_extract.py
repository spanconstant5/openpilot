"""osm_extract tests: region choice, progress model, and (when pyosmium is
installed) an end-to-end parse of a generated PBF.  stdlib unittest."""
from __future__ import annotations

import json
import os
import pathlib
import tempfile
import threading
import unittest

from openpilot.selfdrive.navigation.route_learning import osm_extract as X


def _square(w, s, e, n):
  return {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}


def _feature(rid, geom, parent=None, comment=None):
  props = {"id": rid, "name": rid, "parent": parent,
           "urls": {"pbf": f"https://example.invalid/{rid}.osm.pbf"}}
  if comment:
    props["comment"] = comment
  return {"type": "Feature", "properties": props, "geometry": geom}


# continent ⊃ country ⊃ {state-a | state-b}; a grouping extract overlaps all.
INDEX = {"features": [
  _feature("continent", _square(-20, -20, 20, 20)),
  _feature("country", _square(-10, -10, 10, 10), parent="continent"),
  _feature("country/state-a", _square(-10, -10, 0, 0), parent="country"),
  _feature("country/state-b", _square(0, -10, 10, 0), parent="country"),
  _feature("country-group", _square(-12, -12, 12, 1), parent="country",
           comment="See list of states under Country."),
]}


class TestRegions(unittest.TestCase):
  def setUp(self):
    self.regions = X.parse_index(INDEX)

  def ids(self, center, radius_km):
    return [r.id for r in X.pick_regions(self.regions, center, radius_km)]

  def test_grouping_extract_flagged_by_comment(self):
    flagged = {r.id for r in self.regions if r.is_group}
    self.assertEqual(flagged, {"country-group"})

  def test_interior_point_picks_smallest_region(self):
    self.assertEqual(self.ids((-5.0, -5.0), 10), ["country/state-a"])

  def test_border_circle_picks_both_neighbours(self):
    self.assertEqual(self.ids((-0.05, -5.0), 20), ["country/state-a", "country/state-b"])

  def test_rim_point_only_in_ancestor_is_ignored(self):
    # Centre in state-a near its north edge; the rim pokes into the part of
    # "country"/"continent" not covered by any state (think: open water).
    self.assertEqual(self.ids((-5.0, -0.05), 30), ["country/state-a"])

  def test_point_outside_everything_returns_nothing(self):
    self.assertEqual(self.ids((100.0, 50.0), 10), [])


class TestProgressModel(unittest.TestCase):
  def _progress(self):
    p = X.RunProgress()
    dl = p.add("dl", "d", 1_000_000)
    pa = p.add("parse", "p", 1_000_000, units_total=1e6)
    # 10 s of downloading at 50 kB/s; 2 s of parsing at 100k units/s.
    dl.session_bytes = dl.bytes_done = 500_000
    dl.active_s = 10.0
    pa.units_done, pa.active_s = 2e5, 2.0
    return p, dl, pa

  def test_eta_is_the_bottleneck_not_the_sum(self):
    p, dl, pa = self._progress()
    # download: 500 kB left / 50 kB/s = 10 s; parse: 800k / 100k/s = 8 s → 10 s.
    self.assertAlmostEqual(p.eta_s(), 10.0)
    pa.units_done, pa.active_s = 2e5, 20.0       # parse capacity drops to 10k/s
    self.assertAlmostEqual(p.eta_s(), 80.0)

  def test_fraction_is_elapsed_over_elapsed_plus_eta_and_monotonic(self):
    p, dl, pa = self._progress()
    p.t0 = __import__("time").time() - 10.0
    self.assertAlmostEqual(p.fraction(), 0.5, places=2)
    pa.active_s = 200.0                          # ETA balloons …
    self.assertAlmostEqual(p.fraction(), 0.5, places=2)   # … bar holds, never retreats
    p.complete()
    self.assertEqual(p.fraction(), 1.0)

  def test_unmeasured_stage_holds_the_bar_instead_of_guessing(self):
    p = X.RunProgress()
    p.add("dl", "d", 1_000_000)
    p.t0 -= 5.0
    self.assertIsNone(p.eta_s())
    self.assertEqual(p.fraction(), 0.0)

  def test_parse_cost_weights_way_bytes(self):
    mb = 1 << 20
    sec = X.PbfSections(size=100 * mb, way_start=70 * mb, rel_start=96 * mb, exact=True)
    c = X.ParseCost(sec)
    # Prior ratio before anything is measured.
    self.assertAlmostEqual(c.units(), 70 * mb + X.ParseCost.PRIOR_WAY_RATIO * 26 * mb + 4 * mb)
    c.add(0, 70 * mb, 1.0)            # nodes: 70 MiB/s
    c.add(70 * mb, 80 * mb, 1.0)      # ways: 10 MiB/s  → 7x per byte
    self.assertAlmostEqual(c.ratio(), 7.0, places=3)
    # Done/total in units tracks time: 2 s spent; remaining ways 16 MiB at
    # 10 MiB/s = 1.6 s, relations 4 MiB at 70 MiB/s ≈ 0.057 s.
    frac = c.units(80 * mb) / c.units()
    self.assertAlmostEqual(frac, 2.0 / (2.0 + 1.6 + 4 / 70), places=3)

  def test_units_monotonic_in_offset(self):
    sec = X.PbfSections(size=1000, way_start=600, rel_start=950, exact=True)
    c = X.ParseCost(sec)
    vals = [c.units(o) for o in range(0, 1001, 50)]
    self.assertEqual(vals, sorted(vals))


class TestServiceFilter(unittest.TestCase):
  def test_parking_aisles_driveways_drive_throughs_dropped(self):
    from openpilot.selfdrive.navigation.route_learning.osm_seed import is_seedable
    for sub in ("parking_aisle", "driveway", "drive-through"):
      self.assertFalse(is_seedable({"highway": "service", "service": sub}), sub)
    self.assertTrue(is_seedable({"highway": "service", "service": "alley"}))
    self.assertTrue(is_seedable({"highway": "service"}))
    self.assertTrue(is_seedable({"highway": "residential", "service": "driveway"}))
    self.assertFalse(is_seedable({"highway": "footway"}))


EXPECTED_IDS = [10, 12, 15]   # living_street, oneway primary, service=alley
EXPECTED_RECORDS = 5          # 2 + 1 + 2


def _write_test_pbf(path: str, extra_nodes: int = 0):
  """Small sorted PBF around (9.52, 47.14).  ``extra_nodes`` pads the node
  section (far away, untagged) so the file spans many blobs."""
  import osmium
  w = osmium.SimpleWriter(path)
  try:
    lon0, lat0 = 9.52, 47.14
    N = osmium.osm.mutable.Node
    W = osmium.osm.mutable.Way
    w.add_node(N(id=1, location=(lon0, lat0)))
    w.add_node(N(id=2, location=(lon0 + 0.002, lat0)))
    w.add_node(N(id=3, location=(lon0 + 1.0, lat0)))      # ~76 km east
    w.add_node(N(id=4, location=(lon0 + 1.002, lat0)))
    w.add_node(N(id=5, location=(lon0, lat0 + 0.002)))
    w.add_node(N(id=6, location=(lon0 - 0.002, lat0)))
    for i in range(extra_nodes):
      w.add_node(N(id=100 + i, location=(lon0 + 2 + (i % 1000) * 1e-4, lat0 + (i // 1000) * 1e-4)))
    w.add_way(W(id=10, nodes=[1, 2], tags={"highway": "living_street"}))
    w.add_way(W(id=11, nodes=[3, 4], tags={"highway": "motorway"}))           # outside
    w.add_way(W(id=12, nodes=[1, 5], tags={"highway": "primary", "oneway": "yes"}))
    w.add_way(W(id=13, nodes=[2, 5], tags={"highway": "footway"}))            # not drivable
    w.add_way(W(id=14, nodes=[1, 6], tags={"highway": "service", "service": "parking_aisle"}))
    w.add_way(W(id=15, nodes=[5, 6], tags={"highway": "service", "service": "alley"}))
  finally:
    w.close()


@unittest.skipUnless(X.HAVE_OSMIUM, "pyosmium not installed")
class TestEndToEnd(unittest.TestCase):
  _write_pbf = staticmethod(_write_test_pbf)

  def test_parse_writes_only_in_radius_drivable_ways(self):
    with tempfile.TemporaryDirectory() as d:
      pbf = os.path.join(d, "t.osm.pbf")
      out = os.path.join(d, "seed.jsonl")
      self._write_pbf(pbf)
      sec = X.scan_sections(pathlib.Path(pbf))
      self.assertTrue(sec.exact)
      self.assertLess(sec.way_start, sec.size)
      events = []
      n = X.run((9.52, 47.14), 5, out, emit=lambda k, p: events.append((k, p)),
                stop=threading.Event(), pbf_paths=[pbf])
      lines = pathlib.Path(out).read_text().splitlines()
      header, recs = json.loads(lines[0]), [json.loads(x) for x in lines[1:]]
      self.assertEqual(n, EXPECTED_RECORDS)
      self.assertEqual(header["record_count"], EXPECTED_RECORDS)
      self.assertEqual(header["source"], "geofabrik")
      self.assertEqual(sorted({r["osm_way_id"] for r in recs}), EXPECTED_IDS)
      self.assertTrue(all(r["length_m"] > 100 for r in recs))
      stats = [p for k, p in events if k == "stats"]
      self.assertEqual(stats[-1]["phase"], "done")
      self.assertAlmostEqual(stats[-1]["frac"], 1.0)
      fracs = [s["frac"] for s in stats]
      self.assertEqual(fracs, sorted(fracs))       # bar never moves backwards
      self.assertFalse(os.path.exists(out + ".tmp"))

  def test_cancel_raises_and_leaves_no_output(self):
    with tempfile.TemporaryDirectory() as d:
      pbf = os.path.join(d, "t.osm.pbf")
      out = os.path.join(d, "seed.jsonl")
      self._write_pbf(pbf)
      stop = threading.Event()
      stop.set()
      with self.assertRaises(X.Cancelled):
        X.run((9.52, 47.14), 5, out, emit=lambda k, p: None, stop=stop, pbf_paths=[pbf])
      self.assertFalse(os.path.exists(out))


class _PbfServer:
  """Local HTTP server for a PBF: HEAD, Range, throttled body, and an
  optional dropped connection halfway through the first GET."""

  def __init__(self, data: bytes, drop_first: bool):
    import http.server
    import time as _time
    self.data, self.requests = data, []
    outer = self

    class H(http.server.BaseHTTPRequestHandler):
      def log_message(self, *a):
        pass

      def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(outer.data)))
        self.end_headers()

      def do_GET(self):
        rng = self.headers.get("Range")
        outer.requests.append(rng)
        start = int(rng.split("=")[1].split("-")[0]) if rng else 0
        body = outer.data[start:]
        self.send_response(206 if rng else 200)
        if rng:
          self.send_header("Content-Range", f"bytes {start}-{len(outer.data) - 1}/{len(outer.data)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        cut = len(body) // 2 if (drop_first and len(outer.requests) == 1) else len(body)
        for i in range(0, cut, 8192):
          self.wfile.write(body[i:min(i + 8192, cut)])
          self.wfile.flush()
          _time.sleep(0.003)   # slower than the parser → download and parse overlap

    self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/t.osm.pbf"
    threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

  def close(self):
    self.httpd.shutdown()
    self.httpd.server_close()


@unittest.skipUnless(X.HAVE_OSMIUM, "pyosmium not installed")
class TestStreaming(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    d = self.tmp.name
    self._old_cache = os.environ.get("OSM_SEED_CACHE")
    os.environ["OSM_SEED_CACHE"] = os.path.join(d, "cache")
    src = os.path.join(d, "src.osm.pbf")
    _write_test_pbf(src, extra_nodes=60_000)     # several node blobs
    self.data = pathlib.Path(src).read_bytes()
    self.out = os.path.join(d, "seed.jsonl")
    self.dest = pathlib.Path(d, "cache", "t.osm.pbf")

  def tearDown(self):
    if self._old_cache is None:
      os.environ.pop("OSM_SEED_CACHE", None)
    else:
      os.environ["OSM_SEED_CACHE"] = self._old_cache
    self.tmp.cleanup()

  def _check_output(self, n):
    lines = pathlib.Path(self.out).read_text().splitlines()
    self.assertEqual(n, EXPECTED_RECORDS)
    self.assertEqual(sorted({json.loads(x)["osm_way_id"] for x in lines[1:]}), EXPECTED_IDS)
    self.assertEqual(self.dest.read_bytes(), self.data)          # promoted intact
    self.assertFalse(self.dest.with_name("t.osm.pbf.part").exists())

  def test_parses_while_downloading_and_survives_a_dropped_connection(self):
    srv = _PbfServer(self.data, drop_first=True)
    events = []
    try:
      n = X.run((9.52, 47.14), 5, self.out, emit=lambda k, p: events.append((k, p)),
                stop=threading.Event(), pbf_urls=[("t", srv.url)])
    finally:
      srv.close()
    self._check_output(n)
    self.assertIsNone(srv.requests[0])
    self.assertTrue(srv.requests[1].startswith("bytes="))       # resumed via Range
    self.assertTrue(any(k == "log" and "reconnecting" in p for k, p in events))
    overlapped = [p for k, p in events if k == "stats"
                  and any(s[0] == "dl" and not s[4] for s in p["steps"])
                  and any(s[0] == "parse" and s[2] > 0 for s in p["steps"])]
    self.assertTrue(overlapped, "parser never ran while the download was in progress")
    fracs = [p["frac"] for k, p in events if k == "stats"]
    self.assertEqual(fracs, sorted(fracs))
    self.assertEqual(fracs[-1], 1.0)

  def test_cancel_keeps_partial_download_and_next_run_resumes(self):
    srv = _PbfServer(self.data, drop_first=False)
    stop = threading.Event()

    def emit(kind, p):
      if kind == "stats" and any(s[0] == "dl" and s[2] > len(self.data) // 3 for s in p["steps"]):
        stop.set()
    try:
      with self.assertRaises(X.Cancelled):
        X.run((9.52, 47.14), 5, self.out, emit=emit, stop=stop, pbf_urls=[("t", srv.url)])
      part = self.dest.with_name("t.osm.pbf.part")
      self.assertTrue(part.exists())
      kept = part.stat().st_size
      self.assertGreater(kept, 0)
      self.assertFalse(os.path.exists(self.out))
      n = X.run((9.52, 47.14), 5, self.out, emit=lambda k, p: None,
                stop=threading.Event(), pbf_urls=[("t", srv.url)])
    finally:
      srv.close()
    self._check_output(n)
    self.assertEqual(srv.requests[-1], f"bytes={kept}-")


if __name__ == "__main__":
  unittest.main()
