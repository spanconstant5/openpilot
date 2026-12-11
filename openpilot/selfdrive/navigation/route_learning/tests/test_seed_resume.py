"""IncrementalSeedWriter resume semantics (Overpass source).  stdlib unittest."""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from openpilot.selfdrive.navigation.route_learning.osm_seed import (
  BBox, IncrementalSeedWriter, build_header_dict, way_priors_from_tags,
)


def _priors(way_id: int):
  return way_priors_from_tags(way_id, {"highway": "residential"}, 120)   # 2 records


def _read(path: str) -> list[dict]:
  with open(path, "rb") as f:
    data = f.read()
  try:
    import zstandard
    if path.endswith(".zst"):
      data = zstandard.ZstdDecompressor().stream_reader(__import__("io").BytesIO(data)).read()
  except ImportError:
    pass
  return [json.loads(x) for x in data.decode().splitlines()]


class TestSeedResume(unittest.TestCase):
  A = (-87.65, 41.88)
  B1 = BBox(41.7, -87.8, 41.8, -87.7)
  B2 = BBox(41.8, -87.8, 41.9, -87.7)

  def _interrupted_run(self, out: str, center):
    w = IncrementalSeedWriter(out, center, 30.0, 200.0)
    w.record_chunk(self.B1, _priors(1))
    w._f.close()   # simulate a crash before finalize

  def test_genuine_resume_appends_and_counts_prior_records(self):
    with tempfile.TemporaryDirectory() as d:
      out = os.path.join(d, "seed.jsonl")
      self._interrupted_run(out, self.A)
      skip = IncrementalSeedWriter.load_resume(out, self.A, 30.0, 200.0)
      self.assertEqual(len(skip), 1)
      w = IncrementalSeedWriter(out, self.A, 30.0, 200.0, resume_bboxes=skip)
      self.assertEqual(w.record_count, 2)          # records already on disk
      w.record_chunk(self.B2, _priors(2))
      w.finalize(build_header_dict(self.A, 30.0, w.record_count, 0))
      lines = _read(out)
      self.assertEqual(lines[0]["record_count"], 4)
      self.assertEqual(sorted({r["osm_way_id"] for r in lines[1:]}), [1, 2])

  def test_mismatched_sidecar_does_not_leak_stale_records(self):
    with tempfile.TemporaryDirectory() as d:
      out = os.path.join(d, "seed.jsonl")
      self._interrupted_run(out, (9.52, 47.14))   # different center
      skip = IncrementalSeedWriter.load_resume(out, self.A, 30.0, 200.0)
      self.assertEqual(skip, set())
      w = IncrementalSeedWriter(out, self.A, 30.0, 200.0, resume_bboxes=skip)
      self.assertEqual(w.record_count, 0)
      w.record_chunk(self.B2, _priors(2))
      w.finalize(build_header_dict(self.A, 30.0, w.record_count, 0))
      lines = _read(out)
      self.assertEqual(lines[0]["record_count"], 2)
      self.assertEqual({r["osm_way_id"] for r in lines[1:]}, {2})
      self.assertFalse(os.path.exists(out + ".resume.json"))


if __name__ == "__main__":
  unittest.main()
