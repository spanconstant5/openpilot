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


def _road_layout(tags: dict[str, str]) -> FactorPrior:
  score = _ROAD_LAYOUT_SCORE.get(tags.get("highway", ""), 20)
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
  return (
    f"[out:json][timeout:180];"
    f"way['highway'~'^({highway_regex})$']"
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


def _way_priors(way: dict) -> list[WayPrior]:
  tags = way.get("tags") or {}
  highway = tags.get("highway", "")
  if highway not in DRIVABLE_HIGHWAYS:
    return []
  length = _way_length_m(way.get("geometry") or [])
  if length <= 0:
    return []
  factors = {
    "road_layout": _road_layout(tags),
    "lane_markings": _lane_markings(tags),
  }
  if _oneway(tags):
    # One-way → single direction, encode the tag-stated direction as 0.
    return [WayPrior(way["id"], 0, highway, length, factors)]
  return [WayPrior(way["id"], d, highway, length, factors) for d in (0, 1)]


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
  """
  index: int               # 1-based position in the processing order
  total: int               # total chunks in this run
  bbox: BBox
  ways_in_chunk: int       # unique ways *first seen* in this chunk
  priors_generated: int    # WayPrior records emitted (ways * directions)
  elapsed_s: float


def seed_iter(center: tuple[float, float], radius_km: float,
              *, max_bbox_area: float = 2500.0,
              inter_chunk_sleep_s: float = 2.0):
  """Fetch chunks one at a time, yielding a ``ChunkResult`` after each.

  Accumulates priors internally and returns the full ``(header_dict,
  priors)`` as the generator's return value (retrievable from
  ``StopIteration.value``).  This is the hook the GUI uses: it drives the
  generator in a worker thread and updates the canvas on each yield.
  """
  bbox = _circle_to_bbox(center, radius_km)
  chunks = _split_bbox(bbox, max_bbox_area, center=center)
  priors: list[WayPrior] = []
  seen_way_ids: set[int] = set()
  queried_unix = int(time.time())

  for i, chunk in enumerate(chunks, 1):
    t0 = time.time()
    data = _fetch_bbox(chunk)
    new_ways = 0
    new_priors = 0
    for way in data.get("elements", []):
      if way.get("type") != "way":
        continue
      wid = way.get("id")
      if wid in seen_way_ids:
        continue
      seen_way_ids.add(wid)
      new_ways += 1
      wps = _way_priors(way)
      priors.extend(wps)
      new_priors += len(wps)
    yield ChunkResult(i, len(chunks), chunk, new_ways, new_priors, time.time() - t0)
    if i < len(chunks):
      time.sleep(inter_chunk_sleep_s)

  region_hint = f"center={center[0]:.4f},{center[1]:.4f};r={radius_km}km"
  header = BundleHeader(
    schema=SCHEMA_NAME, schema_version=SCHEMA_VERSION,
    bundle_id=f"seed-{queried_unix:010d}",
    device_id="0" * 16,
    software_commit="osm_seed",
    scorer_version="av_route-osm-seed-v1",
    pmtiles_sha="",
    created_unix=queried_unix,
    record_count=len(priors),
  )
  header_dict = {
    **json.loads(encode_header_line(header)),
    "layer": 1,
    "osm_region": region_hint,
    "osm_center": [center[0], center[1]],
    "osm_radius_km": radius_km,
    "overpass_queried_unix": queried_unix,
  }
  return header_dict, priors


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
             *, max_bbox_area: float = 2500.0) -> int:
  """Blocking CLI entry point: drive ``seed_iter`` to completion, print
  one log line per chunk, then write the bundle."""
  it = seed_iter(center, radius_km, max_bbox_area=max_bbox_area)
  try:
    while True:
      ev = next(it)
      print(f"[osm_seed] chunk {ev.index}/{ev.total} "
            f"({ev.bbox.area_sq_km():.0f} sq km) "
            f"→ {ev.ways_in_chunk} new ways, {ev.priors_generated} priors, "
            f"{ev.elapsed_s:.1f}s")
  except StopIteration as stop:
    header_dict, priors = stop.value
  write_bundle(out_path, header_dict, priors)
  print(f"[osm_seed] wrote {len(priors)} prior records → {out_path}")
  return len(priors)


# ---------------------------------------------------------------------------
# CLI.
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--center", required=True, help="lon,lat")
  parser.add_argument("--radius-km", type=float, required=True)
  parser.add_argument("--out", required=True, help="output .jsonl.zst path")
  parser.add_argument("--max-bbox-area", type=float, default=2500.0,
                      help="chunk cap in sq km (default: 2500)")
  args = parser.parse_args(argv)
  try:
    lon_str, lat_str = args.center.split(",")
    center = (float(lon_str), float(lat_str))
  except ValueError:
    parser.error(f"--center must be lon,lat (got {args.center!r})")
  run_seed(center, args.radius_km, args.out, max_bbox_area=args.max_bbox_area)
  return 0


if __name__ == "__main__":
  sys.exit(main())
