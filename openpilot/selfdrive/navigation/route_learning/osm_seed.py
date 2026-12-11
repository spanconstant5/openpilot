"""OSM seeder — Layer 1 of the route-learning stack.

Runs OFFLINE on a developer PC.  Queries OpenStreetMap via the Overpass API
for every drivable ``way`` within a radius of a seed coordinate, then
collapses the OSM tags into prior scores for the OSM-visible AV factors.
The output is a single ``.jsonl.zst`` seed bundle whose records share the
``WayPrior`` schema and are keyed by ``osm_way_id`` + direction.

This file never talks to the car, never writes outside the output path, and
never uses credentials.  Overpass is a public anonymous endpoint.

Usage::

    python3 osm_seed.py --center -87.65,41.88 --radius-km 15 \\
        --out ~/route-learning-seeds/chicago.jsonl.zst

The CLI picks defaults that keep one call under Overpass' informal fair-use
caps (~25 MB per query).  Large regions are split into tiles automatically.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

# This module is designed to be importable without any openpilot setup, but
# it shares its output schema with the on-car library.  The import fallback
# lets the CLI run from a release-checkout, a worktree, or a bare source dir.
try:
  from openpilot.selfdrive.navigation.route_learning.schema import (
    BundleHeader, FactorPrior, SCHEMA_NAME, SCHEMA_VERSION, SchemaError, WayPrior,
    encode_header_line, encode_prior_line,
  )
except ImportError:  # pragma: no cover
  # When run outside the openpilot tree, add the module's parent on PYTHONPATH.
  HERE = os.path.dirname(os.path.abspath(__file__))
  sys.path.insert(0, os.path.dirname(HERE))
  from schema import (  # type: ignore
    BundleHeader, FactorPrior, SCHEMA_NAME, SCHEMA_VERSION, SchemaError, WayPrior,
    encode_header_line, encode_prior_line,
  )

try:
  import zstandard as zstd
  _HAVE_ZSTD = True
except ImportError:
  _HAVE_ZSTD = False


OVERPASS_URL = "https://overpass-api.de/api/interpreter"

# Drivable highway tag whitelist.  Non-drivable ways (cycleway, footway, path)
# are not useful to AV scoring and bloat the query.  motorway_link etc. kept.
DRIVABLE_HIGHWAYS = (
  "motorway", "motorway_link",
  "trunk", "trunk_link",
  "primary", "primary_link",
  "secondary", "secondary_link",
  "tertiary", "tertiary_link",
  "unclassified", "residential", "living_street",
  "service",  # kept for last-mile; weighted low
)


# ---------------------------------------------------------------------------
# Tag → prior-score tables.  These are editorial — tune in av_route.py's
# RoadClassifier when the real pilot data lands.  They are intentionally
# conservative: an under-tagged OSM region produces a low-confidence prior
# that Layer 2 can override quickly, rather than a high-confidence wrong
# prior that fights real driving data.
# ---------------------------------------------------------------------------
_ROAD_LAYOUT_SCORE = {
  "motorway": 100, "motorway_link": 88,
  "trunk": 95, "trunk_link": 82,
  "primary": 85, "primary_link": 70,
  "secondary": 70, "secondary_link": 55,
  "tertiary": 55, "tertiary_link": 40,
  "unclassified": 35, "residential": 25, "living_street": 20,
  "service": 15,
}

# Base lane-marking score keyed by highway class; refined by explicit tags
# below.  High-class roads almost always have painted lanes; rural
# residential often does not.
_LANE_MARKINGS_BASE = {
  "motorway": 95, "motorway_link": 90,
  "trunk": 90, "trunk_link": 85,
  "primary": 80, "primary_link": 70,
  "secondary": 70, "secondary_link": 60,
  "tertiary": 55, "tertiary_link": 45,
  "unclassified": 35, "residential": 25, "living_street": 15,
  "service": 10,
}


UNPAVED = frozenset({"unpaved", "gravel", "fine_gravel", "dirt", "ground", "earth", "compacted",
                     "grass", "sand", "mud", "pebblestone"})


def _road_layout(tags: dict[str, str]) -> FactorPrior:
  score = _ROAD_LAYOUT_SCORE.get(tags.get("highway", ""), 20)
  if tags.get("surface") in UNPAVED:
    score = min(score, 15)      # no lane lines, poor edges, dust/washboard
  # High confidence: we got the tag.
  return FactorPrior(score=score, confidence=95)


def _lane_markings(tags: dict[str, str]) -> FactorPrior:
  base = _LANE_MARKINGS_BASE.get(tags.get("highway", ""), 25)
  # Nudges from explicit tags.  ``lane_markings=no`` is authoritative.
  explicit = tags.get("lane_markings")
  if explicit == "no":
    return FactorPrior(score=5, confidence=95)
  if explicit == "yes":
    return FactorPrior(score=max(base, 85), confidence=90)
  # Surface and lanes count as weak positive evidence.
  conf = 55
  if tags.get("surface") in ("asphalt", "concrete", "paved"):
    base = min(100, base + 5)
    conf += 5
  if tags.get("lanes", "").isdigit() and int(tags["lanes"]) >= 2:
    base = min(100, base + 5)
    conf += 5
  return FactorPrior(score=base, confidence=min(conf, 85))


def _oneway(tags: dict[str, str]) -> bool:
  return tags.get("oneway") in ("yes", "true", "1", "-1")


# ---------------------------------------------------------------------------
# Overpass query + chunking.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BBox:
  south: float
  west: float
  north: float
  east: float

  def area_sq_km(self) -> float:
    # Equirectangular approximation; fine for chunking decisions.
    mid_lat = (self.north + self.south) / 2
    lat_km = (self.north - self.south) * 111.0
    lon_km = (self.east - self.west) * 111.0 * math.cos(math.radians(mid_lat))
    return abs(lat_km * lon_km)


def _circle_to_bbox(center: tuple[float, float], radius_km: float) -> BBox:
  lon, lat = center
  dlat = radius_km / 111.0
  dlon = radius_km / (111.0 * math.cos(math.radians(lat)) + 1e-9)
  return BBox(lat - dlat, lon - dlon, lat + dlat, lon + dlon)


def _split_bbox(bbox: BBox, max_area_sq_km: float = 2500.0,
                 *, center: tuple[float, float] | None = None) -> list[BBox]:
  """Split a bbox into sub-bboxes, each under ``max_area_sq_km``.

  When ``center`` is supplied, the returned chunks are ordered by distance
  from that point (nearest first) — this gives the GUI a middle-out fill
  pattern as chunks complete, and means a user who cancels early still
  gets the most relevant area around their seed point.

  Keeps individual Overpass responses small enough to stay inside common
  server-side caps (~200 s / 1 GB) with margin.
  """
  area = bbox.area_sq_km()
  if area <= max_area_sq_km:
    return [bbox]
  splits = max(1, int(math.ceil(math.sqrt(area / max_area_sq_km))))
  lats = [bbox.south + (bbox.north - bbox.south) * i / splits for i in range(splits + 1)]
  lons = [bbox.west + (bbox.east - bbox.west) * i / splits for i in range(splits + 1)]
  chunks = [BBox(lats[i], lons[j], lats[i + 1], lons[j + 1])
            for i in range(splits) for j in range(splits)]
  if center is not None:
    clon, clat = center
    def _d2(b: BBox) -> float:
      mid_lat = (b.north + b.south) / 2
      mid_lon = (b.east + b.west) / 2
      return (mid_lon - clon) ** 2 + (mid_lat - clat) ** 2
    chunks.sort(key=_d2)
  return chunks


def _overpass_query_for_bbox(bbox: BBox) -> str:
  highway_regex = "|".join(DRIVABLE_HIGHWAYS)
  service_regex = "|".join(sorted(EXCLUDED_SERVICE))
  # [k!~re] also matches ways without the key, so untyped service stays.
  return (
    f"[out:json][timeout:180];"
    f"way['highway'~'^({highway_regex})$']['service'!~'^({service_regex})$']"
    f"({bbox.south:.6f},{bbox.west:.6f},{bbox.north:.6f},{bbox.east:.6f});"
    f"out tags geom;"
  )


def _fetch_bbox(bbox: BBox, *, retries: int = 3, base_backoff_s: float = 5.0) -> dict:
  """Fetch one bbox from Overpass, with retry/backoff on 429/504."""
  body = urllib.parse.urlencode({"data": _overpass_query_for_bbox(bbox)}).encode()
  for attempt in range(retries + 1):
    req = urllib.request.Request(OVERPASS_URL, data=body, method="POST")
    req.add_header("User-Agent", "openpilot-route-learning/1.0")
    try:
      with urllib.request.urlopen(req, timeout=240) as resp:
        return json.load(resp)
    except Exception as exc:  # pragma: no cover — network-shaped errors
      if attempt == retries:
        raise RuntimeError(f"overpass failed after {retries} retries: {exc}")
      sleep_s = base_backoff_s * (2 ** attempt)
      print(f"[osm_seed] overpass attempt {attempt+1}/{retries} failed ({exc!r}), "
            f"sleeping {sleep_s:.1f}s", file=sys.stderr)
      time.sleep(sleep_s)
  raise AssertionError("unreachable")  # pragma: no cover


# ---------------------------------------------------------------------------
# Per-way priors.
# ---------------------------------------------------------------------------
def _way_length_m(geometry: list[dict]) -> int:
  if len(geometry) < 2:
    return 0
  total = 0.0
  for a, b in zip(geometry[:-1], geometry[1:]):
    lat_mid = math.radians((a["lat"] + b["lat"]) / 2)
    dx = (b["lon"] - a["lon"]) * 111_320.0 * math.cos(lat_mid)
    dy = (b["lat"] - a["lat"]) * 111_320.0
    total += math.hypot(dx, dy)
  return int(total)


# highway=service sub-types that are never part of an AV route: parking-lot
# aisles, private driveways, drive-through lanes.  Alleys and untyped
# service roads are kept.  (~65% of a metro seed was service ways.)
EXCLUDED_SERVICE = frozenset({"parking_aisle", "driveway", "drive-through"})


def is_seedable(tags: dict[str, str]) -> bool:
  """Shared way filter for every Layer-1 source."""
  highway = tags.get("highway", "")
  if highway not in DRIVABLE_HIGHWAYS:
    return False
  return not (highway == "service" and tags.get("service") in EXCLUDED_SERVICE)


def way_priors_from_tags(way_id: int, tags: dict[str, str], length_m: int,
                         extra: dict[str, tuple[int, int]] | None = None) -> list[WayPrior]:
  """Shared scorer for every Layer-1 source (Overpass JSON, local PBF).

  ``extra``: factors that need more than the way's tags (osm_factors:
  traffic_control, maneuver_simplicity, lane_change_simplicity) as
  ``{name: (score, confidence)}``; only the PBF source computes them."""
  highway = tags.get("highway", "")
  if not is_seedable(tags) or length_m <= 0:
    return []
  factors = {
    "road_layout": _road_layout(tags),
    "lane_markings": _lane_markings(tags),
  }
  for name, (score, conf) in (extra or {}).items():
    factors[name] = FactorPrior(score=int(score), confidence=int(conf))
  if _oneway(tags):
    # One-way → single direction, encode the tag-stated direction as 0.
    return [WayPrior(way_id, 0, highway, length_m, factors)]
  return [WayPrior(way_id, d, highway, length_m, factors) for d in (0, 1)]


def _way_priors(way: dict) -> list[WayPrior]:
  tags = way.get("tags") or {}
  if not is_seedable(tags):
    return []
  return way_priors_from_tags(way["id"], tags, _way_length_m(way.get("geometry") or []))


def build_header_dict(center: tuple[float, float], radius_km: float,
                      record_count: int, queried_unix: int, **extra) -> dict:
  """Layer-1 bundle header shared by both sources."""
  header = BundleHeader(
    schema=SCHEMA_NAME, schema_version=SCHEMA_VERSION,
    bundle_id=f"seed-{queried_unix:010d}",
    device_id="0" * 16,
    software_commit="osm_seed",
    scorer_version="av_route-osm-seed-v1",
    pmtiles_sha="",
    created_unix=queried_unix,
    record_count=record_count,
  )
  return {
    **json.loads(encode_header_line(header)),
    "layer": 1,
    "osm_region": f"center={center[0]:.4f},{center[1]:.4f};r={radius_km}km",
    "osm_center": [center[0], center[1]],
    "osm_radius_km": radius_km,
    **extra,
  }


# ---------------------------------------------------------------------------
# Writer.
# ---------------------------------------------------------------------------
def _open_output(path: str):
  raw = open(path, "wb")
  if _HAVE_ZSTD and path.endswith(".zst"):
    cctx = zstd.ZstdCompressor(level=10)
    return cctx.stream_writer(raw), raw
  return raw, raw


@dataclass(frozen=True)
class ChunkResult:
  """One Overpass chunk's outcome, yielded from ``seed_iter``.

  A GUI can use this to update its map visualization as chunks complete.
  The per-chunk ``priors`` list is what gets written incrementally so a
  cancelled / crashed run doesn't throw away finished chunks.
  """
  index: int               # 1-based position in the processing order
  total: int               # total chunks in this run
  bbox: BBox
  ways_in_chunk: int       # unique ways *first seen* in this chunk
  priors_generated: int    # WayPrior records emitted (ways * directions)
  elapsed_s: float
  priors: tuple = ()       # tuple of WayPrior produced by this chunk
  skipped: bool = False    # True when this chunk was recovered from a
                            # prior run's resume sidecar and not refetched


def seed_iter(center: tuple[float, float], radius_km: float,
              *, max_bbox_area: float = 200.0,
              inter_chunk_sleep_s: float = 2.0,
              skip_bboxes: set[tuple[float, float, float, float]] | None = None):
  """Fetch chunks one at a time, yielding a ``ChunkResult`` after each.

  Each ChunkResult carries the priors produced by its own chunk, so the
  caller can persist incrementally.  ``skip_bboxes`` short-circuits any
  chunk whose (south, west, north, east) tuple appears in it — used to
  resume a prior interrupted run.

  Returns ``(header_dict, all_priors)`` via StopIteration.value for
  callers that still want the whole bundle in one shot.
  """
  bbox = _circle_to_bbox(center, radius_km)
  chunks = _split_bbox(bbox, max_bbox_area, center=center)
  skip = skip_bboxes or set()
  all_priors: list[WayPrior] = []
  seen_way_ids: set[int] = set()
  queried_unix = int(time.time())

  for i, chunk in enumerate(chunks, 1):
    key = (round(chunk.south, 6), round(chunk.west, 6),
           round(chunk.north, 6), round(chunk.east, 6))
    if key in skip:
      yield ChunkResult(i, len(chunks), chunk, 0, 0, 0.0,
                        priors=(), skipped=True)
      continue
    t0 = time.time()
    data = _fetch_bbox(chunk)
    chunk_priors: list[WayPrior] = []
    new_ways = 0
    for way in data.get("elements", []):
      if way.get("type") != "way":
        continue
      wid = way.get("id")
      if wid in seen_way_ids:
        continue
      seen_way_ids.add(wid)
      new_ways += 1
      wps = _way_priors(way)
      chunk_priors.extend(wps)
    all_priors.extend(chunk_priors)
    yield ChunkResult(i, len(chunks), chunk, new_ways, len(chunk_priors),
                      time.time() - t0, priors=tuple(chunk_priors))
    if i < len(chunks):
      time.sleep(inter_chunk_sleep_s)

  header_dict = build_header_dict(center, radius_km, len(all_priors), queried_unix,
                                  source="overpass",
                                  overpass_queried_unix=queried_unix)
  return header_dict, all_priors


# ---------------------------------------------------------------------------
# Incremental streaming writer — one record file per chunk flush, plus a
# sidecar .resume.json so the next run can skip completed bboxes.
# ---------------------------------------------------------------------------
import tempfile  # noqa: E402  (grouped with the writer, not with top-level stdlib)


class IncrementalSeedWriter:
  """Streams prior records to ``<out_path>.part`` as chunks complete.

  Resumability: the sidecar file (``<out_path>.resume.json``) is updated
  after every successful chunk flush with the chunk bboxes that are now
  on disk.  On restart, the caller reads the sidecar, feeds the bboxes
  to ``seed_iter(skip_bboxes=…)``, and new chunks just append.

  Finalize: if the target path ends with ``.zst``, the plain-text
  ``.part`` file is compressed in one shot; otherwise it is renamed in
  place.  Either way the final file is one valid bundle.
  """
  def __init__(self, out_path: str, center: tuple[float, float],
               radius_km: float, max_bbox_area: float,
               resume_bboxes: set | None = None):
    """``resume_bboxes``: the set ``load_resume`` returned.  Non-empty →
    append to the existing .part; empty → start a fresh .part (a stale
    one from a different center/radius must not leak into this bundle)."""
    self.out_path = out_path
    self.part_path = out_path + ".part"
    self.resume_path = out_path + ".resume.json"
    self._center = center
    self._radius_km = radius_km
    self._max_bbox_area = max_bbox_area
    self._queried_unix = int(time.time())
    self._record_count = 0
    self._completed: list[tuple[float, float, float, float]] = list(resume_bboxes or ())
    if self._completed and os.path.exists(self.part_path):
      with open(self.part_path, "rb") as f:   # one record per line
        for block in iter(lambda: f.read(1 << 20), b""):
          self._record_count += block.count(b"\n")
      self._f = open(self.part_path, "ab")
    else:
      self._completed = []
      try:
        os.unlink(self.resume_path)
      except OSError:
        pass
      self._f = open(self.part_path, "wb")

  @classmethod
  def load_resume(cls, out_path: str, center: tuple[float, float],
                  radius_km: float, max_bbox_area: float
                  ) -> set[tuple[float, float, float, float]]:
    """Return the set of already-completed chunk bboxes, or empty set
    if no sidecar exists or the settings don't match."""
    resume_path = out_path + ".resume.json"
    try:
      with open(resume_path) as f:
        data = json.load(f)
    except (OSError, json.JSONDecodeError):
      return set()
    if (data.get("center") != [center[0], center[1]]
        or abs(data.get("radius_km", 0) - radius_km) > 1e-6
        or abs(data.get("max_bbox_area", 0) - max_bbox_area) > 1e-6):
      return set()
    return {tuple(b) for b in data.get("completed_bboxes", [])}

  def record_chunk(self, chunk_bbox: BBox, priors) -> None:
    """Append this chunk's records to the .part file and update sidecar."""
    for p in priors:
      self._f.write(encode_prior_line(p))
      self._record_count += 1
    self._f.flush()
    os.fsync(self._f.fileno())
    key = (round(chunk_bbox.south, 6), round(chunk_bbox.west, 6),
           round(chunk_bbox.north, 6), round(chunk_bbox.east, 6))
    self._completed.append(key)
    self._write_resume()

  def mark_skipped(self, chunk_bbox: BBox) -> None:
    """A chunk that was recovered from a prior run is already on disk;
    we just remember it in the (merged) sidecar list."""
    key = (round(chunk_bbox.south, 6), round(chunk_bbox.west, 6),
           round(chunk_bbox.north, 6), round(chunk_bbox.east, 6))
    if key not in self._completed:
      self._completed.append(key)
      self._write_resume()

  def _write_resume(self) -> None:
    payload = {
      "center": [self._center[0], self._center[1]],
      "radius_km": self._radius_km,
      "max_bbox_area": self._max_bbox_area,
      "queried_unix": self._queried_unix,
      "completed_bboxes": self._completed,
    }
    # Atomic replace so a crash can't leave a half-written sidecar.
    tmp = self.resume_path + ".tmp"
    with open(tmp, "w") as f:
      json.dump(payload, f, separators=(",", ":"))
    os.replace(tmp, self.resume_path)

  def finalize(self, header_dict: dict) -> None:
    """Close the .part file, prepend the header, write the final bundle,
    delete the sidecar."""
    self._f.close()
    # Build the final file: header first, then the .part contents.
    header_bytes = (json.dumps(header_dict, separators=(",", ":"),
                                sort_keys=True).encode() + b"\n")
    with tempfile.NamedTemporaryFile(delete=False, dir=os.path.dirname(self.out_path) or ".",
                                       suffix=".jsonl") as tmp_out:
      tmp_path = tmp_out.name
      tmp_out.write(header_bytes)
      with open(self.part_path, "rb") as pf:
        for chunk in iter(lambda: pf.read(65536), b""):
          tmp_out.write(chunk)
    # Compress if target asks for it.
    if self.out_path.endswith(".zst"):
      try:
        import zstandard as zstd
      except ImportError:
        # Fall back: drop the .zst extension to avoid producing a plain
        # file with a .zst extension.
        self.out_path = self.out_path[: -len(".zst")]
      else:
        compressed = self.out_path + ".compressing"
        cctx = zstd.ZstdCompressor(level=10)
        with open(tmp_path, "rb") as src, open(compressed, "wb") as dst:
          cctx.copy_stream(src, dst)
        os.replace(compressed, self.out_path)
        os.unlink(tmp_path)
        os.unlink(self.part_path)
        try:
          os.unlink(self.resume_path)
        except OSError:
          pass
        return
    os.replace(tmp_path, self.out_path)
    os.unlink(self.part_path)
    try:
      os.unlink(self.resume_path)
    except OSError:
      pass

  @property
  def record_count(self) -> int:
    return self._record_count

  @property
  def completed_bboxes(self) -> list:
    return list(self._completed)


def write_bundle(out_path: str, header_dict: dict, priors: list[WayPrior]) -> None:
  header_bytes = json.dumps(header_dict, separators=(",", ":"), sort_keys=True).encode() + b"\n"
  out_stream, raw_file = _open_output(out_path)
  try:
    out_stream.write(header_bytes)
    for p in priors:
      out_stream.write(encode_prior_line(p))
  finally:
    if out_stream is not raw_file:
      out_stream.close()
    raw_file.close()


def run_seed(center: tuple[float, float], radius_km: float, out_path: str,
             *, max_bbox_area: float = 200.0) -> int:
  """Blocking CLI entry point: streams each chunk's records to disk as
  it completes (resumable from an interrupted prior run)."""
  skip = IncrementalSeedWriter.load_resume(out_path, center, radius_km, max_bbox_area)
  if skip:
    print(f"[osm_seed] resuming — {len(skip)} chunks already on disk")
  writer = IncrementalSeedWriter(out_path, center, radius_km, max_bbox_area,
                                 resume_bboxes=skip)
  if not writer.completed_bboxes:
    skip = set()   # sidecar existed but its .part is gone — refetch everything
  it = seed_iter(center, radius_km,
                  max_bbox_area=max_bbox_area, skip_bboxes=skip)
  try:
    while True:
      ev = next(it)
      if ev.skipped:
        print(f"[osm_seed] chunk {ev.index}/{ev.total} SKIP (on disk)")
        continue
      writer.record_chunk(ev.bbox, ev.priors)
      print(f"[osm_seed] chunk {ev.index}/{ev.total} "
            f"({ev.bbox.area_sq_km():.0f} sq km) "
            f"→ {ev.ways_in_chunk} new ways, {ev.priors_generated} priors, "
            f"{ev.elapsed_s:.1f}s")
  except StopIteration as stop:
    header_dict, _ = stop.value
  # Patch the header record_count to include everything on disk (new + resumed).
  header_dict = {**header_dict, "record_count": writer.record_count}
  writer.finalize(header_dict)
  print(f"[osm_seed] wrote {writer.record_count} prior records → {out_path}")
  return writer.record_count


# ---------------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--center", required=True, help="lon,lat")
  parser.add_argument("--radius-km", type=float, required=True)
  parser.add_argument("--out", required=True,
                      help="output .jsonl.zst path, or (extract source) a folder: one "
                           "<County>.jsonl.zst + .map.json per county, plus index.json")
  parser.add_argument("--source", choices=("extract", "overpass"), default="extract",
                      help="extract (default): download a Geofabrik regional "
                           "extract and parse it locally — fast, linear progress. "
                           "overpass: live public API, small areas only.")
  parser.add_argument("--pbf", action="append", default=[],
                      help="(extract source) use this local .osm.pbf instead of "
                           "downloading; repeatable")
  parser.add_argument("--max-bbox-area", type=float, default=200.0,
                      help="(overpass source) chunk cap in sq km")
  # "--center -87.65,41.88": argparse takes a leading-minus value for an
  # option (the comma defeats its negative-number check), so glue it on.
  argv = list(sys.argv[1:] if argv is None else argv)
  for i in range(len(argv) - 1):
    if argv[i] == "--center":
      argv[i:i + 2] = [f"--center={argv[i + 1]}"]
      break
  args = parser.parse_args(argv)
  try:
    lon_str, lat_str = args.center.split(",")
    center = (float(lon_str), float(lat_str))
  except ValueError:
    parser.error(f"--center must be lon,lat (got {args.center!r})")
  if not (-180 <= center[0] <= 180 and -85 <= center[1] <= 85):
    parser.error(f"--center out of range — expected lon,lat (got {args.center!r})")
  if args.source == "overpass":
    run_seed(center, args.radius_km, args.out, max_bbox_area=args.max_bbox_area)
    return 0
  try:
    from openpilot.selfdrive.navigation.route_learning import osm_extract
  except ImportError:
    import osm_extract  # type: ignore
  return osm_extract.run_cli(center, args.radius_km, args.out, pbf_paths=args.pbf)


if __name__ == "__main__":
  sys.exit(main())
