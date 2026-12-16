"""Road worlds for the nav simulator.

A world is a directed road graph whose geometry lives in two frames at once:
local east/north meters around an origin (for driving physics) and
(longitude, latitude) (for everything openpilot's navigation stack consumes:
navRoute, navInstruction, the map renderer and the AV route selector).

Worlds come from two places:

* ``procedural_city`` builds a random warped street grid with arterials, a
  primary road and a divided highway with diamond interchanges, placed inside
  one of the AV-friendly navigation pilot regions.  Every way carries
  synthetic AV evidence (lane markings, traffic control) so Blended and Chill
  have something to trade, and that evidence is labelled synthetic.
* ``from_route_learning_map`` loads a ``route-learning-map-v2`` sidecar
  written by ``selfdrive/navigation/route_learning`` (the OSM seeder / map
  editor), so the simulator drives real county road layouts with the seeded
  per-way factor scores.
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field

import numpy as np

from openpilot.selfdrive.navigation.av_route import PILOT_REGIONS, FactorEvidence
from openpilot.selfdrive.navigation.renderer import MAJOR, MEDIUM, STREET, MINOR, TRACK
from openpilot.selfdrive.navigation.route import METERS_PER_DEGREE, nearest_segment

LANE_WIDTH = 3.6  # m
SAMPLE_SPACING = 15.0  # m between polyline vertices on curved roads

# Default speeds (m/s) and lanes per direction by renderer road class.
CLASS_SPEED = {MAJOR: 22.4, MEDIUM: 17.9, STREET: 11.2, MINOR: 8.9, TRACK: 6.7}
CLASS_LANES = {MAJOR: 2, MEDIUM: 2, STREET: 1, MINOR: 1, TRACK: 1}
MOTORWAY_SPEED = 29.1  # 65 mph
RAMP_SPEED = 15.6

# OSM highway tag -> renderer class, matching renderer.road_style for the tags the seeder keeps.
HIGHWAY_CLASS = {
  'motorway': MAJOR, 'trunk': MAJOR, 'primary': MAJOR,
  'secondary': MEDIUM, 'tertiary': MEDIUM,
  'motorway_link': STREET, 'trunk_link': STREET, 'primary_link': STREET,
  'secondary_link': MINOR, 'tertiary_link': MINOR, 'service': MINOR, 'alley': MINOR,
  'residential': STREET, 'unclassified': STREET, 'living_street': STREET, 'road': STREET,
  'track': TRACK,
}


@dataclass
class Way:
  """One road between two junctions, drawn and driven along its polyline."""
  points: np.ndarray  # (n, 2) local meters, east/north
  style: int  # renderer road class
  name: str
  speed: float  # m/s
  lanes: int  # per direction
  oneway: bool
  kind: str = 'road'  # 'road', 'motorway' or 'ramp'
  evidence: dict[str, tuple[float, float]] = field(default_factory=dict)  # factor -> (score 0..100, confidence 0..1)
  synthetic_evidence: bool = False

  @property
  def length(self) -> float:
    return float(np.linalg.norm(np.diff(self.points, axis=0), axis=1).sum())


@dataclass
class Edge:
  """A directed traversal of a way."""
  index: int
  way: int
  start: int  # node index
  end: int
  reverse: bool  # traverses the way's points backwards

  def points(self, world: World) -> np.ndarray:
    pts = world.ways[self.way].points
    return pts[::-1] if self.reverse else pts


class World:
  def __init__(self, origin: tuple[float, float], name: str = 'world'):
    self.origin = (float(origin[0]), float(origin[1]))  # (longitude, latitude)
    self.name = name
    self.nodes: list[np.ndarray] = []
    self.ways: list[Way] = []
    self.edges: list[Edge] = []
    self.out_edges: dict[int, list[int]] = {}
    self._node_index: dict[tuple[int, int], int] = {}
    self._grid: dict[tuple[int, int], list[tuple[int, int]]] | None = None
    self._segments: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None

  # ---- frames ----------------------------------------------------------------------------------------------------
  @property
  def scale(self) -> np.ndarray:
    return np.array([METERS_PER_DEGREE * math.cos(math.radians(self.origin[1])), METERS_PER_DEGREE])

  def to_lonlat(self, points) -> np.ndarray:
    return np.asarray(points, dtype=np.float64) / self.scale + np.array(self.origin)

  def to_local(self, lonlat) -> np.ndarray:
    return (np.asarray(lonlat, dtype=np.float64) - np.array(self.origin)) * self.scale

  # ---- construction ----------------------------------------------------------------------------------------------
  def node(self, point) -> int:
    key = (int(round(point[0] * 10)), int(round(point[1] * 10)))  # 10 cm snapping
    if key not in self._node_index:
      self._node_index[key] = len(self.nodes)
      self.nodes.append(np.array(point, dtype=np.float64))
      self.out_edges[self._node_index[key]] = []
    return self._node_index[key]

  def add_way(self, points, style: int, name: str, *, speed: float | None = None, lanes: int | None = None,
              oneway: bool = False, kind: str = 'road', evidence: dict | None = None, synthetic: bool = False) -> int:
    points = np.asarray(points, dtype=np.float64)
    if len(points) < 2 or (len(points) == 2 and np.linalg.norm(points[-1] - points[0]) < 1.0):
      return -1
    way = Way(points, style, name, speed if speed is not None else CLASS_SPEED[style],
              lanes if lanes is not None else CLASS_LANES[style], oneway, kind, evidence or {}, synthetic)
    self.ways.append(way)
    w = len(self.ways) - 1
    a, b = self.node(points[0]), self.node(points[-1])
    for start, end, reverse in ((a, b, False), (b, a, True)):
      if reverse and oneway:
        continue
      self.edges.append(Edge(len(self.edges), w, start, end, reverse))
      self.out_edges[start].append(len(self.edges) - 1)
    self._grid = None
    self._segments = None
    return w

  # ---- queries ---------------------------------------------------------------------------------------------------
  def segments(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Every polyline segment as (starts, ends, way index), local meters."""
    if self._segments is None:
      starts, ends, ways = [], [], []
      for i, way in enumerate(self.ways):
        starts.append(way.points[:-1])
        ends.append(way.points[1:])
        ways.append(np.full(len(way.points) - 1, i))
      self._segments = (np.concatenate(starts), np.concatenate(ends), np.concatenate(ways))
    return self._segments

  def _segment_grid(self, cell: float = 100.0):
    if self._grid is None:
      starts, ends, _ = self.segments()
      grid: dict[tuple[int, int], list[int]] = {}
      lo = np.floor(np.minimum(starts, ends) / cell).astype(int)
      hi = np.floor(np.maximum(starts, ends) / cell).astype(int)
      for i, ((x0, y0), (x1, y1)) in enumerate(zip(lo.tolist(), hi.tolist(), strict=True)):
        for gx in range(x0, x1 + 1):
          for gy in range(y0, y1 + 1):
            grid.setdefault((gx, gy), []).append(i)
      self._grid = grid  # type: ignore[assignment]
    return self._grid

  def nearest_way(self, point, max_distance: float = 55.0) -> tuple[int, float]:
    """(way index, distance) of the closest road to a local point, or (-1, inf) beyond max_distance."""
    cell = 100.0
    grid = self._segment_grid(cell)
    starts, ends, ways = self.segments()
    gx, gy = int(math.floor(point[0] / cell)), int(math.floor(point[1] / cell))
    reach = int(math.ceil(max_distance / cell))
    candidates = sorted({i for dx in range(-reach, reach + 1) for dy in range(-reach, reach + 1)
                         for i in grid.get((gx + dx, gy + dy), ())})
    if not candidates:
      return -1, math.inf
    idx = np.array(candidates)
    seg, _, distance = nearest_segment(starts[idx], ends[idx], np.asarray(point, dtype=np.float64))
    if distance > max_distance:
      return -1, math.inf
    return int(ways[idx[seg]]), distance

  def bounds(self) -> tuple[np.ndarray, np.ndarray]:
    pts = np.array(self.nodes)
    return pts.min(axis=0), pts.max(axis=0)

  def drivable_nodes(self) -> list[int]:
    """Nodes with an exit that are not on motorway/ramps (trip endpoints)."""
    ok = []
    for n, out in self.out_edges.items():
      if out and all(self.ways[self.edges[e].way].kind == 'road' for e in out):
        ok.append(n)
    return ok

  # ---- openpilot integration -------------------------------------------------------------------------------------
  def classify(self, coordinates: np.ndarray) -> np.ndarray:
    """av_route.RoadClassifier: renderer road class of each (longitude, latitude), -1 when off the map."""
    local = self.to_local(np.asarray(coordinates, dtype=np.float64).reshape((-1, 2)))
    result = np.full(len(local), -1, dtype=int)
    for i, point in enumerate(local):
      way, _ = self.nearest_way(point)
      if way >= 0:
        result[i] = self.ways[way].style
    return result

  def route_evidence(self, ways_with_length: list[tuple[int, float]]) -> dict[str, FactorEvidence]:
    """Length-weighted mean of the per-way factor evidence along a route."""
    totals: dict[str, list[float]] = {}
    total_length = sum(length for _, length in ways_with_length) or 1.0
    synthetic = False
    for way_index, length in ways_with_length:
      way = self.ways[way_index]
      synthetic |= way.synthetic_evidence
      for name, (score, confidence) in way.evidence.items():
        acc = totals.setdefault(name, [0.0, 0.0, 0.0])  # score*conf*len, conf*len, len
        acc[0] += score * confidence * length
        acc[1] += confidence * length
        acc[2] += length
    out = {}
    for name, (weighted, conf_len, _length) in totals.items():
      if conf_len <= 0:
        continue
      detail = 'navsim synthetic' if synthetic else 'route_learning seed'
      out[name] = FactorEvidence(weighted / conf_len, conf_len / total_length, detail)
    return out

  def to_json(self) -> dict:
    """Compact description for the app: local polylines with class and AV score."""
    ways = []
    for way in self.ways:
      score = None
      if way.evidence:
        known = [(s, c) for s, c in way.evidence.values() if c > 0]
        if known:
          score = sum(s * c for s, c in known) / sum(c for _, c in known)
      ways.append({'p': np.round(way.points, 1).ravel().tolist(), 's': way.style, 'n': way.name, 'k': way.kind,
                   'o': way.oneway, 'l': way.lanes, 'av': None if score is None else round(score, 1)})
    lo, hi = self.bounds()
    return {'name': self.name, 'origin': self.origin, 'bounds': [*lo.tolist(), *hi.tolist()], 'ways': ways,
            'nodes': np.round(np.array(self.nodes), 1).tolist()}


# ---- procedural city ---------------------------------------------------------------------------------------------

def _resample(points: np.ndarray, spacing: float = SAMPLE_SPACING) -> np.ndarray:
  d = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
  n = max(2, int(math.ceil(d[-1] / spacing)) + 1)
  s = np.linspace(0, d[-1], n)
  return np.column_stack([np.interp(s, d, points[:, i]) for i in (0, 1)])


def _bezier(p0, p1, p2, n: int = 16) -> np.ndarray:
  t = np.linspace(0, 1, n)[:, None]
  return (1 - t) ** 2 * np.asarray(p0) + 2 * (1 - t) * t * np.asarray(p1) + t ** 2 * np.asarray(p2)


class _Warp:
  """A smooth displacement field that bends a regular grid into curving streets."""

  def __init__(self, rng: np.random.Generator, amplitude: float):
    self.terms = [(rng.uniform(-amplitude, amplitude), rng.uniform(300, 1200), rng.uniform(0, 2 * math.pi), axis_in, axis_out)
                  for _ in range(6) for axis_in, axis_out in ((0, 1), (1, 0))]

  def __call__(self, points: np.ndarray) -> np.ndarray:
    out = np.array(points, dtype=np.float64)
    for amp, wavelength, phase, axis_in, axis_out in self.terms:
      out[:, axis_out] += amp * np.sin(2 * math.pi * points[:, axis_in] / wavelength + phase)
    return out


def _synthetic_evidence(rng: np.random.Generator, style: int, kind: str, signals: bool) -> dict:
  base_lane = {MAJOR: 85, MEDIUM: 75, STREET: 45, MINOR: 30, TRACK: 10}[style]
  if kind == 'motorway':
    base_lane = 92
  lane = float(np.clip(rng.normal(base_lane, 12), 0, 100))
  control = 80.0 if signals else (55.0 if style in (MAJOR, MEDIUM) else 35.0)
  if kind != 'road':
    control = 95.0
  return {'lane_markings': (lane, 0.8), 'traffic_control': (float(np.clip(rng.normal(control, 8), 0, 100)), 0.7)}


def procedural_city(seed: int = 0, blocks: tuple[int, int] | None = None, block_size: float = 160.0,
                    highway: bool = True, region: str | None = None) -> World:
  """A warped grid city with arterials and an optional divided highway, inside a pilot region."""
  rng = np.random.default_rng(seed)
  regions = sorted(PILOT_REGIONS)
  region = region if region in PILOT_REGIONS else regions[int(rng.integers(len(regions)))]
  west, south, east, north = PILOT_REGIONS[region]
  origin = (rng.uniform(west + 0.1 * (east - west), east - 0.1 * (east - west)),
            rng.uniform(south + 0.1 * (north - south), north - 0.1 * (north - south)))
  world = World(origin, name=f'procedural-{seed} ({region})')
  if blocks is None:
    # Long, narrow towns make the highway the fastest way across, so trips exercise ramps and merges.
    blocks = [(9, 9), (12, 7), (16, 6)][int(rng.integers(3))]
  warp = _Warp(rng, amplitude=block_size * 0.18)

  nx, ny = blocks
  xs = np.cumsum(np.r_[0.0, rng.uniform(0.75, 1.25, nx) * block_size])
  ys = np.cumsum(np.r_[0.0, rng.uniform(0.75, 1.25, ny) * block_size])
  arterial_cols = {i for i in range(nx + 1) if i % 4 == 2}
  arterial_rows = {j for j in range(ny + 1) if j % 4 == 2}
  primary_col = int(rng.choice(sorted(arterial_cols))) if arterial_cols else -1
  street_names = ['Oak', 'Maple', 'Cedar', 'Pine', 'Elm', 'Birch', 'Walnut', 'Spruce', 'Willow', 'Hickory', 'Ash', 'Linden']
  signals = {(i, j) for i in range(nx + 1) for j in range(ny + 1)
             if (i in arterial_cols and j in arterial_rows) or ((i in arterial_cols or j in arterial_rows) and rng.random() < 0.3)}

  def classify_line(index: int, arterials: set, primary: int) -> int:
    if index == primary:
      return MAJOR
    return MEDIUM if index in arterials else STREET

  def add_line(a, b, style, name, ends):
    pts = warp(_resample(np.array([a, b]), SAMPLE_SPACING))
    kind_signals = any(e in signals for e in ends)
    lanes = CLASS_LANES[style] + (1 if style == MAJOR and rng.random() < 0.5 else 0)
    world.add_way(pts, style, name, lanes=lanes, evidence=_synthetic_evidence(rng, style, 'road', kind_signals), synthetic=True)

  # North-south streets
  for i in range(nx + 1):
    style = classify_line(i, arterial_cols, primary_col)
    name = f'{street_names[i % len(street_names)]} {"Avenue" if style != STREET else "Street"}' if i != primary_col else 'Route 41'
    for j in range(ny):
      if style == STREET and rng.random() < 0.08:
        continue  # a missing block makes routing less trivial
      add_line((xs[i], ys[j]), (xs[i], ys[j + 1]), style, name, ((i, j), (i, j + 1)))
  # East-west streets
  for j in range(ny + 1):
    style = classify_line(j, arterial_rows, -1)
    name = f'{j + 1}{"st" if j == 0 else "nd" if j == 1 else "rd" if j == 2 else "th"} {"Road" if style != STREET else "Street"}'
    for i in range(nx):
      if style == STREET and rng.random() < 0.08:
        continue
      add_line((xs[i], ys[j]), (xs[i + 1], ys[j]), style, name, ((i, j), (i + 1, j)))

  if highway:
    _add_highway(world, rng, warp, xs, ys, sorted(arterial_cols))
  return world


def _add_highway(world: World, rng, warp, xs, ys, arterial_cols):
  """A divided motorway south of the grid, with a diamond interchange at each arterial column."""
  y_hwy = ys[0] - 320.0
  x0, x1 = xs[0] - 400.0, xs[-1] + 400.0
  half_gap = 9.0
  y_eb, y_wb = y_hwy - half_gap, y_hwy + half_gap  # right-hand traffic: eastbound on the south carriageway
  ramp_reach = 260.0
  breaks = [x0, x1]

  def snap(x: float) -> float:
    """Share a carriageway node with a nearby ramp end so adjacent interchanges never leave slivers."""
    for b in breaks:
      if abs(b - x) < 60.0:
        return b
    breaks.append(x)
    return x

  interchanges = []
  for i in arterial_cols:
    top = warp(np.array([[xs[i], ys[0]]]))[0]
    junction = np.array([top[0], y_hwy + 170.0])
    world.add_way(_resample(np.array([top, junction])), MEDIUM, 'Interchange Road', lanes=2,
                  evidence=_synthetic_evidence(rng, MEDIUM, 'road', True), synthetic=True)
    interchanges.append((snap(top[0] - ramp_reach), snap(top[0] + ramp_reach), junction))
  breaks.sort()
  for y, reverse in ((y_eb, False), (y_wb, True)):
    for a, b in itertools.pairwise(breaks):
      pts = _resample(np.array([[a, y], [b, y]]), 40.0)
      if reverse:
        pts = pts[::-1]
      world.add_way(pts, MAJOR, 'I-94 ' + ('West' if reverse else 'East'), speed=MOTORWAY_SPEED, lanes=3, oneway=True,
                    kind='motorway', evidence=_synthetic_evidence(rng, MAJOR, 'motorway', False), synthetic=True)
  for west_x, east_x, junction in interchanges:
    def ramp(a, b, control, name):
      world.add_way(_resample(_bezier(a, control, b, 24), 12.0), STREET, name, speed=RAMP_SPEED, lanes=1, oneway=True,
                    kind='ramp', evidence=_synthetic_evidence(rng, STREET, 'ramp', False), synthetic=True)
    ramp((west_x, y_eb), junction, (junction[0] - 30.0, y_eb + 15.0), 'Exit (eastbound)')
    ramp(junction, (east_x, y_eb), (junction[0] + 30.0, y_eb + 15.0), 'Ramp to I-94 East')
    ramp((east_x, y_wb), junction, (junction[0] + 30.0, y_wb + 15.0), 'Exit (westbound)')
    ramp(junction, (west_x, y_wb), (junction[0] - 30.0, y_wb + 15.0), 'Ramp to I-94 West')


# ---- route-learning map sidecars ---------------------------------------------------------------------------------

def from_route_learning_map(path_or_doc, *, max_ways: int | None = None) -> World:
  """Build a world from a ``route-learning-map-v2`` sidecar (``X.map.json``) written by the route_learning seeder.

  Ways are split at every vertex shared with another way (OSM junction nodes), seeded ``f`` scores become per-way
  factor evidence, and excluded ways (``x``) are dropped.
  """
  if isinstance(path_or_doc, dict):
    doc = path_or_doc
  else:
    from openpilot.selfdrive.navigation.route_learning.map_data import load_map
    doc = load_map(path_or_doc)
  fields = doc.get('fields') or ['id', 'hw', 'oneway', 'len', 'f', 'ed', 'x', 'orig', 'attrs', 'coords']
  col = {name: i for i, name in enumerate(fields)}
  factors = doc.get('factors') or []
  rows = [r for r in doc.get('ways', []) if not r[col['x']] and r[col['coords']] and r[col['hw']] in HIGHWAY_CLASS]
  if max_ways is not None:
    rows = rows[:max_ways]
  if not rows:
    raise ValueError('map has no drivable ways')
  coords = [np.asarray(r[col['coords']], dtype=np.float64).reshape((-1, 2)) for r in rows]
  allpts = np.concatenate(coords)
  world = World((float(allpts[:, 0].mean()), float(allpts[:, 1].mean())), name=str(doc.get('county') or doc.get('bundle') or 'route-learning map'))

  def key(lonlat):
    return (int(round(lonlat[0] * 1e6)), int(round(lonlat[1] * 1e6)))

  usage: dict[tuple[int, int], int] = {}
  for c in coords:
    for k in {key(p) for p in c}:
      usage[k] = usage.get(k, 0) + 1
  for r, c in zip(rows, coords, strict=True):
    hw = r[col['hw']]
    style = HIGHWAY_CLASS[hw]
    kind = 'motorway' if hw in ('motorway', 'trunk') else 'ramp' if hw.endswith('_link') else 'road'
    oneway = bool(r[col['oneway']])
    attrs = r[col['attrs']] or {}
    lanes = attrs.get('lanes')
    lanes_per_dir = max(1, int(lanes) // (1 if oneway else 2)) if isinstance(lanes, (int, float)) and lanes > 0 else None
    speed = MOTORWAY_SPEED if hw == 'motorway' else RAMP_SPEED if kind == 'ramp' else None
    evidence = {}
    for name, value in zip(factors, r[col['f']] or [], strict=False):
      if value is not None:
        evidence[name] = (float(value[0]), float(value[1]) / 100.0)
    if r[col['oneway']] == -1:
      c = c[::-1]
    local = world.to_local(c)
    cut = [0] + [i for i in range(1, len(c) - 1) if usage.get(key(c[i]), 0) > 1] + [len(c) - 1]
    for a, b in itertools.pairwise(cut):
      if b > a:
        world.add_way(local[a:b + 1], style, str(hw), speed=speed, lanes=lanes_per_dir, oneway=oneway, kind=kind,
                      evidence=evidence)
  return world


def load_world(spec: str | dict | None) -> World:
  """'procedural:SEED', a path to a .map.json sidecar, or a {'kind': ...} dict."""
  if spec is None:
    return procedural_city(0)
  if isinstance(spec, dict):
    if spec.get('kind') == 'map':
      return from_route_learning_map(spec['path'])
    return procedural_city(int(spec.get('seed', 0)), highway=bool(spec.get('highway', True)), region=spec.get('region'))
  if spec.startswith('procedural'):
    _, _, seed = spec.partition(':')
    return procedural_city(int(seed or 0))
  return from_route_learning_map(spec)
