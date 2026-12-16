"""The driving simulator: a kinematic car on a navsim world, an expert driver, and mapsd's map frames.

One ``Episode`` drives one trip.  Every simulation step is 1/20 s (openpilot's
model rate).  The expert follows a lane-level reference path built from the
route: it moves to the correct lane before turns and exits, slows for curves
and junctions, and stops at the destination.  Short steering perturbations
are injected into what the car actually does while the recorded labels stay
the expert's clean commands (DART-style), so the data contains recoveries.

The map frame is rendered by the fork's own ``selfdrive.navigation.renderer``
code (``MapRenderer.render``), fed tiles cut from the world instead of
Protomaps, at the route-snapped pose mapsd uses.  The model therefore sees in
simulation exactly the image mapsd sends on the car.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np

from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.navigation.renderer import ZOOM, MapRenderer, mercator
from openpilot.selfdrive.navigation.route import RouteTracker
from openpilot.tools.navsim.nav import (Navigator, RoutePointSampler, direction_index, downsample_map, encode_nav_instructions,
                                        encode_nav_state)
from openpilot.tools.navsim.routing import Trip
from openpilot.tools.navsim.world import LANE_WIDTH, World

DT = 1.0 / ModelConstants.MODEL_RUN_FREQ
WHEELBASE = 2.7
T_IDXS = np.array(ModelConstants.T_IDXS, dtype=np.float64)  # 0..10 s
PLAN_LEN = len(T_IDXS)

# openpilot's log.Desire
DESIRE_NONE, TURN_LEFT, TURN_RIGHT, LANE_CHANGE_LEFT, LANE_CHANGE_RIGHT, KEEP_LEFT, KEEP_RIGHT = range(7)
DESIRE_NAMES = ['none', 'turnLeft', 'turnRight', 'laneChangeLeft', 'laneChangeRight', 'keepLeft', 'keepRight', 'reserved']
DESIRE_LEN = ModelConstants.DESIRE_LEN

MAX_LAT_ACCEL = 2.0
MAX_DECEL = 1.8
MAX_ACCEL = 1.5
TURN_SPEED = 6.0  # m/s through a 90 degree junction turn


class WorldMapRenderer(MapRenderer):
  """mapsd's MapRenderer with tiles cut from a navsim world instead of a Protomaps archive."""

  def __init__(self, world: World):  # no super().__init__(): needs an archive; set the same attributes instead
    self.world = world
    self.zoom = ZOOM
    self.archive = None
    starts, ends, way_idx = world.segments()
    self._starts = mercator(world.to_lonlat(starts))
    self._ends = mercator(world.to_lonlat(ends))
    self._styles = np.array([world.ways[w].style for w in way_idx], dtype=int)
    first = np.r_[True, way_idx[1:] != way_idx[:-1]]
    last = np.r_[way_idx[1:] != way_idx[:-1], True]
    self._caps = np.column_stack((first, last))
    count = 1 << self.zoom
    lo = np.floor(np.minimum(self._starts, self._ends) * count).astype(int)
    hi = np.floor(np.maximum(self._starts, self._ends) * count).astype(int)
    self._tiles: dict[tuple[int, int], list[int]] = {}
    for i, ((x0, y0), (x1, y1)) in enumerate(zip(lo.tolist(), hi.tolist(), strict=True)):
      for x in range(x0, x1 + 1):
        for y in range(y0, y1 + 1):
          self._tiles.setdefault((x, y), []).append(i)
    self.roads = lru_cache(maxsize=256)(self._load_roads)

  def _load_roads(self, x: int, y: int):
    idx = np.array(self._tiles.get((x, y), []), dtype=int)
    return (self._starts[idx], self._ends[idx], self._styles[idx], np.zeros(len(idx), dtype=int), self._caps[idx])

  def prefetch(self, route):
    pass


@dataclass
class Vehicle:
  x: float
  y: float
  yaw: float  # radians, counterclockwise from east
  v: float
  a: float = 0.0
  curvature: float = 0.0  # 1/m, left positive

  def step(self, curvature_cmd: float, accel_cmd: float, dt: float = DT):
    # First-order actuator lag and openpilot-like limits.
    max_dk = dt * min(0.5, 5.0 / max(self.v, 1.0) ** 2)  # about 5 m/s^3 of lateral jerk
    self.curvature += float(np.clip(curvature_cmd - self.curvature, -max_dk, max_dk))
    self.a += (float(np.clip(accel_cmd, -3.5, 2.0)) - self.a) * min(1.0, dt / 0.25)
    self.v = max(0.0, self.v + self.a * dt)
    self.yaw += self.v * self.curvature * dt
    self.x += self.v * math.cos(self.yaw) * dt
    self.y += self.v * math.sin(self.yaw) * dt


def _smooth(values: np.ndarray, sigma: float) -> np.ndarray:
  """Gaussian smoothing along the first axis with edge padding (sigma in samples)."""
  if sigma <= 0:
    return values
  r = int(3 * sigma)
  k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
  k /= k.sum()
  pad = np.concatenate([np.repeat(values[:1], r, axis=0), values, np.repeat(values[-1:], r, axis=0)])
  if values.ndim == 1:
    return np.convolve(pad, k, mode='valid')
  return np.column_stack([np.convolve(pad[:, i], k, mode='valid') for i in range(values.shape[1])])


@dataclass
class ReferencePath:
  """Lane-level path the expert drives, sampled every meter, with the labels that depend on route position."""
  xy: np.ndarray  # (n, 2) local meters
  s: np.ndarray  # (n,) meters along
  speed: np.ndarray  # (n,) planned speed
  desire: np.ndarray  # (n,) openpilot Desire label
  speed_limit: np.ndarray  # (n,)
  curvature: np.ndarray  # (n,)
  maneuvers: list[tuple[float, str, str]] = field(default_factory=list)  # (s, type, modifier)

  def index(self, s: float) -> int:
    return int(np.clip(round(s), 0, len(self.s) - 1))

  def project(self, point, s_guess: float, window: tuple[float, float] = (-20.0, 60.0)) -> float:
    lo, hi = self.index(s_guess + window[0]), self.index(s_guess + window[1]) + 1
    d = np.linalg.norm(self.xy[lo:hi] - np.asarray(point), axis=1)
    return float(self.s[lo + int(d.argmin())])

  def at(self, s: float) -> np.ndarray:
    return np.array([np.interp(s, self.s, self.xy[:, 0]), np.interp(s, self.s, self.xy[:, 1])])


def _lane_offset(lane: int, lanes: int, oneway: bool) -> float:
  """Meters to the right of the way centerline for lane index (0 = leftmost)."""
  if oneway:
    return (lane + 0.5 - lanes / 2) * LANE_WIDTH
  return (lane + 0.5) * LANE_WIDTH


def build_reference(trip: Trip, rng: np.random.Generator | None = None) -> ReferencePath:
  world = trip.world
  rng = rng or np.random.default_rng(0)
  steps = trip.route['legs'][0]['steps']
  # Raw centerline at 1 m with per-sample edge attributes.
  pts, edge_of = [], []
  for e in trip.edges:
    p = world.edges[e].points(world)
    pts.append(p if not pts else p[1:])
    edge_of.append(np.full(len(p) - (0 if len(pts) == 1 else 1), e))
  raw = np.concatenate(pts)
  raw_edge = np.concatenate(edge_of)
  d = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(raw, axis=0), axis=1))]
  s = np.arange(0.0, d[-1], 1.0)
  center = np.column_stack([np.interp(s, d, raw[:, i]) for i in (0, 1)])
  seg = np.clip(np.searchsorted(d, s, side='right') - 1, 0, len(raw_edge) - 1)
  edge_at = raw_edge[np.minimum(seg + 1, len(raw_edge) - 1)]
  ways = [world.ways[world.edges[e].way] for e in edge_at]
  lanes = np.array([w.lanes for w in ways])
  oneway = np.array([w.oneway for w in ways])
  speed_limit = np.array([w.speed for w in ways])

  # Maneuver positions along s: start of every step after the first.
  maneuvers = []
  acc = 0.0
  for step in steps:
    m = step['maneuver']
    if m['type'] not in ('depart',):
      maneuvers.append((min(acc, s[-1]), m['type'], m.get('modifier', '')))
    acc += step['distance']

  # Lane choice: the side lane the next maneuver needs, from 250 m before it; otherwise a default lane.
  default_lane = np.where(lanes >= 3, 1, lanes - 1)
  lane = default_lane.copy()
  for ms, kind, modifier in maneuvers:
    if kind == 'arrive':
      need = 'right'
    elif direction_index(modifier) == 1:
      need = 'left'
    elif direction_index(modifier) == 2:
      need = 'right'
    else:
      continue
    zone = (s > ms - 250.0) & (s <= ms)
    lane[zone] = 0 if need == 'left' else lanes[zone] - 1
  lane = np.minimum(lane, lanes - 1)

  # Offsets with ramps for in-road lane changes; junction jumps are left to the corner smoothing.
  offset = np.array([_lane_offset(int(k), int(n), bool(o)) for k, n, o in zip(lane, lanes, oneway, strict=True)])
  desire = np.zeros(len(s), dtype=np.int8)
  same_road = np.r_[True, (edge_at[1:] == edge_at[:-1]) | ((lanes[1:] == lanes[:-1]) &
                                                           np.array([ways[i].name == ways[i + 1].name for i in range(len(s) - 1)]))]
  changes = np.flatnonzero((np.diff(lane) != 0) & same_road[1:]) + 1
  for c in changes:
    v_here = min(speed_limit[c], 25.0)
    length = int(np.clip(3.5 * v_here, 35, 110))
    a, b = max(0, c - length // 4), min(len(s), c + 3 * length // 4)
    start_off, end_off = offset[a - 1] if a > 0 else offset[a], offset[min(b, len(s) - 1)]
    t = np.linspace(0, 1, b - a)
    offset[a:b] = start_off + (end_off - start_off) * (3 * t ** 2 - 2 * t ** 3)
    desire[a:b] = LANE_CHANGE_LEFT if lane[c] < lane[c - 1] else LANE_CHANGE_RIGHT

  tangent = np.gradient(center, axis=0)
  tangent /= np.maximum(np.linalg.norm(tangent, axis=1, keepdims=True), 1e-9)
  right = np.column_stack((tangent[:, 1], -tangent[:, 0]))
  xy = _smooth(center + offset[:, None] * right, sigma=6.0)
  xy[:3] = (center + offset[:, None] * right)[:3]

  # Path curvature and speed plan.
  dx, dy = np.gradient(xy[:, 0]), np.gradient(xy[:, 1])
  ddx, ddy = np.gradient(dx), np.gradient(dy)
  curvature = _smooth((dx * ddy - dy * ddx) / np.maximum((dx * dx + dy * dy) ** 1.5, 1e-9), 3.0)
  style_factor = rng.uniform(0.85, 1.05)
  speed = np.minimum(speed_limit * style_factor, np.sqrt(MAX_LAT_ACCEL / np.maximum(np.abs(curvature), 1e-4)))
  speed[-1] = 0.0
  for i in range(len(speed) - 2, -1, -1):
    speed[i] = min(speed[i], math.sqrt(speed[i + 1] ** 2 + 2 * MAX_DECEL))
  speed[0] = min(speed[0], 3.0)
  for i in range(1, len(speed)):
    speed[i] = min(speed[i], math.sqrt(speed[i - 1] ** 2 + 2 * MAX_ACCEL))

  # Turn and keep desires around the maneuvers.
  for ms, kind, modifier in maneuvers:
    di = direction_index(modifier)
    if di == 0 or kind == 'arrive':
      continue
    i = int(np.clip(ms, 0, len(s) - 1))
    if kind in ('turn', 'end of road') and not modifier.startswith('slight'):
      lead = max(25.0, 2.5 * float(speed[max(i - 30, 0)]))
      zone = (s >= ms - lead) & (s <= ms + 15.0)
      desire[zone & (desire < LANE_CHANGE_LEFT)] = TURN_LEFT if di == 1 else TURN_RIGHT
    elif kind in ('off ramp', 'fork', 'on ramp'):
      zone = (s >= ms - 150.0) & (s <= ms + 30.0)
      desire[zone & (desire < LANE_CHANGE_LEFT)] = KEEP_LEFT if di == 1 else KEEP_RIGHT
  return ReferencePath(xy, s, speed, desire, speed_limit, curvature, maneuvers)


class Expert:
  """Pure pursuit on the reference path plus a speed tracker; returns the clean (label) command."""

  def __init__(self, ref: ReferencePath):
    self.ref = ref
    self.s = 0.0

  def command(self, car: Vehicle) -> tuple[float, float]:
    self.s = self.ref.project((car.x, car.y), self.s)
    lookahead = float(np.clip(0.9 * car.v + 5.0, 6.0, 40.0))
    target = self.ref.at(self.s + lookahead)
    dx, dy = target[0] - car.x, target[1] - car.y
    alpha = math.atan2(dy, dx) - car.yaw
    alpha = (alpha + math.pi) % (2 * math.pi) - math.pi
    dist = max(math.hypot(dx, dy), 1.0)
    curvature = 2.0 * math.sin(alpha) / dist
    v_target = float(np.interp(self.s + max(car.v, 2.0) * 0.6, self.ref.s, self.ref.speed))
    remaining = self.ref.s[-1] - self.s
    if remaining < 4.0:
      v_target = 0.0
    accel = float(np.clip(0.8 * (v_target - car.v), -3.0, MAX_ACCEL))
    return curvature, accel

  @property
  def done(self) -> bool:
    return self.ref.s[-1] - self.s < 3.0


@dataclass
class Sample:
  map: np.ndarray  # (128, 128) uint8
  nav_instructions: np.ndarray  # (150,)
  nav_state: np.ndarray  # (NAV_STATE_LEN,)
  route_points: np.ndarray  # (33, 2)
  ego: np.ndarray  # (4,)
  desire: int
  action: np.ndarray  # (2,) label curvature, accel
  t_index: int  # sim step
  plan_pos: np.ndarray | None = None  # set when the plan label comes from an expert rollout (DAgger samples)
  plan_vel: np.ndarray | None = None


@dataclass
class EpisodeConfig:
  sample_every: int = 10  # sim steps between recorded samples (2 Hz)
  perturb_prob: float = 0.015  # chance per step to start a steering perturbation
  gps_noise: float = 1.0  # m, std of a slowly drifting position error (like a Kalman-filtered fix)
  bearing_noise: float = 1.0  # degrees, std of a slowly drifting heading error
  gps_jitter: float = 0.3  # m of independent noise per fix on top
  gps_tau: float = 10.0  # s, correlation time of the drift
  max_seconds: float = 900.0
  render: bool = True


@dataclass
class EpisodeLog:
  samples: list[Sample]
  traj: np.ndarray  # (steps, 6): x, y, yaw, v, a, curvature (executed)
  completed: bool
  off_route_max: float
  trip: Trip
  ref: ReferencePath


class Episode:
  """Drive one trip with the expert (or a policy) and record model inputs and labels."""

  def __init__(self, trip: Trip, config: EpisodeConfig | None = None, seed: int = 0, renderer: WorldMapRenderer | None = None):
    self.trip = trip
    self.world = trip.world
    self.cfg = config or EpisodeConfig()
    self.rng = np.random.default_rng(seed)
    self.ref = build_reference(trip, self.rng)
    self.expert = Expert(self.ref)
    self.navigator = Navigator(trip.route)
    self.route_lonlat = np.array([c for st in trip.route['legs'][0]['steps'] for c in st['geometry']['coordinates']])
    self.route_sampler = RoutePointSampler(self.route_lonlat)
    self.map_tracker = RouteTracker(self.route_lonlat)
    self.renderer = renderer if renderer is not None else (WorldMapRenderer(self.world) if self.cfg.render else None)
    start = self.ref.xy[0]
    heading = math.atan2(*(self.ref.xy[5] - self.ref.xy[0])[::-1])
    self.car = Vehicle(float(start[0]), float(start[1]), heading, 2.0)
    self.car.x += self.rng.normal(0, 0.3)
    self.car.y += self.rng.normal(0, 0.3)
    self.car.yaw += self.rng.normal(0, 0.03)
    self.perturb_left = 0
    self.perturb_value = 0.0
    self.step_count = 0
    self.instruction = None
    self.gps_bias = self.rng.normal(0, self.cfg.gps_noise, 2)
    self.bearing_bias = float(self.rng.normal(0, self.cfg.bearing_noise))
    self.gps_step = 0

  # -- observation -------------------------------------------------------------------------------------------------
  def gps(self) -> tuple[float, float, float]:
    """Noisy (longitude, latitude, bearing clockwise from north) like gpsLocationExternal."""
    rho = math.exp(-(self.step_count - self.gps_step) * DT / self.cfg.gps_tau)
    self.gps_step = self.step_count
    w = math.sqrt(max(0.0, 1.0 - rho * rho))
    self.gps_bias = rho * self.gps_bias + w * self.rng.normal(0, self.cfg.gps_noise, 2)
    self.bearing_bias = rho * self.bearing_bias + w * float(self.rng.normal(0, self.cfg.bearing_noise))
    noisy = np.array([self.car.x, self.car.y]) + self.gps_bias + self.rng.normal(0, self.cfg.gps_jitter, 2)
    lon, lat = self.world.to_lonlat(noisy)
    bearing = (90.0 - math.degrees(self.car.yaw) + self.bearing_bias + self.rng.normal(0, 0.3)) % 360.0
    return float(lon), float(lat), bearing

  def observe(self) -> dict:
    lon, lat, bearing = self.gps()
    speed_limit = float(self.ref.speed_limit[self.ref.index(self.expert.s)])
    self.instruction = self.navigator.update(lon, lat, speed_limit)
    if self.renderer is not None:
      frame, _ = self.renderer.render(*self.map_tracker.snap(lon, lat), self.route_lonlat)
      small = downsample_map(frame)
    else:
      frame, small = None, np.zeros((128, 128), dtype=np.uint8)
    return {
      'map': small, 'map_full': frame,
      'nav_instructions': encode_nav_instructions(self.instruction.allManeuvers),
      'nav_state': encode_nav_state(self.instruction),
      'route_points': self.route_sampler(lon, lat, bearing),
      'ego': np.array([self.car.v / 30.0, self.car.a / 3.0, self.car.curvature * 10.0, 1.0], dtype=np.float32),
      'gps': (lon, lat, bearing),
    }

  # -- stepping ----------------------------------------------------------------------------------------------------
  def label(self) -> tuple[int, float, float]:
    curvature, accel = self.expert.command(self.car)
    return int(self.ref.desire[self.ref.index(self.expert.s)]), curvature, accel

  def apply(self, curvature: float, accel: float, perturb: bool = True):
    if perturb:
      if self.perturb_left <= 0 and self.rng.random() < self.cfg.perturb_prob and self.car.v > 3.0:
        self.perturb_left = int(self.rng.uniform(0.4, 1.4) / DT)
        self.perturb_value = self.rng.normal(0, 0.8) / max(self.car.v, 4.0) ** 2  # ~0.8 m/s^2 of lateral accel
      if self.perturb_left > 0:
        curvature += self.perturb_value
        self.perturb_left -= 1
    self.car.step(curvature, accel)
    self.step_count += 1

  def lateral_error(self) -> float:
    i = self.ref.index(self.expert.s)
    lo, hi = max(0, i - 30), min(len(self.ref.s), i + 30)
    return float(np.min(np.linalg.norm(self.ref.xy[lo:hi] - np.array([self.car.x, self.car.y]), axis=1)))


def run_expert_episode(trip: Trip, config: EpisodeConfig | None = None, seed: int = 0,
                       renderer: WorldMapRenderer | None = None) -> EpisodeLog:
  ep = Episode(trip, config, seed, renderer)
  cfg = ep.cfg
  samples: list[Sample] = []
  traj = []
  off_max = 0.0
  max_steps = int(cfg.max_seconds / DT)
  stopped_for = 0
  while ep.step_count < max_steps:
    desire, curvature, accel = ep.label()
    if ep.step_count % cfg.sample_every == 0:
      obs = ep.observe()
      samples.append(Sample(obs['map'], obs['nav_instructions'], obs['nav_state'], obs['route_points'], obs['ego'],
                            desire, np.array([curvature, accel], dtype=np.float32), ep.step_count))
    traj.append((ep.car.x, ep.car.y, ep.car.yaw, ep.car.v, ep.car.a, ep.car.curvature))
    ep.apply(curvature, accel)
    off_max = max(off_max, ep.lateral_error())
    if ep.expert.done and ep.car.v < 0.2:
      stopped_for += 1
      if stopped_for > 10:
        break
  return EpisodeLog(samples, np.array(traj), ep.expert.done, off_max, trip, ep.ref)


def expert_rollout(ep: Episode, seconds: float = 10.0) -> np.ndarray:
  """What the expert would do from the car's current state: (steps, 6) like EpisodeLog.traj, without touching the episode."""
  car = Vehicle(ep.car.x, ep.car.y, ep.car.yaw, ep.car.v, ep.car.a, ep.car.curvature)
  expert = Expert(ep.ref)
  expert.s = ep.expert.s
  traj = []
  for _ in range(int(seconds / DT) + 1):
    traj.append((car.x, car.y, car.yaw, car.v, car.a, car.curvature))
    if expert.done and car.v < 0.2:
      break
    car.step(*expert.command(car))
  return np.array(traj)


def run_dagger_episode(trip: Trip, policy, config: EpisodeConfig | None = None, seed: int = 0,
                       renderer: WorldMapRenderer | None = None, takeover: float = 4.0, release: float = 1.0,
                       model_every: int = 2) -> EpisodeLog:
  """Let ``policy`` (obs -> {'action': [curvature, accel]}) drive and label every visited state with the expert (DAgger).

  The expert takes over when the car is ``takeover`` meters off the path, or stalls, and hands back once it is
  within ``release`` meters, so one trip covers the policy's mistakes and the recoveries from them. Plan labels come
  from an expert rollout from each sampled state, not from the policy's own trajectory.
  """
  ep = Episode(trip, config, seed, renderer)
  cfg = ep.cfg
  samples: list[Sample] = []
  traj = []
  off_max = 0.0
  max_steps = int(cfg.max_seconds / DT)
  expert_driving, expert_until, stopped_for, last_progress, last_progress_step = False, 0, 0, 0.0, 0
  out = None
  while ep.step_count < max_steps:
    desire, curvature, accel = ep.label()
    k = ep.step_count
    if k % model_every == 0 or out is None:
      obs = ep.observe()
      out = policy(obs)
      if k % cfg.sample_every == 0:
        pos, vel = plan_targets(expert_rollout(ep), 0)
        samples.append(Sample(obs['map'], obs['nav_instructions'], obs['nav_state'], obs['route_points'], obs['ego'],
                              desire, np.array([curvature, accel], dtype=np.float32), k, pos, vel))
    err = ep.lateral_error()
    if ep.expert.s > last_progress + 5.0:
      last_progress, last_progress_step = ep.expert.s, k
    if not expert_driving and (err > takeover or (k - last_progress_step > int(8 / DT) and not ep.expert.done)):
      expert_driving, expert_until = True, k + int(2.0 / DT)
    elif expert_driving and err < release and k >= expert_until:
      expert_driving = False
      last_progress_step = k
    if expert_driving or ep.expert.done:
      cmd = (curvature, accel)
    else:
      cmd = (float(out['action'][0]), float(out['action'][1]))
    traj.append((ep.car.x, ep.car.y, ep.car.yaw, ep.car.v, ep.car.a, ep.car.curvature))
    ep.apply(*cmd, perturb=False)
    off_max = max(off_max, ep.lateral_error())
    if ep.expert.done and ep.car.v < 0.2:
      stopped_for += 1
      if stopped_for > 10:
        break
  return EpisodeLog(samples, np.array(traj), ep.expert.done, off_max, trip, ep.ref)


def plan_targets(traj: np.ndarray, t_index: int) -> tuple[np.ndarray, np.ndarray]:
  """Future (x forward, y left) positions and speeds at T_IDXS in the car frame at step t_index.

  The car is stopped at the destination after the last recorded step, so the trajectory is padded with its final pose.
  """
  x0, y0, yaw0 = traj[t_index, 0], traj[t_index, 1], traj[t_index, 2]
  steps = t_index + np.round(T_IDXS / DT).astype(int)
  steps = np.minimum(steps, len(traj) - 1)
  dx, dy = traj[steps, 0] - x0, traj[steps, 1] - y0
  c, s = math.cos(yaw0), math.sin(yaw0)
  pos = np.column_stack((c * dx + s * dy, -s * dx + c * dy))
  vel = traj[steps, 3].copy()
  vel[t_index + np.round(T_IDXS / DT).astype(int) >= len(traj)] = 0.0
  return pos.astype(np.float32), vel.astype(np.float32)
