"""Layer-1 seeding from a Geofabrik regional extract, parsed locally.

Why this exists: the public Overpass API is rate-limited to ~2 concurrent
queries per IP and is frequently overloaded, so its progress comes in
big, unpredictable steps.  A regional ``.osm.pbf`` extract is fetched
once (cached, resumable) and parsed on every core of the local machine.

Pipeline:

  1. Region pick — Geofabrik's index-v1.json (cached 7 days) is searched
                   for the smallest real regions covering the circle.
  2. Stream      — download and parse run CONCURRENTLY.  A downloader
                   thread appends to ``<cache>/<id>.osm.pbf.part``; the
                   parser follows it blob by blob, never reading past the
                   flushed byte count, and hands libosmium whatever has
                   arrived (batches end early rather than wait).  Parsing
                   therefore finishes moments after the last byte lands.
                   Dropped connections are retried in-run with HTTP Range;
                   a cancelled run resumes the download next time.
                   Extracts younger than 7 days are reused untouched.
  3. Write       — priors are sorted nearest-first and written as one
                   bundle, atomically (tmp file + rename).

Progress is reported as elapsed / (elapsed + ETA), where ETA is the
slower of "remaining download at the measured download rate" and
"remaining parse work at the measured parse capacity" — i.e. the real
bottleneck — so the bar advances linearly in wall-clock time.

Network: download.geofabrik.de only (no account, no telemetry).  The
extract cache lives in %LOCALAPPDATA%\\osm_seed\\extracts on Windows.
"""
from __future__ import annotations

import array
import io
import json
import math
import os
import pathlib
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable

try:
  import osmium
  HAVE_OSMIUM = True
except ImportError:  # pragma: no cover — CLI falls back to --source overpass
  osmium = None  # type: ignore
  HAVE_OSMIUM = False

try:
  from openpilot.selfdrive.navigation.route_learning.osm_seed import (
    DRIVABLE_HIGHWAYS, build_header_dict, encode_prior_line, is_seedable,
    way_priors_from_tags,
  )
  from openpilot.selfdrive.navigation.route_learning import counties as county_lib
  from openpilot.selfdrive.navigation.route_learning import map_data
  from openpilot.selfdrive.navigation.route_learning import osm_factors
except ImportError:  # pragma: no cover
  HERE = os.path.dirname(os.path.abspath(__file__))
  sys.path.insert(0, HERE)
  from osm_seed import (  # type: ignore
    DRIVABLE_HIGHWAYS, build_header_dict, encode_prior_line, is_seedable,
    way_priors_from_tags,
  )
  import counties as county_lib  # type: ignore
  import map_data  # type: ignore
  import osm_factors  # type: ignore

try:
  import zstandard as zstd
  _HAVE_ZSTD = True
except ImportError:  # pragma: no cover
  _HAVE_ZSTD = False


INDEX_URL = "https://download.geofabrik.de/index-v1.json"
USER_AGENT = "openpilot-route-learning/1.0"
INDEX_MAX_AGE_S = 7 * 86400
EXTRACT_MAX_AGE_S = 7 * 86400
DOWNLOAD_CHUNK = 256 << 10        # small reads → the parser sees data sooner
DOWNLOAD_RETRIES = 6              # in-run reconnects (Range) per extract
PARSE_STEPS = 200                 # target progress updates per extract
PARSE_BATCH_MIN = 64 << 10        # floor: per-pass overhead stays negligible
PARSE_BATCH_MAX = 4 << 20         # cap: big extracts still update often
EMIT_INTERVAL_S = 0.1             # stats events at <= 10 Hz
ENTITIES_PER_BLOB = 8000          # libosmium/osmium-tool writer default
MAX_DRAW_POINTS = 12              # per-way polyline decimation for the GUI
COVER_CELL_M = 250.0              # "sq mi mapped" grid resolution
SQ_KM_PER_SQ_MI = 2.58999
WRITE_S_PER_PRIOR = 6e-6          # final bundle write cost, for the ETA
MAP_WRITE_S_PER_WAY = 8e-6        # map sidecar (geometry JSON) write cost, for the ETA
MAX_MAP_POINTS = 96               # per-way polyline cap in the map sidecar
COUNTY_BYTES_PER_S = 100e6        # county boundary pass (id-filtered), for the ETA
ANALYSE_S_PER_WAY = 2.5e-5        # junction/control analysis per road, for the ETA

# Only the tags the filter + scorer read are copied out of libosmium.
_TAG_KEYS = ("highway", "service", "lane_markings", "surface", "lanes", "oneway",
             "lanes:forward", "lanes:backward", "turn:lanes", "turn:lanes:forward",
             "turn:lanes:backward", "maxspeed", "maxspeed:advisory", "junction")

# Road-class rank for the GUI overlay colour (higher wins a shared pixel).
HIGHWAY_RANK = {
  "motorway": 3, "motorway_link": 3, "trunk": 3, "trunk_link": 3,
  "primary": 2, "primary_link": 2, "secondary": 2, "secondary_link": 2,
  "tertiary": 1, "tertiary_link": 1, "unclassified": 1,
  "residential": 0, "living_street": 0, "service": 0,
}

Emit = Callable[[str, object], None]


class Cancelled(Exception):
  pass


def cache_root() -> pathlib.Path:
  override = os.environ.get("OSM_SEED_CACHE")
  if override:
    return pathlib.Path(override)
  if sys.platform == "win32":
    base = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home())
    return pathlib.Path(base) / "osm_seed" / "extracts"
  if sys.platform == "darwin":
    return pathlib.Path.home() / "Library" / "Caches" / "osm_seed" / "extracts"
  return pathlib.Path.home() / ".cache" / "osm_seed" / "extracts"


# ---------------------------------------------------------------------------
# Progress model.
# ---------------------------------------------------------------------------
@dataclass
class _Step:
  kind: str                  # "dl" | "parse"
  label: str
  bytes_total: int = 0
  bytes_done: int = 0
  units_total: float = 0.0   # parse: cost-weighted bytes
  units_done: float = 0.0
  active_s: float = 0.0      # dl: since first byte; parse: time inside libosmium
  session_bytes: int = 0     # dl: bytes fetched by THIS run (not the resumed prefix)
  started: float | None = None
  finished: bool = False


def estimate_parse_units(size: int) -> float:
  """Cost units for a PBF whose sections aren't known yet."""
  return size * (0.70 + 0.26 * ParseCost.PRIOR_WAY_RATIO + 0.04)


class RunProgress:
  """fraction = elapsed / (elapsed + ETA), ETA = the bottleneck stage.

  Download and parse overlap, so their remaining times don't add: the
  run ends when the slower of the two does.  Rates are this run's
  measured averages, which keeps ETA falling ~1 s per second and the bar
  linear.  There are deliberately NO prior rates: a guessed rate made
  the bar sprint and then stall, so until a stage has been measured the
  ETA is unknown (None) and the bar holds.  The fraction never retreats.
  """
  MIN_DL_S, MIN_DL_BYTES = 0.3, 128 << 10
  MIN_PARSE_S = 0.1

  def __init__(self):
    self.steps: list[_Step] = []
    self.t0 = time.time()
    self._shown = 0.0

  def add(self, kind: str, label: str, bytes_total: int,
          units_total: float = 0.0) -> _Step:
    s = _Step(kind, label, bytes_total=max(1, int(bytes_total)),
              units_total=float(units_total))
    self.steps.append(s)
    return s

  def _of(self, kind: str) -> list[_Step]:
    return [s for s in self.steps if s.kind == kind]

  def dl_rate(self) -> float | None:
    b = sum(s.session_bytes for s in self._of("dl"))
    t = sum(s.active_s for s in self._of("dl"))
    return b / t if t >= self.MIN_DL_S and b >= self.MIN_DL_BYTES else None

  def parse_rate(self) -> float | None:
    u = sum(s.units_done for s in self._of("parse"))
    t = sum(s.active_s for s in self._of("parse"))
    return u / t if t >= self.MIN_PARSE_S and u > 0 else None

  def parse_byte_rate(self) -> float:
    b = sum(s.bytes_done for s in self._of("parse"))
    t = sum(s.active_s for s in self._of("parse"))
    return b / t if t > 0 else 0.0

  def eta_s(self, extra_s: float = 0.0) -> float | None:
    """Seconds left, or None while a stage with work left is unmeasured."""
    dl_left = sum(max(0, s.bytes_total - s.bytes_done) for s in self._of("dl"))
    pa_left = sum(max(0.0, s.units_total - s.units_done) for s in self._of("parse"))
    dl_r, pa_r = self.dl_rate(), self.parse_rate()
    if dl_left > 0 and dl_r is None:
      return None
    dl = dl_left / dl_r if dl_left > 0 else 0.0
    if pa_left > 0 and pa_r is None:
      # Unmeasured parse can't be timed — but while a download is still
      # running the parser is starved by it, so the download decides.
      if dl_left <= 0:
        return None
      pa = 0.0
    else:
      pa = pa_left / pa_r if pa_left > 0 else 0.0
    return max(dl, pa) + extra_s

  def fraction(self, extra_s: float = 0.0) -> float:
    eta = self.eta_s(extra_s)
    if eta is not None:
      el = time.time() - self.t0
      raw = el / (el + eta) if el + eta > 0 else 0.0
      self._shown = max(self._shown, min(raw, 0.999))
    return self._shown

  def complete(self) -> None:
    self._shown = 1.0


# ---------------------------------------------------------------------------
# Geofabrik index + region choice.
# ---------------------------------------------------------------------------
@dataclass
class Region:
  id: str
  name: str
  pbf_url: str
  polygons: list            # list of polygons; polygon = list of rings [(lon,lat)…]
  bbox: tuple[float, float, float, float]   # west, south, east, north
  is_group: bool = False    # convenience bundle (us-midwest, dach, alps…)
  parent: str | None = None

  def bbox_area(self) -> float:
    w, s, e, n = self.bbox
    return (e - w) * (n - s)

  def contains(self, lon: float, lat: float) -> bool:
    w, s, e, n = self.bbox
    if not (w <= lon <= e and s <= lat <= n):
      return False
    for poly in self.polygons:
      if poly and _point_in_ring(lon, lat, poly[0]):
        if not any(_point_in_ring(lon, lat, hole) for hole in poly[1:]):
          return True
    return False

  @property
  def cache_name(self) -> str:
    return self.id.replace("/", "_") + ".osm.pbf"


def _point_in_ring(x: float, y: float, ring) -> bool:
  inside = False
  n = len(ring)
  j = n - 1
  for i in range(n):
    xi, yi = ring[i][0], ring[i][1]
    xj, yj = ring[j][0], ring[j][1]
    if (yi > y) != (yj > y):
      x_cross = (xj - xi) * (y - yi) / ((yj - yi) or 1e-300) + xi
      if x < x_cross:
        inside = not inside
    j = i
  return inside


def _http_get(url: str, *, timeout: float = 60.0, headers: dict | None = None):
  h = {"User-Agent": USER_AGENT}
  if headers:
    h.update(headers)
  return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)


def load_index(emit: Emit, stop) -> list[Region]:
  root = cache_root()
  root.mkdir(parents=True, exist_ok=True)
  path = root / "index-v1.json"
  fresh = path.exists() and (time.time() - path.stat().st_mtime) < INDEX_MAX_AGE_S
  if not fresh:
    try:
      emit("log", "fetching Geofabrik region index…")
      with _http_get(INDEX_URL, timeout=60) as r:
        data = r.read()
      json.loads(data)  # validate before replacing a good cached copy
      tmp = path.with_suffix(".json.part")
      tmp.write_bytes(data)
      os.replace(tmp, path)
    except Exception as exc:
      if not path.exists():
        raise RuntimeError(f"could not fetch Geofabrik index: {exc}") from exc
      emit("log", f"index refresh failed ({exc}); using cached copy")
  if stop.is_set():
    raise Cancelled()
  return parse_index(json.loads(path.read_text(encoding="utf-8")))


def parse_index(doc: dict) -> list[Region]:
  """Build Regions from Geofabrik's index-v1.json.

  Grouping extracts (us-midwest, dach, alps, britain-and-ireland …) are
  flagged ``is_group``: they duplicate real regions at many times the
  size.  Geofabrik marks them with a "See separate sections / See list
  of" comment.  (``special_regions`` is NOT a reliable signal: "alps"
  lists real countries there.)
  """
  regions: list[Region] = []
  grouped_by_comment: set[str] = set()
  for f in doc.get("features", []):
    p = f.get("properties", {})
    comment = (p.get("comment") or "").lower()
    if "see separate sections" in comment or "see list of" in comment:
      grouped_by_comment.add(p.get("id"))
    url = (p.get("urls") or {}).get("pbf")
    geom = f.get("geometry") or {}
    if not url or not geom:
      continue
    coords = geom.get("coordinates") or []
    polys = coords if geom.get("type") == "MultiPolygon" else [coords]
    xs = [pt[0] for poly in polys for ring in poly[:1] for pt in ring]
    ys = [pt[1] for poly in polys for ring in poly[:1] for pt in ring]
    if not xs:
      continue
    regions.append(Region(p["id"], p.get("name", p["id"]), url, polys,
                          (min(xs), min(ys), max(xs), max(ys)), parent=p.get("parent")))
  for r in regions:
    r.is_group = r.id in grouped_by_comment
  return regions


def _circle_samples(center: tuple[float, float], radius_km: float):
  lon0, lat0 = center
  yield lon0, lat0
  kx = 111.32 * math.cos(math.radians(lat0)) + 1e-9
  for frac in (0.5, 1.0):
    for k in range(16):
      a = 2 * math.pi * k / 16
      yield (lon0 + frac * radius_km * math.cos(a) / kx,
             lat0 + frac * radius_km * math.sin(a) / 110.57)


def pick_regions(regions: list[Region], center: tuple[float, float],
                 radius_km: float) -> list[Region]:
  """Smallest real (non-grouping) extract under each of 33 sample points.

  A rim point whose smallest region is an *ancestor* of the centre's
  region (it only falls inside the whole-country or continent extract —
  typically open water) is ignored, so one odd point can never pull in a
  multi-GB download.  Neighbouring regions (across a border) are kept.
  """
  by_id = {r.id: r for r in regions}
  pool = [r for r in regions if not r.is_group]
  chosen: dict[str, Region] = {}
  ancestors: set[str] = set()
  for i, (lon, lat) in enumerate(_circle_samples(center, radius_km)):
    hits = [r for r in pool if r.contains(lon, lat)]
    if not hits:
      continue
    best = min(hits, key=Region.bbox_area)
    if i == 0:
      p = best.parent
      while p and p not in ancestors:
        ancestors.add(p)
        p = by_id[p].parent if p in by_id else None
    elif best.id in ancestors:
      continue
    chosen.setdefault(best.id, best)
  ordered = list(chosen.values())
  ordered.sort(key=lambda r: 0 if r.contains(*center) else 1)
  return ordered


def remote_size(url: str) -> int:
  req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
  with urllib.request.urlopen(req, timeout=30) as r:
    return int(r.headers.get("Content-Length") or 0)


# ---------------------------------------------------------------------------
# Streaming download: one thread appends, the parser follows.
# ---------------------------------------------------------------------------
class _DownloadState:
  """Shared between the downloader thread and the parser of one extract."""

  def __init__(self):
    self.cond = threading.Condition()
    self.ready = False       # .part opened (and truncated or kept) — safe to read
    self.available = 0       # bytes flushed to .part
    self.total = 0
    self.done = False
    self.error: BaseException | None = None

  def set_ready(self, have: int, total: int) -> None:
    with self.cond:
      self.ready, self.available, self.total = True, have, total
      self.cond.notify_all()

  def advance(self, n: int) -> None:
    with self.cond:
      self.available = n
      self.cond.notify_all()

  def finish(self, error: BaseException | None = None) -> None:
    with self.cond:
      self.done = True
      if error is not None and self.error is None:
        self.error = error
      self.cond.notify_all()

  def wait(self, need: int, stop, tick: Callable[[], None] | None = None) -> None:
    """Block until ``need`` bytes are readable or the download ended.
    ``tick`` runs (outside the lock) every EMIT_INTERVAL_S while blocked,
    so progress keeps flowing while the parser is starved."""
    while True:
      with self.cond:
        if self.error is not None:
          if isinstance(self.error, Cancelled):
            raise Cancelled()
          raise RuntimeError(f"download failed: {self.error} "
                             "(Start again to resume)") from self.error
        if stop.is_set():
          raise Cancelled()
        if self.ready and (self.available >= need or self.done):
          return
        self.cond.wait(EMIT_INTERVAL_S)
      if tick is not None:
        tick()


class _StaticReader:
  """A complete file on disk."""

  def __init__(self, path: pathlib.Path):
    self.f = open(path, "rb")

  def would_block(self, n: int) -> bool:
    return False

  def read(self, n: int) -> bytes:
    return self.f.read(n)

  def tell(self) -> int:
    return self.f.tell()

  def close(self) -> None:
    self.f.close()


class _GrowingReader:
  """Reads a file another thread is appending to, never past the bytes
  that thread has flushed and announced."""

  def __init__(self, path: pathlib.Path, state: _DownloadState, stop,
               tick: Callable[[], None] | None = None):
    state.wait(0, stop, tick)            # wait until the .part is set up
    self.f = open(path, "rb", buffering=0)
    self.state, self.stop, self.tick, self.pos = state, stop, tick, 0

  def would_block(self, n: int) -> bool:
    return not self.state.done and self.state.available < self.pos + n

  def read(self, n: int) -> bytes:
    self.state.wait(self.pos + n, self.stop, self.tick)
    chunks, want = [], n
    while want > 0:
      b = self.f.read(want)
      if not b:
        break
      chunks.append(b)
      want -= len(b)
    data = b"".join(chunks)
    self.pos += len(data)
    return data

  def tell(self) -> int:
    return self.pos

  def close(self) -> None:
    self.f.close()


@dataclass
class _Job:
  rid: str
  dest: pathlib.Path
  url: str | None
  parse_step: _Step
  dl_step: _Step | None = None
  state: _DownloadState | None = None

  @property
  def part(self) -> pathlib.Path:
    return self.dest.with_name(self.dest.name + ".part")

  @property
  def meta(self) -> pathlib.Path:
    return self.dest.with_name(self.dest.name + ".part.json")


def _stream_download(job: _Job, stop, emit: Emit) -> None:
  """Append the extract to ``job.part``, announcing every flushed chunk.

  Resumes a previous run's .part via Range.  Reconnects in-run (also via
  Range) after network errors, so a hiccup costs seconds, not the run.
  The .part is only truncated before ``set_ready`` — never under a
  parser that is already reading it.
  """
  step, state = job.dl_step, job.state
  assert step is not None and state is not None
  part, meta = job.part, job.meta
  have = part.stat().st_size if part.exists() else 0
  target = job.url
  if have and meta.exists():
    try:
      target = json.loads(meta.read_text()).get("url", job.url)
    except (OSError, json.JSONDecodeError):
      have = 0
  else:
    have = 0

  f = None
  total = 0
  attempt = 0
  t_start = None
  try:
    while True:
      if stop.is_set():
        raise Cancelled()
      try:
        headers = {"Range": f"bytes={have}-"} if have else {}
        try:
          resp = _http_get(target, timeout=60, headers=headers)
        except urllib.error.HTTPError as exc:
          # Dated file rotated away (404) / stale range (416) before any
          # byte was handed to the parser: restart from "latest".
          if f is None and exc.code in (404, 416) and (have or target != job.url):
            have, target = 0, job.url
            continue
          raise
        with resp:
          if have and resp.status != 206:
            if f is not None:
              raise RuntimeError("server stopped honouring Range mid-download")
            have = 0
          if f is None:
            total = have + int(resp.headers.get("Content-Length") or 0)
            meta.write_text(json.dumps({"url": resp.geturl(), "total": total}))
            f = open(part, "ab" if have else "wb")
            step.bytes_total = max(1, total)
            step.bytes_done = have
            step.started = t_start = time.time()
            state.set_ready(have, total)
          while True:
            if stop.is_set():
              raise Cancelled()
            buf = resp.read(DOWNLOAD_CHUNK)
            if not buf:
              break
            f.write(buf)
            f.flush()
            have += len(buf)
            step.bytes_done = have
            step.session_bytes += len(buf)
            step.active_s = time.time() - t_start
            state.advance(have)
        if not total or have >= total:
          break
        raise ConnectionError(f"connection closed at {have:,}/{total:,} bytes")
      except Cancelled:
        raise
      except Exception as exc:
        permanent = (isinstance(exc, urllib.error.HTTPError)
                     and 400 <= exc.code < 500 and exc.code not in (408, 429))
        if permanent or attempt >= DOWNLOAD_RETRIES:
          raise
        attempt += 1
        wait_s = min(30.0, 2.0 ** attempt)
        emit("log", f"{job.rid}: {exc} — reconnecting in {wait_s:.0f}s "
                    f"(attempt {attempt}/{DOWNLOAD_RETRIES}, resuming at {have / 1e6:,.0f} MB)")
        t_wait = time.time() + wait_s
        while time.time() < t_wait:
          if stop.is_set():
            raise Cancelled()
          time.sleep(0.1)
  finally:
    if f is not None:
      f.close()
  step.bytes_done = step.bytes_total
  step.finished = True


class _Downloader(threading.Thread):
  """Downloads every job back-to-back so the network never idles while
  the parser works through an earlier region."""

  def __init__(self, jobs: list[_Job], stop, emit: Emit):
    super().__init__(daemon=True, name="osm-extract-download")
    self.jobs, self.stop, self.emit = jobs, stop, emit

  def run(self) -> None:
    for i, job in enumerate(self.jobs):
      try:
        _stream_download(job, self.stop, self.emit)
        job.state.finish()
      except BaseException as exc:  # noqa: BLE001 — relayed to the parser
        for j in self.jobs[i:]:
          j.state.finish(exc)
        return


class _AnyStop:
  def __init__(self, *events):
    self.events = events

  def is_set(self) -> bool:
    return any(e.is_set() for e in self.events)


# ---------------------------------------------------------------------------
# PBF blob walker.
# ---------------------------------------------------------------------------
def _varint(b: bytes, i: int) -> tuple[int, int]:
  r = s = 0
  while True:
    x = b[i]
    i += 1
    r |= (x & 0x7F) << s
    s += 7
    if not x & 0x80:
      return r, i


def _blob_header(hb: bytes) -> tuple[str | None, int]:
  i, typ, size = 0, None, 0
  while i < len(hb):
    key, i = _varint(hb, i)
    f, wt = key >> 3, key & 7
    if wt == 2:
      n, i = _varint(hb, i)
      if f == 1:
        typ = hb[i:i + n].decode("ascii", "replace")
      i += n
    elif wt == 0:
      v, i = _varint(hb, i)
      if f == 3:
        size = v
    else:
      raise ValueError(f"unexpected wire type {wt} in PBF BlobHeader")
  return typ, size


def _pb_fields(b: bytes):
  """Yield (field_number, wire_type, value) for one protobuf message."""
  i = 0
  while i < len(b):
    key, i = _varint(b, i)
    fn, wt = key >> 3, key & 7
    if wt == 0:
      v, i = _varint(b, i)
    elif wt == 2:
      n, i = _varint(b, i)
      v = b[i:i + n]
      i += n
    elif wt == 1:
      v, i = b[i:i + 8], i + 8
    elif wt == 5:
      v, i = b[i:i + 4], i + 4
    else:
      raise ValueError(f"wire type {wt}")
    yield fn, wt, v


def _block_prefix(blob: bytes, n: int) -> bytes | None:
  """First ``n`` decompressed bytes of a Blob's payload."""
  for fn, _, v in _pb_fields(blob):
    if fn == 1:
      return v[:n]
    if fn == 3:
      return zlib.decompressobj().decompress(v, n)
    if fn == 7 and _HAVE_ZSTD:
      return zstd.ZstdDecompressor().stream_reader(io.BytesIO(v)).read(n)
  return None


def _blob_kind_bytes(raw: bytes) -> str | None:
  """'node' | 'way' | 'rel' for a raw data blob, decompressing only the
  string table + first group header (not the whole block)."""
  try:
    (hl,) = struct.unpack(">I", raw[:4])
    blob = raw[4 + hl:]
    head = _block_prefix(blob, 64)
    if not head:
      return None
    key, i = _varint(head, 0)
    if key == (1 << 3 | 2):                      # stringtable first
      length, i = _varint(head, i)
      i += length
      head = _block_prefix(blob, i + 32)
      key, i = _varint(head, i)
    if key != (2 << 3 | 2):                      # primitivegroup
      return None
    _, i = _varint(head, i)
    gkey, _ = _varint(head, i)
    return {1: "node", 2: "node", 3: "way", 4: "rel"}.get(gkey >> 3)
  except (IndexError, ValueError, zlib.error, struct.error):
    return None


def _blob_kind(path: pathlib.Path, off: int, length: int) -> str | None:
  with open(path, "rb") as f:
    f.seek(off)
    return _blob_kind_bytes(f.read(length))


def _blob_index(path: pathlib.Path) -> list[tuple[int, int]]:
  """[(offset, total_length)] for every blob, reading headers only."""
  out = []
  with open(path, "rb") as f:
    while True:
      off = f.tell()
      lb = f.read(4)
      if len(lb) < 4:
        break
      (hl,) = struct.unpack(">I", lb)
      _, ds = _blob_header(f.read(hl))
      f.seek(ds, 1)
      out.append((off, 4 + hl + ds))
  return out


@dataclass
class PbfSections:
  size: int
  way_start: int     # byte offset where way blobs begin
  rel_start: int     # byte offset where relation blobs begin
  exact: bool


def scan_sections(path: pathlib.Path) -> PbfSections:
  """Locate the node→way and way→relation boundaries of a complete,
  sorted PBF by binary search over blobs (~25 partial decompressions)."""
  size = path.stat().st_size
  try:
    blobs = _blob_index(path)[1:]                # skip OSMHeader
    order = {"node": 0, "way": 1, "rel": 2}

    def first_at_least(level: int) -> int:
      lo, hi = 0, len(blobs)
      while lo < hi:
        mid = (lo + hi) // 2
        k = _blob_kind(path, *blobs[mid])
        if k is None:
          raise ValueError("undecodable blob")
        if order[k] >= level:
          hi = mid
        else:
          lo = mid + 1
      return blobs[lo][0] if lo < len(blobs) else size

    return PbfSections(size, first_at_least(1), first_at_least(2), True)
  except Exception:
    return estimated_sections(size)


def estimated_sections(size: int) -> PbfSections:
  """Typical regional-extract split, refined live by ParseCost.observe."""
  return PbfSections(size, int(size * 0.70), int(size * 0.96), False)


class ParseCost:
  """Cost-weighted parse progress.  Way blobs cost several times more per
  byte than node blobs (location lookups + the Python collector), so a
  byte counter would sprint through nodes and crawl through ways.  Each
  byte is weighted by its section's measured ns/byte instead."""
  PRIOR_WAY_RATIO = 6.0   # measured ~7x on a dense extract; refined live

  def __init__(self, sec: PbfSections):
    self.sec = sec
    self.bytes = {"node": 0, "way": 0, "rel": 0}
    self.secs = {"node": 0.0, "way": 0.0, "rel": 0.0}
    self.way_seen = self.rel_seen = sec.exact

  def observe(self, kind: str, start: int, end: int) -> None:
    """Tighten estimated section boundaries from a blob seen in-stream."""
    s = self.sec
    if s.exact:
      return
    if kind == "node" and end > s.way_start:
      s.way_start = end
      s.rel_start = max(s.rel_start, s.way_start + int((s.size - s.way_start) * 0.85))
    elif kind == "way":
      if not self.way_seen:
        s.way_start = start
        self.way_seen = True
      if end > s.rel_start:
        s.rel_start = end
    elif kind == "rel" and not self.rel_seen:
      s.rel_start = start
      s.way_start = min(s.way_start, start)
      self.way_seen = self.rel_seen = True

  def _split(self, a: int, b: int) -> dict[str, int]:
    s = self.sec
    return {"node": max(0, min(b, s.way_start) - a),
            "way": max(0, min(b, s.rel_start) - max(a, s.way_start)),
            "rel": max(0, b - max(a, s.rel_start))}

  def ratio(self) -> float:
    nb, wb = self.bytes["node"], self.bytes["way"]
    if nb >= (1 << 20) and wb >= (1 << 20) and self.secs["node"] > 0:
      return max(1.0, (self.secs["way"] / wb) / (self.secs["node"] / nb))
    return self.PRIOR_WAY_RATIO

  def add(self, a: int, b: int, seconds: float) -> None:
    parts = self._split(a, b)
    weights = {"node": 1.0, "way": self.ratio(), "rel": 1.0}
    denom = sum(parts[k] * weights[k] for k in parts) or 1.0
    for k, n in parts.items():
      self.bytes[k] += n
      self.secs[k] += seconds * parts[k] * weights[k] / denom

  def units(self, upto: int | None = None) -> float:
    s = self.sec
    b = s.size if upto is None else upto
    p = self._split(0, b)
    return p["node"] + self.ratio() * p["way"] + p["rel"]


def _read_blob(reader) -> tuple[int, str, bytes] | None:
  off = reader.tell()
  lb = reader.read(4)
  if len(lb) < 4:
    return None
  (hl,) = struct.unpack(">I", lb)
  hb = reader.read(hl)
  typ, ds = _blob_header(hb)
  data = reader.read(ds)
  if len(hb) != hl or len(data) != ds:
    raise ValueError("truncated PBF blob")
  return off, typ or "", lb + hb + data


def iter_pbf_batches(reader, batch_bytes: int):
  """Yield ``(header_blob, [(offset, raw_blob), ...], end_offset)``.

  Each batch + the OSMHeader blob is a valid stand-alone PBF.  With a
  growing (still downloading) file, a batch is cut short as soon as the
  next blob hasn't fully arrived, so the parser works on everything that
  is already on disk instead of waiting to fill a batch.
  """
  first = _read_blob(reader)
  if first is None or first[1] != "OSMHeader":
    raise ValueError("not an OSM PBF file")
  header = first[2]
  batch: list[tuple[int, bytes]] = []
  size = 0

  def flush():
    nonlocal batch, size
    out = (header, batch, batch[-1][0] + len(batch[-1][1]))
    batch, size = [], 0
    return out

  while True:
    if batch and reader.would_block(4):
      yield flush()
    off = reader.tell()
    lb = reader.read(4)
    if len(lb) < 4:
      break
    (hl,) = struct.unpack(">I", lb)
    if batch and reader.would_block(hl):
      yield flush()
    hb = reader.read(hl)
    _, ds = _blob_header(hb)
    if batch and reader.would_block(ds):
      yield flush()
    data = reader.read(ds)
    if len(hb) != hl or len(data) != ds:
      raise ValueError("truncated PBF blob")
    raw = lb + hb + data
    batch.append((off, raw))
    size += len(raw)
    if size >= batch_bytes:
      yield flush()
  if batch:
    yield flush()


# ---------------------------------------------------------------------------
# Way collector (the only Python callback in the hot loop).
# ---------------------------------------------------------------------------
@dataclass
class _Hit:
  dist_m: float
  way_id: int
  tags: dict
  length_m: int
  coords: tuple = ()        # flat lon, lat, lon, lat ... (map sidecar)
  refs: Any = None          # array('q') of node ids (junctions + control nodes)
  curve: tuple = (0.0, 0.0)  # osm_factors.curve_stats
  ctx: Any = None           # osm_factors.WayContext, filled in by _analyse

  def midpoint(self) -> tuple[float, float] | None:
    n = len(self.coords) // 2
    if n == 0:
      return None
    i = (n // 2) * 2
    return self.coords[i], self.coords[i + 1]


@dataclass
class ParseStats:
  elements: int = 0
  ways_in_radius: int = 0
  road_m: float = 0.0
  priors: int = 0
  cells: set = field(default_factory=set)


class _WayCollector:
  def __init__(self, center: tuple[float, float], radius_km: float,
               seen: set[int], hits: list[_Hit], stats: ParseStats):
    self.lon0, self.lat0 = center
    self.kx = 111_320.0 * math.cos(math.radians(self.lat0))
    self.ky = 110_574.0
    self.r2 = (radius_km * 1000.0) ** 2
    margin = radius_km * 1000.0 + 3000.0
    self.mx = margin / self.kx
    self.my = margin / self.ky
    self.seen = seen
    self.hits = hits
    self.stats = stats
    self.draw: list[tuple[int, tuple]] = []

  def way(self, w):
    wid = w.id
    if wid in self.seen:
      return
    nodes = w.nodes
    n = len(nodes)
    if n < 2:
      return
    try:
      a = nodes[0].location
      b = nodes[n - 1].location
      alon, alat, blon, blat = a.lon, a.lat, b.lon, b.lat
    except Exception:  # invalid / missing node location
      return
    lon0, lat0, mx, my = self.lon0, self.lat0, self.mx, self.my
    # Cheap reject: both endpoints beyond the same edge of the margin box.
    if ((alon < lon0 - mx and blon < lon0 - mx) or (alon > lon0 + mx and blon > lon0 + mx)
        or (alat < lat0 - my and blat < lat0 - my) or (alat > lat0 + my and blat > lat0 + my)):
      return
    t = w.tags
    tags = {k: t.get(k) for k in _TAG_KEYS if k in t}
    if not is_seedable(tags):
      return
    kx, ky, r2 = self.kx, self.ky, self.r2
    pts = []
    best = math.inf
    try:
      for nd in nodes:
        loc = nd.location
        x = (loc.lon - lon0) * kx
        y = (loc.lat - lat0) * ky
        d2 = x * x + y * y
        if d2 < best:
          best = d2
        pts.append((x, y))
    except Exception:
      return
    if best > r2:
      return
    self.seen.add(wid)
    try:
      length = int(osmium.geom.haversine_distance(nodes))
    except Exception:
      length = int(sum(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
                       for i in range(n - 1)))
    if length <= 0:
      return
    mstride = max(1, (n - 1) // (MAX_MAP_POINTS - 1))
    midx = list(range(0, n, mstride))
    if midx[-1] != n - 1:
      midx.append(n - 1)
    coords = []
    for i in midx:
      x, y = pts[i]
      coords.append(round(lon0 + x / kx, 6))
      coords.append(round(lat0 + y / ky, 6))
    refs = array.array("q", (nd.ref for nd in nodes))
    self.hits.append(_Hit(math.sqrt(best), wid, tags, length, tuple(coords), refs,
                          osm_factors.curve_stats(pts)))
    st = self.stats
    st.ways_in_radius += 1
    st.road_m += length
    st.priors += 1 if tags.get("oneway") in ("yes", "true", "1", "-1") else 2
    # Coverage cells (250 m) along the polyline, interpolated so long
    # sparse segments (motorways) still mark every cell they cross.
    cells = st.cells
    c = COVER_CELL_M
    for i in range(n - 1):
      x0, y0 = pts[i]
      x1, y1 = pts[i + 1]
      steps = int(max(abs(x1 - x0), abs(y1 - y0)) / c) + 1
      for s in range(steps + 1):
        f = s / steps
        cells.add((int((x0 + (x1 - x0) * f) // c), int((y0 + (y1 - y0) * f) // c)))
    # Decimated lon/lat polyline for the GUI overlay.
    stride = max(1, (n - 1) // (MAX_DRAW_POINTS - 1))
    idx = list(range(0, n, stride))
    if idx[-1] != n - 1:
      idx.append(n - 1)
    flat = []
    for i in idx:
      x, y = pts[i]
      flat.append(lon0 + x / kx)
      flat.append(lat0 + y / ky)
    self.draw.append((HIGHWAY_RANK.get(tags.get("highway", ""), 0), tuple(flat)))


def _drivable_filter():
  return osmium.filter.TagFilter(*[("highway", h) for h in DRIVABLE_HIGHWAYS])


class _ControlCollector:
  """Signals, stop/yield signs, crossings... keyed by node id.  PBFs store
  every node before any way, so the map is complete before ways need it."""

  def __init__(self, controls: dict[int, int]):
    self.controls = controls

  def node(self, n):
    kind = osm_factors.node_control_kind(n.tags)
    if kind is not None:
      self.controls[n.id] = kind


def _analyse(hits: list[_Hit], controls: dict[int, int]) -> None:
  """Junction topology over every seeded road, then each road's context."""
  import numpy as np
  table = osm_factors.junction_table([(np.frombuffer(h.refs, dtype=np.int64), h.tags.get("highway", ""))
                                      for h in hits])
  if not hits:
    return
  all_ids = np.concatenate([np.frombuffer(h.refs, dtype=np.int64) for h in hits])
  is_j, min_c, mask = table.lookup(all_ids)
  a = 0
  for h in hits:
    b = a + len(h.refs)
    h.ctx = osm_factors.way_context(all_ids[a:b], h.tags.get("highway", ""), controls,
                                    (is_j[a:b], min_c[a:b], mask[a:b]), h.curve)
    h.refs = None            # done with it: free the memory before writing
    a = b


def parse_extract(src: pathlib.Path, center, radius_km, *, step: _Step,
                  stats: ParseStats, seen: set[int], hits: list[_Hit], emit: Emit,
                  emit_stats: Callable[[], None], stop,
                  dl_state: _DownloadState | None = None,
                  controls: dict[int, int] | None = None) -> str | None:
  """Parse one PBF — complete on disk, or still downloading when
  ``dl_state`` is given.  Returns the extract's replication timestamp."""
  if dl_state is None:
    reader = _StaticReader(src)
    size = src.stat().st_size
    sec = scan_sections(src)
  else:
    reader = _GrowingReader(src, dl_state, stop, emit_stats)   # waits for the .part
    size = max(1, dl_state.total)
    sec = estimated_sections(size)
  cost = ParseCost(sec)
  step.bytes_total = size
  step.bytes_done = 0
  step.units_total = cost.units()
  step.units_done = 0.0
  step.started = time.time()
  idx = osmium.index.create_map("sparse_mem_array")
  locations = osmium.NodeLocationsForWays(idx)
  locations.ignore_errors()
  collector = _WayCollector(center, radius_km, seen, hits, stats)
  control_collector = _ControlCollector(controls if controls is not None else {})
  ts = None
  last = 0.0
  prev = 0
  batch = min(PARSE_BATCH_MAX, max(PARSE_BATCH_MIN, size // PARSE_STEPS))
  try:
    for header, blobs, end in iter_pbf_batches(reader, batch):
      if stop.is_set():
        raise Cancelled()
      if not (cost.way_seen and cost.rel_seen):
        for off, raw in blobs:
          k = _blob_kind_bytes(raw)
          if k:
            cost.observe(k, off, off + len(raw))
      t0 = time.perf_counter()
      r = osmium.io.Reader(osmium.io.FileBuffer(header + b"".join(raw for _, raw in blobs), "pbf"))
      try:
        if ts is None:
          ts = r.header().get("osmosis_replication_timestamp") or None
        osmium.apply(r, locations,
                     osmium.filter.TagFilter(*osm_factors.CONTROL_NODE_TAGS).enable_for(osmium.osm.NODE),
                     control_collector,
                     osmium.filter.EntityFilter(osmium.osm.WAY), _drivable_filter(), collector)
      finally:
        r.close()
      dt = time.perf_counter() - t0
      cost.add(prev, end, dt)
      prev = end
      step.active_s += dt
      stats.elements += len(blobs) * ENTITIES_PER_BLOB
      step.bytes_done = end
      step.units_total = cost.units()            # boundaries/ratio refine live
      step.units_done = cost.units(end)
      if collector.draw:
        emit("ways", collector.draw)
        collector.draw = []
      now = time.time()
      if now - last >= EMIT_INTERVAL_S:
        emit_stats()
        last = now
  finally:
    reader.close()
  step.bytes_done = step.bytes_total
  step.units_done = step.units_total
  step.finished = True
  emit_stats()
  return ts


# ---------------------------------------------------------------------------
# Orchestration.
# ---------------------------------------------------------------------------
def is_folder_output(out_path: str) -> bool:
  """A path without a bundle extension means "one bundle per county here"."""
  return not out_path.lower().endswith((".jsonl", ".zst", ".json"))


def run(center: tuple[float, float], radius_km: float, out_path: str, *,
        emit: Emit, stop, pbf_paths: list[str] | None = None,
        pbf_urls: list[tuple[str, str]] | None = None,
        split_counties: bool | None = None) -> int:
  """``pbf_paths``: local files, no network.  ``pbf_urls``: explicit
  ``(region_id, url)`` list instead of the Geofabrik index (tests,
  mirrors).  Default: pick regions from the index.

  ``out_path`` is a bundle file (``.jsonl.zst``/``.jsonl``) or, for
  ``split_counties`` (default: when it has no bundle extension), a folder
  that receives ``<County>.jsonl.zst`` + ``<County>.map.json`` per county and
  an ``index.json``.  Either way every bundle gets a ``.map.json`` sidecar
  for the map editor."""
  if not HAVE_OSMIUM:
    raise RuntimeError("the 'osmium' package is required for --source extract "
                       "(pip install osmium), or use --source overpass")
  split = is_folder_output(out_path) if split_counties is None else split_counties
  queried_unix = int(time.time())
  progress = RunProgress()
  stats = ParseStats()
  phase = {"name": "plan", "label": "Planning…"}
  circle_sq_mi = math.pi * radius_km ** 2 / SQ_KM_PER_SQ_MI
  cell_sq_mi = (COVER_CELL_M / 1000.0) ** 2 / SQ_KM_PER_SQ_MI
  county_left = {}   # job rid -> estimated seconds of county pass still to run

  def write_estimate_s() -> float:
    parse = progress._of("parse")
    done = sum(s.units_done for s in parse)
    total = sum(s.units_total for s in parse) or 1.0
    scale = 1.0 / max(0.05, done / total)
    return (WRITE_S_PER_PRIOR * stats.priors * scale
            + (MAP_WRITE_S_PER_WAY + ANALYSE_S_PER_WAY) * stats.ways_in_radius * scale
            + sum(county_left.values()))

  def emit_stats():
    extra = write_estimate_s() if phase["name"] != "done" else 0.0
    dl_active = any(s.started and not s.finished for s in progress._of("dl"))
    emit("stats", {
      "phase": phase["name"], "label": phase["label"],
      "frac": progress.fraction(extra), "eta_s": progress.eta_s(extra),
      "elapsed_s": time.time() - progress.t0,
      "steps": [(s.kind, s.label, s.bytes_done, s.bytes_total, s.finished)
                for s in progress.steps],
      "rates": {"dl": (progress.dl_rate() or 0.0) if dl_active else 0.0,
                "parse": progress.parse_byte_rate()},
      "elements": stats.elements, "ways": stats.ways_in_radius,
      "road_mi": stats.road_m / 1609.344, "priors": stats.priors,
      "area_sq_mi": len(stats.cells) * cell_sq_mi, "circle_sq_mi": circle_sq_mi,
    })

  # --- plan -------------------------------------------------------------
  jobs: list[_Job] = []

  def add_remote(rid: str, url: str, dest: pathlib.Path) -> None:
    fresh = dest.exists() and (time.time() - dest.stat().st_mtime) < EXTRACT_MAX_AGE_S
    if fresh:
      size = dest.stat().st_size
      emit("log", f"{rid}: cached extract {size / 1e6:,.0f} MB "
                  f"({(time.time() - dest.stat().st_mtime) / 3600:.0f} h old)")
      jobs.append(_Job(rid, dest, url, progress.add("parse", f"parse {rid}", size,
                                                    estimate_parse_units(size))))
      return
    try:
      size = remote_size(url)
    except Exception as exc:
      raise RuntimeError(f"cannot reach the extract server for {rid}: {exc}") from exc
    job = _Job(rid, dest, url, progress.add("parse", f"parse {rid}", size,
                                            estimate_parse_units(size)))
    job.dl_step = progress.add("dl", f"download {rid}", size)
    job.state = _DownloadState()
    have = job.part.stat().st_size if job.part.exists() else 0
    job.dl_step.bytes_done = min(have, size)
    emit("log", f"{rid}: stream {size / 1e6:,.0f} MB — parsing starts with the first block"
                + (f" (resuming download at {have / 1e6:,.0f} MB)" if have else ""))
    jobs.append(job)

  root = cache_root()
  if pbf_paths:
    for p in pbf_paths:
      pp = pathlib.Path(p)
      size = pp.stat().st_size
      jobs.append(_Job(pp.name, pp, None, progress.add("parse", f"parse {pp.name}", size,
                                                       estimate_parse_units(size))))
  elif pbf_urls:
    root.mkdir(parents=True, exist_ok=True)
    for rid, url in pbf_urls:
      add_remote(rid, url, root / (rid.replace("/", "_") + ".osm.pbf"))
  else:
    phase.update(name="index", label="Loading Geofabrik region index…")
    emit_stats()
    regions = pick_regions(load_index(emit, stop), center, radius_km)
    if not regions:
      raise RuntimeError("no Geofabrik extract covers that point — check lon,lat order")
    root.mkdir(parents=True, exist_ok=True)
    for r in regions:
      add_remote(r.id, r.pbf_url, root / r.cache_name)
  if split:
    for job in jobs:
      county_left[job.rid] = job.parse_step.bytes_total / COUNTY_BYTES_PER_S
  emit_stats()

  # --- stream: downloader thread runs ahead, parser follows -------------
  halt = threading.Event()
  stop_any = _AnyStop(stop, halt)
  remote = [j for j in jobs if j.state is not None]
  downloader = _Downloader(remote, stop_any, emit) if remote else None
  if downloader:
    downloader.start()

  seen: set[int] = set()
  hits: list[_Hit] = []
  controls: dict[int, int] = {}
  data_ts: list[str] = []
  try:
    for job in jobs:
      if job.state is not None:
        phase.update(name="stream", label=f"Streaming {job.rid} — parsing as it downloads")
      else:
        phase.update(name="parse", label=f"Parsing {job.rid}…")
      emit_stats()
      ts = parse_extract(job.part if job.state else job.dest, center, radius_km,
                         step=job.parse_step, stats=stats, seen=seen, hits=hits,
                         emit=emit, emit_stats=emit_stats, stop=stop_any,
                         dl_state=job.state, controls=controls)
      if ts:
        data_ts.append(ts)
      if job.state is not None:
        # Parser reached EOF ⇒ download finished; the .part is closed on
        # both sides, so it can be promoted (Windows can't rename open files).
        job.state.wait(job.state.total + 1, stop_any)   # i.e. until done (file closed)
        os.replace(job.part, job.dest)
        try:
          job.meta.unlink()
        except OSError:
          pass
      emit("log", f"{job.rid}: parsed — {stats.ways_in_radius:,} roads in radius so far")
  except BaseException:
    halt.set()
    if downloader:
      downloader.join(timeout=10)
    raise

  # --- junctions, control nodes, curves → per-road context -------------
  phase.update(name="analyse", label="Analysing junctions, signals and curves…")
  emit_stats()
  t_an = time.time()
  _analyse(hits, controls)
  emit("log", f"analysed {len(hits):,} roads, {len(controls):,} control nodes in "
              f"{time.time() - t_an:.1f}s")

  # --- counties (id-filtered passes over the finished extracts, cached) ---
  index = None
  if split:
    phase.update(name="counties", label="Finding county boundaries…")
    emit_stats()
    root.mkdir(parents=True, exist_ok=True)
    found = []
    for job in jobs:
      if stop_any.is_set():
        raise Cancelled()
      try:
        found.append(county_lib.load_counties_cached(job.dest, root))
      except Exception as exc:  # no boundaries is not fatal: roads go to "Unassigned"
        emit("log", f"{job.rid}: county boundaries unavailable ({type(exc).__name__}: {exc})")
      county_left[job.rid] = 0.0
      emit_stats()
    counties = county_lib.merge_counties(found)
    margin_km = radius_km + 3.0
    dlat = margin_km / 110.57
    dlon = margin_km / (111.32 * max(0.05, math.cos(math.radians(center[1]))))
    if counties:
      index = county_lib.CountyIndex(counties, (center[0] - dlon, center[1] - dlat,
                                                center[0] + dlon, center[1] + dlat))
    emit("log", f"counties: {len(index.counties) if index else 0} in range")

  # --- write (nearest-first so a truncated reader still gets the core) ---
  out_label = os.path.basename(out_path.rstrip("/\\")) or out_path
  phase.update(name="write", label=f"Writing {out_label}…")
  emit_stats()
  hits.sort(key=lambda h: h.dist_m)
  header = build_header_dict(
    center, radius_km, stats.priors, queried_unix, source="geofabrik",
    osm_extracts=[j.rid for j in jobs], osm_data_timestamp=min(data_ts) if data_ts else None)
  if split:
    count = _write_county_set(out_path, header, hits, index, emit)
  else:
    count = _write_bundle_atomic(out_path, header, hits)
  phase.update(name="done", label="Done")
  progress.complete()
  emit_stats()
  return count


def _priors_and_rows(hits: list[_Hit]) -> tuple[list, list[list]]:
  priors, rows = [], []
  for h in hits:
    extra = osm_factors.extra_factors(h.tags, h.length_m, h.ctx) if h.ctx is not None else None
    ps = way_priors_from_tags(h.way_id, h.tags, h.length_m, extra)
    if not ps:
      continue
    priors.extend(ps)
    attrs = h.ctx.attrs(h.tags, h.length_m) if h.ctx is not None else {}
    rows.append(map_data.way_row(h.way_id, ps[0].highway, len(ps) == 1, h.length_m,
                                 ps[0].factors, h.coords, attrs))
  return priors, rows


def _write_priors(out_path: str, header: dict, priors: list) -> int:
  tmp = out_path + ".tmp"
  raw = open(tmp, "wb")
  stream = zstd.ZstdCompressor(level=10, threads=-1).stream_writer(raw) \
    if (_HAVE_ZSTD and out_path.endswith(".zst")) else raw
  try:
    header = {**header, "record_count": len(priors)}
    stream.write(json.dumps(header, separators=(",", ":"), sort_keys=True).encode() + b"\n")
    for p in priors:
      stream.write(encode_prior_line(p))
  finally:
    if stream is not raw:
      stream.close()
    if not raw.closed:
      raw.close()
  os.replace(tmp, out_path)
  return len(priors)


def _write_bundle_atomic(out_path: str, header: dict, hits: list[_Hit]) -> int:
  """One bundle for the whole circle, plus its ``.map.json`` sidecar."""
  priors, rows = _priors_and_rows(hits)
  count = _write_priors(out_path, header, priors)
  map_data.write_map(map_data.map_path_for(out_path),
                     map_data.build_map_doc(os.path.basename(out_path),
                                            {**header, "record_count": count}, rows, None))
  return count


def _write_county_set(folder: str, header: dict, hits: list[_Hit], index, emit: Emit) -> int:
  """``<County>.jsonl.zst`` + ``<County>.map.json`` per county, and index.json."""
  out = pathlib.Path(folder)
  out.mkdir(parents=True, exist_ok=True)
  groups: dict[str, list[_Hit]] = {}
  names: dict[str, str] = {}
  for h in hits:                        # hits are nearest-first; groups keep that order
    mp = h.midpoint()
    c = index.lookup(*mp) if (index is not None and mp is not None) else None
    key = c.osm_id if c else ""
    names.setdefault(key, c.name if c else county_lib.UNASSIGNED)
    groups.setdefault(key, []).append(h)

  name_counts: dict[str, int] = {}
  for n in names.values():
    name_counts[n] = name_counts.get(n, 0) + 1
  ext = ".jsonl.zst" if _HAVE_ZSTD else ".jsonl"
  entries, total = [], 0
  for key, group in sorted(groups.items(), key=lambda kv: (kv[0] == "", names[kv[0]])):
    name = names[key]
    stem = county_lib.safe_filename(name if name_counts[name] == 1 else f"{name} ({key})")
    priors, rows = _priors_and_rows(group)
    if not priors:
      continue
    county_header = {**header, "osm_county": name, "osm_county_id": key or None,
                     "bundle_id": f"{header['bundle_id']}-{key or 'unassigned'}"}
    bundle = out / (stem + ext)
    n = _write_priors(str(bundle), county_header, priors)
    map_data.write_map(out / (stem + ".map.json"),
                       map_data.build_map_doc(bundle.name, {**county_header, "record_count": n}, rows, name))
    xs = [c for r in rows for c in r[-1][0::2]]
    ys = [c for r in rows for c in r[-1][1::2]]
    entries.append({"name": name, "osm_id": key or None, "bundle": bundle.name,
                    "map": stem + ".map.json", "ways": len(rows), "records": n,
                    "road_km": round(sum(r[3] for r in rows) / 1000.0, 1),
                    "bbox": [min(xs), min(ys), max(xs), max(ys)] if xs else None})
    total += n
    emit("log", f"{name}: {len(rows):,} roads, {n:,} records → {bundle.name}")
  map_data.write_seedset_index(out, entries, center=header.get("osm_center"),
                               radius_km=header.get("osm_radius_km"), source=header.get("source"),
                               extracts=header.get("osm_extracts"), record_count=total)
  return total


def run_cli(center, radius_km, out_path, *, pbf_paths=None) -> int:
  for s in (sys.stdout, sys.stderr):
    try:  # cp1252 consoles/pipes on Windows can't encode "→" / "…"
      s.reconfigure(errors="replace")
    except Exception:
      pass
  stop = threading.Event()
  last = [0.0]

  def emit(kind, payload):
    if kind == "log":
      print(f"[osm_extract] {payload}", flush=True)
    elif kind == "stats":
      now = time.time()
      if now - last[0] >= 1.0 or payload["phase"] == "done":
        last[0] = now
        eta = payload["eta_s"]
        print(f"[osm_extract] {payload['frac'] * 100:5.1f}%  {payload['label']:<44} "
              f"roads {payload['ways']:>8,}  {payload['road_mi']:>8,.0f} mi  "
              f"area {payload['area_sq_mi']:>7,.1f} sq mi  "
              f"eta {'  ...' if eta is None else f'{eta:5.0f}s'}", flush=True)

  try:
    n = run(center, radius_km, out_path, emit=emit, stop=stop, pbf_paths=pbf_paths)
  except KeyboardInterrupt:
    stop.set()
    print("[osm_extract] interrupted — partial downloads resume next run", file=sys.stderr)
    return 130
  print(f"[osm_extract] wrote {n:,} prior records → {out_path}")
  return 0
