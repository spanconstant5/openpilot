"""Routing on a navsim world, returned in the Mapbox Directions shape navd consumes.

``directions`` plays the role of the Mapbox API: it returns up to three
alternative routes as Mapbox route dicts (legs -> steps with maneuver,
bannerInstructions, intersections and geojson geometry).  ``plan_trip`` then
hands those alternatives to the fork's own ``av_route.select_route`` with the
world as the road classifier and the world's per-way factors as supplemental
evidence, exactly as navd does with Mapbox + Protomaps + route_learning seeds.
"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass

import numpy as np

from openpilot.selfdrive.navigation.av_route import FactorEvidence, RouteMode, RouteScore, select_route
from openpilot.tools.navsim.world import World

TURN_SECONDS = {'straight': 2.0, 'slight': 4.0, 'right': 8.0, 'left': 16.0, 'sharp': 20.0, 'uturn': 60.0}
SIGNAL_DELAY = 6.0  # extra seconds for crossing a junction with three or more roads


@dataclass
class Trip:
  world: World
  edges: list[int]  # directed edge indices
  route: dict  # selected Mapbox route
  score: RouteScore
  candidates: list[RouteScore]
  alternatives: list[dict]
  mode: RouteMode

  @property
  def report(self) -> dict:
    return {'selected': self.score.log_dict(), 'candidates': [c.log_dict() for c in self.candidates],
            'mode': int(self.mode)}


def _bearing(vector) -> float:
  return math.atan2(vector[1], vector[0])


def turn_angle(world: World, e_in: int, e_out: int) -> float:
  """Signed turn in degrees at the node between two edges, left positive."""
  a = world.edges[e_in].points(world)
  b = world.edges[e_out].points(world)
  d = math.degrees(_bearing(b[1] - b[0]) - _bearing(a[-1] - a[-2]))
  return (d + 180.0) % 360.0 - 180.0


def modifier_for(angle: float) -> str:
  mag = abs(angle)
  side = 'left' if angle > 0 else 'right'
  if mag < 20:
    return 'straight'
  if mag < 55:
    return f'slight {side}'
  if mag < 135:
    return side
  if mag < 170:
    return f'sharp {side}'
  return 'uturn'


def _turn_cost(modifier: str) -> float:
  if modifier == 'straight':
    return TURN_SECONDS['straight']
  if modifier == 'uturn':
    return TURN_SECONDS['uturn']
  if modifier.startswith('sharp'):
    return TURN_SECONDS['sharp']
  if modifier.startswith('slight'):
    return TURN_SECONDS['slight']
  return TURN_SECONDS['left'] if 'left' in modifier else TURN_SECONDS['right']


def edge_seconds(world: World, e: int) -> float:
  way = world.ways[world.edges[e].way]
  return way.length / way.speed


def shortest_path(world: World, start: int, goal: int, weights: dict[int, float] | None = None) -> list[int] | None:
  """Edge-based Dijkstra (so turn costs and U-turn bans are exact): directed edge indices from start to goal node."""
  weights = weights or {}
  heap: list[tuple[float, int]] = []
  best: dict[int, float] = {}
  prev: dict[int, int] = {}
  for e in world.out_edges[start]:
    cost = edge_seconds(world, e) * weights.get(e, 1.0)
    best[e] = cost
    heapq.heappush(heap, (cost, e))
  while heap:
    cost, e = heapq.heappop(heap)
    if cost > best.get(e, math.inf):
      continue
    edge = world.edges[e]
    if edge.end == goal:
      path = [e]
      while path[-1] in prev:
        path.append(prev[path[-1]])
      return path[::-1]
    out = world.out_edges[edge.end]
    for nxt in out:
      nedge = world.edges[nxt]
      if nedge.way == edge.way and len(out) > 1:
        continue  # no U-turns except at dead ends
      modifier = modifier_for(turn_angle(world, e, nxt))
      junction = SIGNAL_DELAY if len(out) > 2 and world.ways[nedge.way].kind == 'road' else 0.0
      c = cost + edge_seconds(world, nxt) * weights.get(nxt, 1.0) + _turn_cost(modifier) + junction
      if c < best.get(nxt, math.inf):
        best[nxt] = c
        prev[nxt] = e
        heapq.heappush(heap, (c, nxt))
  return None


def alternatives(world: World, start: int, goal: int, count: int = 3, penalty: float = 1.6) -> list[list[int]]:
  """Penalty-method alternatives: reroute with the previous routes' edges made slower, dropping near duplicates."""
  routes: list[list[int]] = []
  weights: dict[int, float] = {}
  for _ in range(count * 3):
    path = shortest_path(world, start, goal, weights)
    if path is None:
      break
    length = {e: world.ways[world.edges[e].way].length for e in path}
    total = sum(length.values())
    unique = all(sum(length[e] for e in path if e in set(other)) < 0.8 * total for other in routes)
    if unique:
      routes.append(path)
      if len(routes) >= count:
        break
    for e in path:
      weights[e] = weights.get(e, 1.0) * penalty
  return routes


def _maneuver(world: World, prev_e: int | None, e: int) -> tuple[str, str] | None:
  """(type, modifier) Mapbox would put at the start of edge e, or None when the road simply continues."""
  if prev_e is None:
    return 'depart', ''
  a, b = world.ways[world.edges[prev_e].way], world.ways[world.edges[e].way]
  angle = turn_angle(world, prev_e, e)
  modifier = modifier_for(angle)
  if a.kind == 'motorway' and b.kind == 'ramp':
    return 'off ramp', modifier if modifier != 'straight' else 'slight right'
  if a.kind != 'motorway' and b.kind == 'ramp':
    return 'on ramp', modifier if modifier != 'straight' else 'slight right'
  if a.kind == 'ramp' and b.kind == 'motorway':
    return 'merge', modifier if modifier != 'straight' else 'slight left'
  if a.kind == 'ramp' and b.kind == 'road':
    return 'end of road' if abs(angle) > 45 else 'new name', modifier
  if a.name == b.name and abs(angle) < 35:
    return None
  if abs(angle) < 20:
    return ('new name', 'straight') if a.name != b.name else None
  return 'turn', modifier


def _instruction_text(kind: str, modifier: str, name: str) -> str:
  if kind == 'arrive':
    return 'You have arrived'
  if kind in ('off ramp', 'on ramp'):
    return f'Take the ramp: {name}'
  if kind == 'merge':
    return f'Merge onto {name}'
  if kind == 'new name':
    return f'Continue onto {name}'
  return f'Turn {modifier} onto {name}' if modifier not in ('straight', '') else f'Continue on {name}'


def build_route(world: World, edges: list[int]) -> dict:
  """A Mapbox Directions route for a directed edge path (driving-traffic, geojson geometries, banners)."""
  steps: list[dict] = []
  current: dict | None = None
  for i, e in enumerate(edges):
    edge = world.edges[e]
    way = world.ways[edge.way]
    maneuver = _maneuver(world, edges[i - 1] if i else None, e)
    if maneuver is not None or current is None:
      kind, modifier = maneuver or ('depart', '')
      location = world.to_lonlat(world.nodes[edge.start]).tolist()
      current = {'name': way.name, 'distance': 0.0, 'duration': 0.0, 'points': [],
                 'maneuver': {'type': kind, 'modifier': modifier, 'location': location,
                              'instruction': _instruction_text(kind, modifier, way.name)},
                 'intersections': [], 'edges': [], 'ways': []}
      steps.append(current)
    pts = edge.points(world)
    current['points'].append(pts if not current['points'] else pts[1:])
    current['distance'] += way.length
    current['duration'] += way.length / way.speed
    current['edges'].append(e)
    current['ways'].append((edge.way, way.length))
    lanes = [{'valid': True, 'indications': ['straight']} for _ in range(way.lanes)] if way.lanes >= 2 else []
    current['intersections'].append({'location': world.to_lonlat(world.nodes[edge.start]).tolist(), 'lanes': lanes})
  last = world.edges[edges[-1]]
  end_location = world.to_lonlat(world.nodes[last.end]).tolist()
  steps.append({'name': world.ways[last.way].name, 'distance': 0.0, 'duration': 0.0,
                'points': [np.array([world.nodes[last.end], world.nodes[last.end]])],
                'maneuver': {'type': 'arrive', 'modifier': '', 'location': end_location, 'instruction': 'You have arrived'},
                'intersections': [], 'edges': [], 'ways': []})

  mapbox_steps = []
  for k, step in enumerate(steps):
    coords = world.to_lonlat(np.concatenate(step['points']))
    nxt = steps[k + 1] if k + 1 < len(steps) else None
    banners = []
    if nxt is not None:
      primary = {'text': nxt['maneuver']['instruction'] if nxt['maneuver']['type'] != 'arrive' else 'Destination',
                 'type': nxt['maneuver']['type'], 'modifier': nxt['maneuver']['modifier']}
      banners.append({'distanceAlongGeometry': step['distance'], 'primary': primary, 'secondary': None})
      if step['distance'] > 400:
        banners.append({'distanceAlongGeometry': 400.0, 'primary': primary, 'secondary': None})
    mapbox_steps.append({
      'name': step['name'], 'distance': round(step['distance'], 1), 'duration': round(step['duration'], 1),
      'geometry': {'type': 'LineString', 'coordinates': coords.tolist()},
      'maneuver': {k2: v for k2, v in step['maneuver'].items() if v != '' or k2 == 'type'},
      'bannerInstructions': banners, 'intersections': step['intersections'],
      'navsim': {'edges': step['edges'], 'ways': step['ways']},
    })
  duration = sum(s['duration'] for s in mapbox_steps)
  # Turn and junction delays the router charged, so durations rank like the provider's.
  for i in range(1, len(edges)):
    out = world.out_edges[world.edges[edges[i - 1]].end]
    duration += _turn_cost(modifier_for(turn_angle(world, edges[i - 1], edges[i]))) + (SIGNAL_DELAY if len(out) > 2 else 0.0)
  return {'distance': round(sum(s['distance'] for s in mapbox_steps), 1), 'duration': round(duration, 1),
          'legs': [{'steps': mapbox_steps}], 'navsim_edges': list(edges)}


class WorldEvidence:
  """av_route.SupplementalEvidenceProvider backed by the world's per-way factors."""

  def __init__(self, world: World):
    self.world = world

  def evidence(self, route: dict, coordinates: np.ndarray) -> dict[str, FactorEvidence]:
    ways = [w for leg in route.get('legs', []) for step in leg.get('steps', []) for w in step.get('navsim', {}).get('ways', [])]
    return self.world.route_evidence([(int(w), float(length)) for w, length in ways])


def directions(world: World, start: int, goal: int, count: int = 3) -> list[dict]:
  return [build_route(world, path) for path in alternatives(world, start, goal, count)]


def plan_trip(world: World, start: int, goal: int, mode: RouteMode = RouteMode.BLENDED, use_evidence: bool = True) -> Trip | None:
  """Route like navd: provider alternatives, then the fork's AV-friendly selector picks one."""
  routes = directions(world, start, goal, 3 if mode != RouteMode.FASTEST else 1)
  if not routes:
    return None
  route, score, candidates = select_route(routes, mode, world, WorldEvidence(world) if use_evidence else None)
  return Trip(world, list(route['navsim_edges']), route, score, candidates, routes, mode)


def random_trip(world: World, rng: np.random.Generator, mode: RouteMode | None = None,
                min_distance: float = 600.0, max_distance: float = 3500.0, long_trip_prob: float = 0.35) -> Trip:
  """A trip between two random street nodes far enough apart; some trips cross the whole town (often by highway)."""
  nodes = world.drivable_nodes()
  lo, hi = world.bounds()
  long_trip = rng.random() < long_trip_prob
  for attempt in range(300):
    a, b = (int(x) for x in rng.choice(nodes, 2, replace=False))
    delta = world.nodes[a] - world.nodes[b]
    d = float(np.linalg.norm(delta))
    if long_trip and attempt < 200:
      if abs(delta[0]) < 0.65 * (hi[0] - lo[0]):
        continue
    elif not (min_distance <= d <= max_distance):
      continue
    trip = plan_trip(world, a, b, mode if mode is not None else RouteMode(int(rng.integers(3))))
    if trip is not None and len(trip.edges) >= 2:
      return trip
  raise RuntimeError('could not find a trip in this world')
