"""On-car: score candidate routes with the seeded per-road factors.

navd hands every alternative the routing provider returns to
``av_route.select_route``.  This is the ``SupplementalEvidenceProvider``
for it: it walks the route polyline, matches it to the seeded OSM roads
and reports each factor as a length-weighted, confidence-weighted mean.

Seeds: copy seed-set folders (the ``*.map.json`` sidecars are what is read;
bundles are not needed for this) to ``/data/media/0/route_learning/seeds``
(``ROUTE_SEED_DIR`` overrides).  Each sidecar is converted once into a
compact numpy cache under ``seeds/.cache`` (rebuilt when the file changes,
e.g. after a map-editor save) and only files whose bounds touch the route
are loaded.  No seeds → no evidence → stock route scoring, unchanged.

Matching: the route is resampled every ``SAMPLE_M``; a sample takes the
nearest seeded segment within ``MATCH_RADIUS_M`` whose direction agrees
within ``HEADING_TOL_DEG`` (one-way roads only forwards, so the two
carriageways of a divided road are told apart).  Samples on excluded
roads, or matching nothing, count as "no evidence".

Per factor:  value = Σ conf·score / Σ conf over matched samples,
             confidence = Σ conf / (100 · all samples)
so a route only half covered by seeds reports half the confidence, and
av_route weighs it accordingly.  Nothing here ever raises into navd.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import pathlib
import threading
import time

import numpy as np

try:
  from openpilot.selfdrive.navigation.route_learning.map_data import F, FACTORS, MapError, load_map
except ImportError:  # pragma: no cover
  import sys
  sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
  from map_data import F, FACTORS, MapError, load_map  # type: ignore

try:
  from openpilot.selfdrive.navigation.av_route import FactorEvidence
except ImportError:  # branches without av_route (and PC tools): same shape
  from dataclasses import dataclass as _dc

  @_dc(frozen=True)
  class FactorEvidence:  # type: ignore[no-redef]
    value: float
    confidence: float
    detail: str = ""

DEFAULT_SEED_DIR = "/data/media/0/route_learning/seeds"
CACHE_VERSION = 1
SAMPLE_M = 25.0
MAX_SAMPLES = 6000          # 150 km at 25 m; longer routes are sampled more coarsely
MATCH_RADIUS_M = 20.0
HEADING_TOL_DEG = 45.0
CELL_M = 100.0
SCAN_DEPTH = 4
KY = 110_574.0


def seed_dir() -> pathlib.Path:
  return pathlib.Path(os.environ.get("ROUTE_SEED_DIR", DEFAULT_SEED_DIR))


def _kx(lat: float) -> float:
  return 111_320.0 * max(0.05, math.cos(math.radians(lat)))


class SeedIndex:
  """Segments of one sidecar, gridded for nearest-road lookups."""

  def __init__(self, arrays: dict):
    self.seg = arrays["seg"]            # float64 [S, 4]: lon1, lat1, lon2, lat2
    self.seg_way = arrays["seg_way"]    # int32 [S]
    self.scores = arrays["scores"]      # uint8 [W, NF]
    self.confs = arrays["confs"]        # uint8 [W, NF], 0 = no evidence
    self.oneway = arrays["oneway"]      # bool [W]
    self.excluded = arrays["excluded"]  # bool [W]
    self.cell_keys = arrays["cell_keys"]  # int64 [E] sorted
    self.cell_segs = arrays["cell_segs"]  # int32 [E]
    self.grid = arrays["grid"]          # float64 [4]: lon0, lat0, dlon, dlat
    self.bbox = arrays["bbox"]          # float64 [4]
    self.factors = [str(x) for x in arrays["factors"]]

  @staticmethod
  def build(doc: dict) -> dict:
    rows = doc["ways"]
    nf = len(FACTORS)
    scores = np.zeros((len(rows), nf), np.uint8)
    confs = np.zeros((len(rows), nf), np.uint8)
    oneway = np.zeros(len(rows), bool)
    excluded = np.zeros(len(rows), bool)
    segs, seg_way = [], []
    for w, row in enumerate(rows):
      for k, sc in enumerate(row[F["f"]]):
        if sc is not None:
          scores[w, k], confs[w, k] = sc[0], sc[1]
      oneway[w] = bool(row[F["oneway"]])
      excluded[w] = bool(row[F["x"]])
      c = np.asarray(row[F["coords"]], np.float64).reshape(-1, 2)
      if len(c) >= 2:
        segs.append(np.hstack([c[:-1], c[1:]]))
        seg_way.append(np.full(len(c) - 1, w, np.int32))
    seg = np.vstack(segs) if segs else np.zeros((0, 4))
    seg_way_a = np.concatenate(seg_way) if seg_way else np.zeros(0, np.int32)
    if len(seg):
      lons, lats = seg[:, [0, 2]], seg[:, [1, 3]]
      bbox = np.array([lons.min(), lats.min(), lons.max(), lats.max()])
    else:
      bbox = np.zeros(4)
    mid_lat = (bbox[1] + bbox[3]) / 2
    dlon, dlat = CELL_M / _kx(mid_lat), CELL_M / KY
    lon0, lat0 = bbox[0] - 2 * dlon, bbox[1] - 2 * dlat
    pad_lon, pad_lat = MATCH_RADIUS_M / _kx(mid_lat) * 1.5, MATCH_RADIUS_M / KY * 1.5
    if len(seg):
      ix0 = np.floor((np.minimum(seg[:, 0], seg[:, 2]) - pad_lon - lon0) / dlon).astype(np.int64)
      ix1 = np.floor((np.maximum(seg[:, 0], seg[:, 2]) + pad_lon - lon0) / dlon).astype(np.int64)
      iy0 = np.floor((np.minimum(seg[:, 1], seg[:, 3]) - pad_lat - lat0) / dlat).astype(np.int64)
      iy1 = np.floor((np.maximum(seg[:, 1], seg[:, 3]) + pad_lat - lat0) / dlat).astype(np.int64)
      nx, ny = ix1 - ix0 + 1, iy1 - iy0 + 1
      cnt = nx * ny
      seg_ids = np.repeat(np.arange(len(seg), dtype=np.int32), cnt)
      local = np.arange(cnt.sum()) - np.repeat(np.cumsum(cnt) - cnt, cnt)
      cx = np.repeat(ix0, cnt) + local % np.repeat(nx, cnt)
      cy = np.repeat(iy0, cnt) + local // np.repeat(nx, cnt)
      keys = cy * (1 << 31) + cx
      order = np.argsort(keys, kind="stable")
      cell_keys, cell_segs = keys[order], seg_ids[order]
    else:
      cell_keys, cell_segs = np.zeros(0, np.int64), np.zeros(0, np.int32)
    return {"seg": seg, "seg_way": seg_way_a, "scores": scores, "confs": confs, "oneway": oneway,
            "excluded": excluded, "cell_keys": cell_keys, "cell_segs": cell_segs,
            "grid": np.array([lon0, lat0, dlon, dlat]), "bbox": bbox, "factors": np.array(FACTORS)}

  def match(self, pts: np.ndarray, heading: np.ndarray, best_d: np.ndarray, best_way: np.ndarray,
            best_file: np.ndarray, file_no: int) -> None:
    """Update per-sample best matches (in place) with this file's roads."""
    if not len(self.cell_keys):
      return
    lon0, lat0, dlon, dlat = self.grid
    keys = (np.floor((pts[:, 1] - lat0) / dlat).astype(np.int64) * (1 << 31)
            + np.floor((pts[:, 0] - lon0) / dlon).astype(np.int64))
    lo = np.searchsorted(self.cell_keys, keys, "left")
    hi = np.searchsorted(self.cell_keys, keys, "right")
    cnt = hi - lo
    total = int(cnt.sum())
    if total == 0:
      return
    samp = np.repeat(np.arange(len(pts)), cnt)
    entry = np.repeat(lo - (np.cumsum(cnt) - cnt), cnt) + np.arange(total)
    segi = self.cell_segs[entry]
    s = self.seg[segi]
    kx = 111_320.0 * np.maximum(0.05, np.cos(np.radians(pts[samp, 1])))
    ax, ay = (s[:, 0] - pts[samp, 0]) * kx, (s[:, 1] - pts[samp, 1]) * KY
    bx, by = (s[:, 2] - pts[samp, 0]) * kx, (s[:, 3] - pts[samp, 1]) * KY
    vx, vy = bx - ax, by - ay
    vv = vx * vx + vy * vy
    t = np.clip(-(ax * vx + ay * vy) / np.where(vv > 0, vv, 1.0), 0.0, 1.0)
    d = np.hypot(ax + t * vx, ay + t * vy)
    seg_heading = np.arctan2(vx, vy)
    cosang = np.cos(seg_heading - heading[samp])
    way = self.seg_way[segi]
    tol = math.cos(math.radians(HEADING_TOL_DEG))
    ok = (d <= MATCH_RADIUS_M) & (vv > 0) & np.where(self.oneway[way], cosang >= tol, np.abs(cosang) >= tol)
    if not ok.any():
      return
    samp, d, way = samp[ok], d[ok], way[ok]
    order = np.lexsort((d, samp))
    samp, d, way = samp[order], d[order], way[order]
    first = np.r_[True, samp[1:] != samp[:-1]]
    samp, d, way = samp[first], d[first], way[first]
    better = d < best_d[samp]
    idx = samp[better]
    best_d[idx] = d[better]
    best_way[idx] = way[better]
    best_file[idx] = file_no


def resample(coords: np.ndarray, step: float = SAMPLE_M, limit: int = MAX_SAMPLES) -> tuple[np.ndarray, np.ndarray]:
  """Points every ``step`` metres along a lon/lat polyline and the heading there."""
  coords = np.asarray(coords, np.float64).reshape(-1, 2)
  if len(coords) < 2:
    return np.zeros((0, 2)), np.zeros(0)
  kx = 111_320.0 * np.maximum(0.05, np.cos(np.radians(coords[:-1, 1])))
  dx = np.diff(coords[:, 0]) * kx
  dy = np.diff(coords[:, 1]) * KY
  seglen = np.hypot(dx, dy)
  cum = np.r_[0.0, np.cumsum(seglen)]
  total = cum[-1]
  if total <= 0:
    return np.zeros((0, 2)), np.zeros(0)
  n = int(min(limit, max(2, round(total / step) + 1)))
  along = np.linspace(0.0, total, n)
  pts = np.column_stack([np.interp(along, cum, coords[:, i]) for i in (0, 1)])
  seg = np.clip(np.searchsorted(cum, along, "right") - 1, 0, len(seglen) - 1)
  # Skip zero-length pieces: heading of the nearest real segment.
  heading = np.arctan2(dx, dy)
  valid = seglen > 0
  if not valid.all() and valid.any():
    idx = np.where(valid, np.arange(len(valid)), -1)
    idx = np.maximum.accumulate(idx)
    idx[idx < 0] = np.argmax(valid)
    heading = heading[idx]
  return pts, heading[seg]


class SeedEvidenceProvider:
  """``av_route.SupplementalEvidenceProvider`` backed by seed sidecars."""

  def __init__(self, root: str | os.PathLike | None = None, log=None):
    self.root = pathlib.Path(root) if root is not None else seed_dir()
    self.cache_dir = self.root / ".cache"
    self._log = log
    self._lock = threading.Lock()
    self._manifest: dict[str, dict] = {}       # path -> {"key":..., "bbox": [...], "cache": str}
    self._loaded: dict[str, SeedIndex] = {}
    self._scanned = 0.0
    self.last_stats: dict = {}

  # -- discovery + cache -------------------------------------------------------
  def files(self) -> list[pathlib.Path]:
    if not self.root.is_dir():
      return []
    out = []
    for dirpath, dirnames, filenames in os.walk(self.root):
      depth = len(pathlib.Path(dirpath).relative_to(self.root).parts)
      dirnames[:] = [] if depth >= SCAN_DEPTH else sorted(d for d in dirnames if not d.startswith("."))
      out += [pathlib.Path(dirpath) / f for f in sorted(filenames) if f.endswith(".map.json")]
    return out

  def _cache_path(self, path: pathlib.Path) -> pathlib.Path:
    h = hashlib.sha1(str(path).encode()).hexdigest()[:16]
    return self.cache_dir / f"{h}.npz"

  def _load_manifest(self) -> None:
    try:
      self._manifest = json.loads((self.cache_dir / "manifest.json").read_text())
    except (OSError, ValueError):
      self._manifest = {}

  def _save_manifest(self) -> None:
    try:
      self.cache_dir.mkdir(parents=True, exist_ok=True)
      tmp = self.cache_dir / "manifest.json.tmp"
      tmp.write_text(json.dumps(self._manifest))
      os.replace(tmp, self.cache_dir / "manifest.json")
    except OSError:
      pass

  def _ensure(self, path: pathlib.Path) -> dict | None:
    """Manifest entry for ``path``, building its cache if stale."""
    st = path.stat()
    key = [CACHE_VERSION, st.st_size, int(st.st_mtime)]
    entry = self._manifest.get(str(path))
    cache = self._cache_path(path)
    if entry and entry.get("key") == key and (cache.exists() or str(path) in self._loaded):
      return entry
    t0 = time.monotonic()
    try:
      arrays = SeedIndex.build(load_map(path))
    except (OSError, ValueError, KeyError, TypeError, MapError) as exc:
      self._note(f"seed file unreadable: {path.name}: {exc}")
      return None
    self._loaded.pop(str(path), None)            # rebuilt: drop any stale in-memory copy
    entry = {"key": key, "bbox": [float(v) for v in arrays["bbox"]], "cache": cache.name}
    try:
      self.cache_dir.mkdir(parents=True, exist_ok=True)
      tmp = cache.with_name(cache.stem + ".tmp.npz")
      np.savez(tmp, **arrays)
      os.replace(tmp, cache)
    except OSError as exc:                         # read-only storage: keep it in memory instead
      self._note(f"seed cache not writable: {exc}")
      entry["cache"] = None
      self._loaded[str(path)] = SeedIndex(arrays)
    self._manifest[str(path)] = entry
    self._note(f"seed cache built: {path.name} ({len(arrays['scores'])} roads, "
               f"{time.monotonic() - t0:.1f}s)")
    return entry

  def refresh(self) -> list[tuple[pathlib.Path, dict]]:
    with self._lock:
      if not self._manifest:
        self._load_manifest()
      out = []
      for p in self.files():
        e = self._ensure(p)
        if e is not None:
          out.append((p, e))
      live = {str(p) for p, _ in out}
      stale = [k for k in self._manifest if k not in live]
      for k in stale:
        self._manifest.pop(k, None)
        self._loaded.pop(k, None)
      self._save_manifest()
      self._scanned = time.monotonic()
      return out

  def _index(self, path: pathlib.Path, entry: dict) -> SeedIndex | None:
    idx = self._loaded.get(str(path))
    if idx is None and entry.get("cache"):
      try:
        with np.load(self.cache_dir / entry["cache"], allow_pickle=False) as z:
          idx = SeedIndex({k: z[k] for k in z.files})
      except (OSError, ValueError, KeyError):
        return None
      self._loaded[str(path)] = idx
    return idx

  def prewarm(self) -> threading.Thread:
    """Build caches in the background so the first route isn't delayed."""
    t = threading.Thread(target=self._safe_refresh, name="seed-prewarm", daemon=True)
    t.start()
    return t

  def _safe_refresh(self):
    try:
      self.refresh()
    except Exception as exc:  # never take navd down
      self._note(f"seed prewarm failed: {type(exc).__name__}: {exc}")

  def _note(self, msg: str) -> None:
    if self._log is not None:
      try:
        self._log(msg)
      except Exception:
        pass

  # -- evidence ------------------------------------------------------------------
  def evidence(self, route: dict, coordinates: np.ndarray) -> dict:
    try:
      return self._evidence(coordinates)
    except Exception as exc:
      self._note(f"seed evidence failed: {type(exc).__name__}: {exc}")
      return {}

  def _evidence(self, coordinates: np.ndarray) -> dict:
    pts, heading = resample(coordinates)
    self.last_stats = {"samples": len(pts), "matched": 0, "files": 0}
    if not len(pts):
      return {}
    entries = self.refresh() if (not self._manifest or time.monotonic() - self._scanned > 60) \
      else [(pathlib.Path(k), v) for k, v in self._manifest.items()]
    w, s, e, n = pts[:, 0].min(), pts[:, 1].min(), pts[:, 0].max(), pts[:, 1].max()
    best_d = np.full(len(pts), np.inf)
    best_way = np.full(len(pts), -1, np.int64)
    best_file = np.full(len(pts), -1, np.int64)
    used: list[SeedIndex] = []
    for path, entry in entries:
      bw, bs, be, bn = entry["bbox"]
      if be < w or bw > e or bn < s or bs > n:
        continue
      idx = self._index(path, entry)
      if idx is None:
        continue
      used.append(idx)
      idx.match(pts, heading, best_d, best_way, best_file, len(used) - 1)
    matched = best_way >= 0
    self.last_stats.update(matched=int(matched.sum()), files=len(used))
    if not matched.any():
      return {}
    nf = len(FACTORS)
    num = np.zeros(nf)
    den = np.zeros(nf)
    for fi, idx in enumerate(used):
      sel = matched & (best_file == fi)
      if not sel.any():
        continue
      ways = best_way[sel]
      keep = ~idx.excluded[ways]
      ways = ways[keep]
      if not len(ways):
        continue
      col = [idx.factors.index(name) if name in idx.factors else None for name in FACTORS]
      for k, c in enumerate(col):
        if c is None:
          continue
        conf = idx.confs[ways, c].astype(np.float64)
        num[k] += float((conf * idx.scores[ways, c]).sum())
        den[k] += float(conf.sum())
    coverage = float(matched.mean())
    out = {}
    for k, name in enumerate(FACTORS):
      if den[k] <= 0:
        continue
      out[name] = FactorEvidence(float(num[k] / den[k]), float(den[k] / (100.0 * len(pts))),
                                 f"seed: {coverage:.0%} of route matched")
    return out
