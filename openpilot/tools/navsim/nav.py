"""Navigation inputs: what navd and mapsd publish, and how a model sees them.

Everything here works the same in the simulator and on the car:

* ``Navigator`` reproduces navd's ``navInstruction`` state machine on a Mapbox
  route (current step, banner, distance to maneuver, remaining distance/time),
  and also fills ``allManeuvers`` with every maneuver still ahead.
* ``encode_nav_instructions`` is comma's 0.9.x ``nav_instructions`` model
  input: 50 bins of 20 m (500 m behind to 500 m ahead) x {straight, left, right}.
* ``encode_nav_state`` carries the rest of the instruction as a small vector.
* ``route_points`` samples the route ahead in the car's frame at openpilot's
  plan distances (``X_IDXS``), x forward / y left.
* The map frame is mapsd's own 256x256 render (see ``sim.WorldMapRenderer``),
  downsampled 2x for training.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from openpilot.selfdrive.modeld.constants import ModelConstants
from openpilot.selfdrive.navigation.route import RouteTracker, along_path, cumulative_distance, local_meters

MANEUVER_TRANSITION_THRESHOLD = 10  # navd
NAV_INSTRUCTION_BINS = 50
NAV_INSTRUCTION_BIN_METERS = 20.0
NAV_INSTRUCTION_OFFSET = 25  # bins behind the car
NAV_INSTRUCTION_LEN = NAV_INSTRUCTION_BINS * 3
MANEUVER_TYPES = ['turn', 'new name', 'depart', 'arrive', 'merge', 'on ramp', 'off ramp', 'fork', 'end of road',
                  'continue', 'roundabout', 'rotary', 'roundabout turn', 'notification', 'exit roundabout', 'exit rotary']
MODIFIERS = ['uturn', 'sharp right', 'right', 'slight right', 'straight', 'slight left', 'left', 'sharp left']
NAV_STATE_LEN = 4 + len(MANEUVER_TYPES) + len(MODIFIERS)
ROUTE_X = np.array(ModelConstants.X_IDXS, dtype=np.float64)  # 0..192 m, quadratic spacing
ROUTE_POINTS_LEN = len(ROUTE_X) * 2
MAP_SIZE = 128  # training resolution: mapsd's 256x256 frame averaged 2x2


@dataclass
class Maneuver:
  distance: float
  type: str
  modifier: str


@dataclass
class NavInstruction:
  """The navInstruction fields the models read (same names as cereal)."""
  valid: bool = False
  maneuverDistance: float = 0.0
  maneuverType: str = ''
  maneuverModifier: str = ''
  maneuverPrimaryText: str = ''
  distanceRemaining: float = 0.0
  timeRemaining: float = 0.0
  speedLimit: float = 0.0
  showFull: bool = False
  allManeuvers: list[Maneuver] = field(default_factory=list)


class Navigator:
  """navd.RouteEngine.send_instruction for a fixed route (no rerouting; the simulated car stays on it)."""

  def __init__(self, route: dict):
    self.steps = [s for leg in route['legs'] for s in leg['steps']]
    self.geometry = [np.array(s['geometry']['coordinates'], dtype=np.float64).reshape((-1, 2)) for s in self.steps]
    self.step_idx = 0
    self.arrived = False

  def update(self, longitude: float, latitude: float, speed_limit: float = 0.0) -> NavInstruction:
    out = NavInstruction(valid=True, speedLimit=speed_limit)
    step = self.steps[self.step_idx]
    along, _ = along_path(self.geometry[self.step_idx], (longitude, latitude))
    to_maneuver = step['distance'] - along
    banner_step = step
    if not banner_step['bannerInstructions'] and self.step_idx == len(self.steps) - 1:
      banner_step = self.steps[max(self.step_idx - 1, 0)]
    out.maneuverDistance = to_maneuver
    banners = banner_step['bannerInstructions']
    if banners:
      banner = next((b for b in reversed(banners) if to_maneuver < b['distanceAlongGeometry']), banners[0])
      out.showFull = to_maneuver < banner['distanceAlongGeometry']
      out.maneuverPrimaryText = banner['primary'].get('text') or ''
      out.maneuverType = banner['primary'].get('type') or ''
      out.maneuverModifier = banner['primary'].get('modifier') or ''
    remaining = 1.0 - along / max(step['distance'], 1)
    future = self.steps[self.step_idx + 1:]
    out.distanceRemaining = step['distance'] * remaining + sum(s['distance'] for s in future)
    out.timeRemaining = step['duration'] * remaining + sum(s['duration'] for s in future)
    # allManeuvers: every maneuver still ahead, at its distance from the car (navd leaves this empty today).
    distance = to_maneuver
    for nxt in future:
      m = nxt['maneuver']
      out.allManeuvers.append(Maneuver(distance, m.get('type', ''), m.get('modifier', '')))
      distance += nxt['distance']
    if to_maneuver < -MANEUVER_TRANSITION_THRESHOLD:
      if self.step_idx + 1 < len(self.steps):
        self.step_idx += 1
      else:
        self.arrived = True
    return out


def direction_index(modifier: str) -> int:
  if modifier in ('left', 'slight left', 'sharp left'):
    return 1
  if modifier in ('right', 'slight right', 'sharp right'):
    return 2
  return 0


def encode_nav_instructions(maneuvers) -> np.ndarray:
  """comma's nav_instructions input (openpilot 0.9.x modeld): one-hot direction per 20 m distance bin."""
  out = np.zeros(NAV_INSTRUCTION_LEN, dtype=np.float32)
  for m in maneuvers:
    idx = NAV_INSTRUCTION_OFFSET + int(math.floor(m.distance / NAV_INSTRUCTION_BIN_METERS))
    if 0 <= idx < NAV_INSTRUCTION_BINS:
      out[idx * 3 + direction_index(m.modifier)] = 1.0
  return out


def encode_nav_state(instr: NavInstruction) -> np.ndarray:
  out = np.zeros(NAV_STATE_LEN, dtype=np.float32)
  if not instr.valid:
    return out
  out[0] = 1.0
  out[1] = np.clip(instr.maneuverDistance / 1000.0, -0.1, 2.0)
  out[2] = min(instr.distanceRemaining / 10000.0, 5.0)
  out[3] = min(instr.speedLimit / 30.0, 2.0)
  if instr.maneuverType in MANEUVER_TYPES:
    out[4 + MANEUVER_TYPES.index(instr.maneuverType)] = 1.0
  if instr.maneuverModifier in MODIFIERS:
    out[4 + len(MANEUVER_TYPES) + MODIFIERS.index(instr.maneuverModifier)] = 1.0
  return out


class RoutePointSampler:
  """The route ahead in the car's frame, at the plan's distances, from navRoute coordinates and a GPS fix."""

  def __init__(self, route_lonlat: np.ndarray):
    self.tracker = RouteTracker(route_lonlat)
    self.route = self.tracker.route
    self.distance = cumulative_distance(self.route)

  def __call__(self, longitude: float, latitude: float, bearing_deg: float) -> np.ndarray:
    progress = max(self.tracker.project(longitude, latitude), 0.0)
    along = np.clip(progress + ROUTE_X, 0, self.distance[-1])
    pts = np.column_stack([np.interp(along, self.distance, self.route[:, i]) for i in (0, 1)])
    east, north = local_meters(pts, (longitude, latitude)).T
    b = math.radians(bearing_deg)  # clockwise from north
    forward = east * math.sin(b) + north * math.cos(b)
    left = -east * math.cos(b) + north * math.sin(b)
    return np.column_stack((forward, left)).astype(np.float32)


def downsample_map(frame: np.ndarray) -> np.ndarray:
  """mapsd's 256x256 frame -> the 128x128 training map (2x2 mean, uint8)."""
  f = frame.astype(np.uint16).reshape(MAP_SIZE, 2, MAP_SIZE, 2).sum(axis=(1, 3))
  return ((f + 2) // 4).astype(np.uint8)
