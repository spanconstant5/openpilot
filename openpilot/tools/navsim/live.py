"""Build model inputs on the car from the messages navd and mapsd already publish.

This is the on-device half of the interface the simulator trains against:

* ``navInstruction`` -> nav_instructions (allManeuvers, or the current maneuver when
  navd leaves allManeuvers empty, which it does today) and nav_state
* ``navRoute`` + ``gpsLocationExternal`` -> route_points
* mapsd's VISION_STREAM_MAP frame (256x256 uint8) -> map (128x128)
* ``carState`` vEgo/aEgo and the last desired curvature -> ego

Messages are read by attribute, so cereal readers, the simulator's dataclasses and
test doubles all work.  Nothing here is started by the manager; wiring a model into
modeld or a shadow daemon is a separate, reviewed step.
"""
from __future__ import annotations

import numpy as np

from openpilot.tools.navsim.nav import (Maneuver, NavInstruction, RoutePointSampler, downsample_map, encode_nav_instructions,
                                        encode_nav_state)


def nav_instruction_from_msg(msg, valid: bool = True) -> NavInstruction:
  maneuvers = [Maneuver(float(m.distance), str(m.type), str(m.modifier)) for m in getattr(msg, 'allManeuvers', [])]
  instr = NavInstruction(valid=valid, maneuverDistance=float(msg.maneuverDistance), maneuverType=str(msg.maneuverType),
                         maneuverModifier=str(msg.maneuverModifier), distanceRemaining=float(msg.distanceRemaining),
                         timeRemaining=float(msg.timeRemaining), speedLimit=float(getattr(msg, 'speedLimit', 0.0)),
                         showFull=bool(getattr(msg, 'showFull', False)), allManeuvers=maneuvers)
  if valid and not maneuvers and instr.maneuverType:
    instr.allManeuvers = [Maneuver(instr.maneuverDistance, instr.maneuverType, instr.maneuverModifier)]
  return instr


class LiveNavInputs:
  def __init__(self):
    self.route = np.empty((0, 2))
    self.sampler: RoutePointSampler | None = None
    self.instruction = NavInstruction()
    self.map = np.zeros((128, 128), dtype=np.uint8)
    self.route_points = np.zeros((33, 2), dtype=np.float32)

  def update_route(self, nav_route_msg):
    route = np.array([(c.longitude, c.latitude) for c in nav_route_msg.coordinates], dtype=np.float64).reshape((-1, 2))
    if not np.array_equal(route, self.route):
      self.route = route
      self.sampler = RoutePointSampler(route) if len(route) >= 2 else None

  def update_instruction(self, msg, valid: bool = True):
    self.instruction = nav_instruction_from_msg(msg, valid) if valid else NavInstruction()

  def update_gps(self, longitude: float, latitude: float, bearing_deg: float):
    if self.sampler is not None:
      self.route_points = self.sampler(longitude, latitude, bearing_deg)
    else:
      self.route_points = np.zeros((33, 2), dtype=np.float32)

  def update_map(self, frame: np.ndarray | bytes):
    frame = np.frombuffer(frame, dtype=np.uint8).reshape(256, 256) if isinstance(frame, (bytes, bytearray, memoryview)) else frame
    self.map = downsample_map(np.asarray(frame, dtype=np.uint8).reshape(256, 256))

  def inputs(self, v_ego: float, a_ego: float, curvature: float) -> dict[str, np.ndarray]:
    return {
      'map': self.map[None, None],
      'nav_instructions': encode_nav_instructions(self.instruction.allManeuvers)[None],
      'nav_state': encode_nav_state(self.instruction)[None],
      'route_points': self.route_points[None].astype(np.float32),
      'ego': np.array([[v_ego / 30.0, a_ego / 3.0, curvature * 10.0, 1.0]], dtype=np.float32),
    }
