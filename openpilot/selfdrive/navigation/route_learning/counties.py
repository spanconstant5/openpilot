"""County boundaries for organising seed output (one bundle per county).

Counties come from the same Geofabrik extract the roads do: OSM
``boundary=administrative`` + ``admin_level=6`` (US counties, and county
equivalents such as Louisiana parishes and independent cities).  libosmium
assembles the multipolygons; this module simplifies the rings, caches them
next to the extract, and answers "which county is this point in" through a
scanline-filled grid, so assigning hundreds of thousands of roads costs one
array lookup each.

Pure stdlib apart from the optional ``osmium`` import used by
``read_counties``; the index and cache work without it.
"""
from __future__ import annotations

import array
import json
import math
import os
import pathlib
import re
from dataclasses import dataclass

COUNTY_ADMIN_LEVEL = "6"
SIMPLIFY_DEG = 0.0003       # ~30 m: drop ring vertices closer than this to the last kept one
GRID_DEG = 0.004            # ~400 m lookup cells
NEIGHBOUR_SEARCH = 3        # cells to search around a point that lands in no county
CACHE_VERSION = 2
UNASSIGNED = "Unassigned"


@dataclass(frozen=True)
class County:
  name: str
  osm_id: str                                  # "r<id>" (relation) or "w<id>" (closed way)
  rings: tuple[tuple[tuple[float, float], ...], ...]   # even-odd: outers and holes alike
  bbox: tuple[float, float, float, float]      # west, south, east, north

  def contains(self, lon: float, lat: float) -> bool:
    w, s, e, n = self.bbox
    if not (w <= lon <= e and s <= lat <= n):
      return False
    inside = False
    for ring in self.rings:
      j = len(ring) - 1
      for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
          inside = not inside
        j = i
    return inside


def _simplify(ring: list[tuple[float, float]], tol: float = SIMPLIFY_DEG) -> list[tuple[float, float]]:
  if len(ring) <= 8:
    return ring
  out = [ring[0]]
  t2 = tol * tol
  for p in ring[1:-1]:
    q = out[-1]
    if (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2 >= t2:
      out.append(p)
  out.append(ring[-1])
  return out if len(out) >= 4 else ring


def _bbox(rings) -> tuple[float, float, float, float]:
  xs = [p[0] for r in rings for p in r]
  ys = [p[1] for r in rings for p in r]
  return (min(xs), min(ys), max(xs), max(ys))


def county_from_rings(name: str, osm_id: str, rings) -> County:
  rings = tuple(tuple((round(x, 6), round(y, 6)) for x, y in r) for r in rings if len(r) >= 4)
  return County(name, osm_id, rings, _bbox(rings))


MIN_MEMBERS_PRESENT = 0.85   # county mostly outside this extract -> leave it to its own extract
MAX_GAP_FRACTION = 0.35      # closing segments vs ring perimeter


def _dist_m(a: tuple[float, float], b: tuple[float, float]) -> float:
  kx = 111_320.0 * math.cos(math.radians((a[1] + b[1]) / 2))
  return math.hypot((a[0] - b[0]) * kx, (a[1] - b[1]) * 110_574.0)


def chain_rings(ways: list[list[int]], loc: dict[int, tuple[float, float]]
                ) -> tuple[list[list[tuple[float, float]]], float, float]:
  """Join member ways into closed rings.

  Geofabrik clips extracts at the region edge, so a county on a lakeshore or
  state line can be missing a few boundary ways.  Libosmium rejects such an
  area outright; here open chains are closed by joining nearest open ends.
  Returns (rings, gap_m, perimeter_m) so the caller can judge the repair.
  """
  segs = [[n for n in w if n in loc] for w in ways]
  segs = [s for s in segs if len(s) >= 2]
  ends: dict[int, list[int]] = {}
  for i, s in enumerate(segs):
    ends.setdefault(s[0], []).append(i)
    ends.setdefault(s[-1], []).append(i)
  used = [False] * len(segs)

  def take(node: int, exclude: int) -> list[int] | None:
    for j in ends.get(node, ()):
      if not used[j] and j != exclude:
        used[j] = True
        s = segs[j]
        return s if s[0] == node else s[::-1]
    return None

  closed: list[list[int]] = []
  open_chains: list[list[int]] = []
  for i, s in enumerate(segs):
    if used[i]:
      continue
    used[i] = True
    chain = list(s)
    while chain[0] != chain[-1]:
      nxt = take(chain[-1], i)
      if nxt is None:
        prv = take(chain[0], i)
        if prv is None:
          break
        chain = prv[::-1][:-1] + chain
      else:
        chain += nxt[1:]
    (closed if chain[0] == chain[-1] else open_chains).append(chain)

  gap = 0.0
  pts_open = [[loc[n] for n in c] for c in open_chains]
  rings = [[loc[n] for n in c] for c in closed]
  while pts_open:
    cur = pts_open.pop()
    while True:
      tail = cur[-1]
      best, best_d, rev = -1, _dist_m(tail, cur[0]), False
      for j, c in enumerate(pts_open):
        for end, r in ((c[0], False), (c[-1], True)):
          d = _dist_m(tail, end)
          if d < best_d:
            best, best_d, rev = j, d, r
      gap += best_d
      if best < 0:
        cur.append(cur[0])
        rings.append(cur)
        break
      nxt = pts_open.pop(best)
      cur += nxt[::-1] if rev else nxt
  perimeter = sum(_dist_m(a, b) for r in rings for a, b in zip(r, r[1:]))
  return rings, gap, perimeter


def read_counties(pbf_path: str | os.PathLike) -> list[County]:
  """Every admin_level-6 boundary in a PBF, in three id-filtered passes
  (relations, member ways, their nodes) â€” libosmium skips everything else,
  so a 350 MB state takes ~2 s."""
  import osmium
  path = str(pbf_path)
  wanted: dict[str, tuple[str, list[int]]] = {}
  for r in (osmium.FileProcessor(path, osmium.osm.RELATION)
            .with_filter(osmium.filter.TagFilter(("admin_level", COUNTY_ADMIN_LEVEL)))):
    name = r.tags.get("name") or r.tags.get("official_name")
    if name and r.tags.get("boundary") == "administrative":
      wanted[f"r{r.id}"] = (name, [m.ref for m in r.members if m.type == "w"])
  member_ids = {w for _, ws in wanted.values() for w in ws}

  nodes_of: dict[int, list[int]] = {}
  if member_ids:
    for w in (osmium.FileProcessor(path, osmium.osm.WAY)
              .with_filter(osmium.filter.IdFilter(member_ids))):
      nodes_of[w.id] = [n.ref for n in w.nodes]
  # Counties mapped as a single closed way rather than a relation.
  for w in (osmium.FileProcessor(path, osmium.osm.WAY)
            .with_filter(osmium.filter.TagFilter(("admin_level", COUNTY_ADMIN_LEVEL)))):
    name = w.tags.get("name")
    if name and w.tags.get("boundary") == "administrative" and len(w.nodes) >= 4 \
       and w.nodes[0].ref == w.nodes[-1].ref:
      nodes_of[w.id] = [n.ref for n in w.nodes]
      wanted[f"w{w.id}"] = (name, [w.id])

  node_ids = {n for ns in nodes_of.values() for n in ns}
  loc: dict[int, tuple[float, float]] = {}
  if node_ids:
    for n in osmium.FileProcessor(path, osmium.osm.NODE).with_filter(osmium.filter.IdFilter(node_ids)):
      if n.location.valid():
        loc[n.id] = (n.location.lon, n.location.lat)

  out: list[County] = []
  for osm_id, (name, way_ids) in wanted.items():
    present = [nodes_of[w] for w in way_ids if w in nodes_of]
    if not way_ids or len(present) < MIN_MEMBERS_PRESENT * len(way_ids):
      continue
    rings, gap, perimeter = chain_rings(present, loc)
    rings = [_simplify(r) for r in rings if len(r) >= 4]
    if rings and perimeter > 0 and gap <= MAX_GAP_FRACTION * perimeter:
      out.append(county_from_rings(name, osm_id, rings))
  return out


def merge_counties(lists: list[list[County]]) -> list[County]:
  """Counties from several extracts: one per OSM id, the most complete copy."""
  best: dict[str, County] = {}
  for counties in lists:
    for c in counties:
      prev = best.get(c.osm_id)
      if prev is None or sum(map(len, c.rings)) > sum(map(len, prev.rings)):
        best[c.osm_id] = c
  return list(best.values())


def _cache_path(pbf: pathlib.Path) -> pathlib.Path:
  return pbf.with_name(pbf.name + ".counties.json")


def load_counties_cached(pbf_path: str | os.PathLike, cache_dir: str | os.PathLike | None = None) -> list[County]:
  """``read_counties`` with a JSON cache keyed on the extract's size+mtime."""
  pbf = pathlib.Path(pbf_path)
  st = pbf.stat()
  key = {"v": CACHE_VERSION, "size": st.st_size, "mtime": int(st.st_mtime)}
  cache = _cache_path(pbf) if cache_dir is None else pathlib.Path(cache_dir) / (pbf.name + ".counties.json")
  try:
    doc = json.loads(cache.read_text(encoding="utf-8"))
    if doc.get("key") == key:
      return [county_from_rings(c["name"], c["id"], c["rings"]) for c in doc["counties"]]
  except (OSError, ValueError, KeyError, TypeError):
    pass
  counties = read_counties(pbf)
  doc = {"key": key, "counties": [{"name": c.name, "id": c.osm_id, "rings": c.rings} for c in counties]}
  try:
    tmp = cache.with_name(cache.name + ".tmp")
    tmp.write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, cache)
  except OSError:
    pass   # read-only location: just don't cache
  return counties


class CountyIndex:
  """Grid over ``bbox`` whose cells hold the county containing the cell centre."""

  def __init__(self, counties: list[County], bbox: tuple[float, float, float, float],
               cell_deg: float = GRID_DEG):
    w, s, e, n = bbox
    self.w, self.s, self.cell = w, s, cell_deg
    self.cols = max(1, int(math.ceil((e - w) / cell_deg)))
    self.rows = max(1, int(math.ceil((n - s) / cell_deg)))
    self.counties = [c for c in counties
                     if not (c.bbox[2] < w or c.bbox[0] > e or c.bbox[3] < s or c.bbox[1] > n)]
    self.grid = array.array("H", bytes(2 * self.rows * self.cols))
    self._fill()

  def _fill(self) -> None:
    cell, w, s, rows, cols = self.cell, self.w, self.s, self.rows, self.cols
    buckets: list[list[tuple[int, float, float, float, float]]] = [[] for _ in range(rows)]
    for ci, c in enumerate(self.counties, 1):
      for ring in c.rings:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
          if y1 == y2:
            continue
          lo, hi = (y1, y2) if y1 < y2 else (y2, y1)
          r0 = max(0, math.ceil((lo - s) / cell - 0.5))
          r1 = min(rows - 1, math.floor((hi - s) / cell - 0.5))
          for r in range(r0, r1 + 1):
            buckets[r].append((ci, x1, y1, x2, y2))
    grid = self.grid
    for r, edges in enumerate(buckets):
      if not edges:
        continue
      y = s + (r + 0.5) * cell
      xs_by_county: dict[int, list[float]] = {}
      for ci, x1, y1, x2, y2 in edges:
        if (y1 <= y < y2) or (y2 <= y < y1):
          xs_by_county.setdefault(ci, []).append(x1 + (y - y1) * (x2 - x1) / (y2 - y1))
      base = r * cols
      for ci, xs in xs_by_county.items():
        xs.sort()
        for a, b in zip(xs[0::2], xs[1::2]):
          c0 = max(0, math.ceil((a - w) / cell - 0.5))
          c1 = min(cols - 1, math.floor((b - w) / cell - 0.5))
          for col in range(c0, c1 + 1):
            grid[base + col] = ci

  def lookup(self, lon: float, lat: float) -> County | None:
    col = int((lon - self.w) / self.cell)
    row = int((lat - self.s) / self.cell)
    if 0 <= row < self.rows and 0 <= col < self.cols:
      ci = self.grid[row * self.cols + col]
      if ci:
        return self.counties[ci - 1]
    # Thin slivers / coastline: exact test, then nearest filled cell.
    for c in self.counties:
      if c.contains(lon, lat):
        return c
    for d in range(1, NEIGHBOUR_SEARCH + 1):
      for rr in range(row - d, row + d + 1):
        for cc in range(col - d, col + d + 1):
          if 0 <= rr < self.rows and 0 <= cc < self.cols and max(abs(rr - row), abs(cc - col)) == d:
            ci = self.grid[rr * self.cols + cc]
            if ci:
              return self.counties[ci - 1]
    return None


_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def safe_filename(name: str) -> str:
  """County name -> a Windows-safe file stem ("St. Clair County" stays readable)."""
  stem = _UNSAFE.sub("_", name).strip(" .")
  return stem[:120] or "county"
