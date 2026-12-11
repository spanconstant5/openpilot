"""Per-road AV factors beyond road class: traffic control, curves, lanes.

``osm_seed`` scores ``road_layout`` and ``lane_markings`` from a way's own
tags.  The three factors here need more than tags:

* ``traffic_control``: the control nodes on the way (signals, stop/yield
  signs, crossings, rail crossings, mini-roundabouts) and the at-grade
  junctions it passes through (topology: nodes shared with other roads).
* ``maneuver_simplicity``: geometry.  The tightest curve on the way, as the
  lateral acceleration it demands at the road's design speed (advisory >
  posted > class default).  Curves past what the car can steer are the
  usual cause of steering-saturation alerts.
* ``lane_change_simplicity``: lanes per direction, dedicated turn lanes
  and lane drops (``turn:lanes``), ramps that end in a merge, roundabouts.

Scores are 0..100 (higher = easier for openpilot) with a 0..100 confidence
that reflects how much of the evidence came from explicit tags rather than
class defaults.  The route scorer (av_route) multiplies each factor weight
by that confidence, so a guess carries less than a tagged fact, and
Layer-2 drives override both.

Pure stdlib + numpy (numpy only in ``junction_table``).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

# ---- control nodes ----------------------------------------------------------
SIGNAL, CROSS_SIGNAL, STOP, STOP_ALL, GIVE_WAY, CROSSING, RAIL, MINI_RBT = range(8)
CONTROL_NAMES = ("signal", "signal_crossing", "stop", "all_way_stop", "give_way",
                 "crossing", "rail_crossing", "mini_roundabout")

# Cost of one event, in score points per event per km.  Signals are the
# cheapest controlled junction for openpilot (clear stop/go, lead cars);
# signs, unsignalled pedestrian crossings and rail crossings need judgement.
CONTROL_PENALTY = (3.0, 2.0, 8.0, 12.0, 7.0, 5.0, 12.0, 10.0)
JUNCTION_PENALTY = 3.0            # at-grade junction with no control tagged
MIN_KM = 0.2                      # short ways: density over at least 200 m
ENDPOINT_SHARE = 0.5              # an event on a way's end node is shared with the next way

# Tag filter for the node pass (pyosmium TagFilter pairs).
CONTROL_NODE_TAGS = (("highway", "traffic_signals"), ("highway", "stop"), ("highway", "give_way"),
                     ("highway", "crossing"), ("railway", "level_crossing"), ("highway", "mini_roundabout"))


def node_control_kind(tags) -> int | None:
  hw = tags.get("highway")
  if hw == "traffic_signals":
    return SIGNAL
  if hw == "stop":
    return STOP_ALL if tags.get("stop") == "all" else STOP
  if hw == "give_way":
    return GIVE_WAY
  if hw == "mini_roundabout":
    return MINI_RBT
  if tags.get("railway") == "level_crossing":
    return RAIL
  if hw == "crossing":
    c = tags.get("crossing")
    if c == "no":
      return None
    return CROSS_SIGNAL if c == "traffic_signals" else CROSSING
  return None


# ---- road classes -------------------------------------------------------------
# Finer than HIGHWAY_RANK: used to decide which road a stop sign belongs to.
CLASS_ORDER = {
  "motorway": 13, "trunk": 12, "primary": 11, "secondary": 10, "tertiary": 9,
  "motorway_link": 8, "trunk_link": 7, "primary_link": 6, "secondary_link": 5,
  "tertiary_link": 4, "unclassified": 3, "residential": 2, "living_street": 1, "service": 0,
}
GRADE_SEPARATED = frozenset({"motorway", "motorway_link"})
_GRADE_SEPARATED_MASK = sum(1 << CLASS_ORDER[c] for c in GRADE_SEPARATED)

# Design speed (m/s) when no maxspeed is tagged: typical US limits.
_MPH = 0.44704
DEFAULT_SPEED = {
  "motorway": 65 * _MPH, "trunk": 55 * _MPH, "primary": 45 * _MPH, "secondary": 40 * _MPH,
  "tertiary": 35 * _MPH, "unclassified": 30 * _MPH, "residential": 25 * _MPH,
  "living_street": 15 * _MPH, "service": 15 * _MPH,
  "motorway_link": 35 * _MPH, "trunk_link": 35 * _MPH, "primary_link": 30 * _MPH,
  "secondary_link": 30 * _MPH, "tertiary_link": 25 * _MPH,
}
DEFAULT_LANES_PER_DIR = {"motorway": 3, "trunk": 2, "primary": 2}

# ---- curve thresholds -----------------------------------------------------------
CHORD_M = 15.0          # resample spacing for curvature (smooths OSM node noise)
LAT_EASY = 1.0          # m/s^2: no steering effort to speak of
LAT_HARD = 3.0          # m/s^2: around the steering-torque limit
LAT_ZERO = 4.0          # m/s^2: beyond it
TIGHT_RADIUS_M = 25.0   # a corner inside the way (L-bend, cul-de-sac bulb) ...
TIGHT_CORNER_SCORE = 40.0  # ... scores like a turn: driven slowly, but openpilot needs help
CORNER_LAT = 6.0        # m/s^2 at design speed: no real curve is built this tight → it's a corner


@dataclass
class WayContext:
  """Evidence for one way that its tags alone don't carry."""
  controls: list[float] = field(default_factory=lambda: [0.0] * len(CONTROL_NAMES))
  junctions: float = 0.0          # uncontrolled at-grade junctions (endpoint ones count half)
  max_curvature: float = 0.0      # 1/m, over >= CHORD_M chords
  turn_deg: float = 0.0           # total heading change along the way

  def attrs(self, tags: dict, length_m: int) -> dict:
    """Raw evidence for the map editor (rounded, only non-zero entries)."""
    out = {name: round(v, 1) for name, v in zip(CONTROL_NAMES, self.controls) if v}
    if self.junctions:
      out["junctions"] = round(self.junctions, 1)
    speed, src = design_speed(tags)
    out["speed_mph"] = round(speed / _MPH)
    out["speed_src"] = src
    if self.max_curvature > 0:
      out["min_radius_m"] = round(1.0 / self.max_curvature)
      if not is_corner(speed, self.max_curvature):
        out["peak_lat_accel"] = round(speed * speed * self.max_curvature, 2)
      else:
        out["tight_corner"] = 1
    out["lanes_dir"] = lanes_per_direction(tags)[0]
    return out


# ---- geometry -------------------------------------------------------------------
def curve_stats(pts: list[tuple[float, float]]) -> tuple[float, float]:
  """(max curvature 1/m, total |heading change| deg) of a local-metre polyline.

  Points closer than CHORD_M to the last kept point are skipped, so dense
  OSM noise doesn't read as a hairpin.  Curvature at a kept point is the
  turn angle over the mean of its two chords."""
  if len(pts) < 3:
    return 0.0, 0.0
  kept = [pts[0]]
  for p in pts[1:-1]:
    q = kept[-1]
    if math.hypot(p[0] - q[0], p[1] - q[1]) >= CHORD_M:
      kept.append(p)
  last = pts[-1]
  if math.hypot(last[0] - kept[-1][0], last[1] - kept[-1][1]) < CHORD_M * 0.5 and len(kept) > 1:
    kept[-1] = last
  else:
    kept.append(last)
  if len(kept) < 3:
    return 0.0, 0.0
  max_k = total = 0.0
  for i in range(1, len(kept) - 1):
    ax, ay = kept[i][0] - kept[i - 1][0], kept[i][1] - kept[i - 1][1]
    bx, by = kept[i + 1][0] - kept[i][0], kept[i + 1][1] - kept[i][1]
    la, lb = math.hypot(ax, ay), math.hypot(bx, by)
    if la <= 0 or lb <= 0:
      continue
    ang = abs(math.atan2(ax * by - ay * bx, ax * bx + ay * by))
    total += ang
    k = ang / ((la + lb) / 2.0)
    if k > max_k:
      max_k = k
  return max_k, math.degrees(total)


# ---- tag parsing ------------------------------------------------------------------
_SPEED_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(mph|km/h|kmh|kph)?\s*$", re.I)


def parse_speed(value: str | None) -> float | None:
  """OSM maxspeed → m/s ("35 mph", "50", "50 km/h"); None if unusable."""
  if not value:
    return None
  m = _SPEED_RE.match(value.split(";")[0])
  if not m:
    return None
  v = float(m.group(1))
  if v <= 0:
    return None
  return v * _MPH if (m.group(2) or "").lower() == "mph" else v / 3.6


def design_speed(tags: dict) -> tuple[float, str]:
  for key, src in (("maxspeed:advisory", "advisory"), ("maxspeed", "posted")):
    v = parse_speed(tags.get(key))
    if v:
      return v, src
  return DEFAULT_SPEED.get(tags.get("highway", ""), 25 * _MPH), "default"


def _int(value: str | None) -> int | None:
  try:
    n = int(str(value).split(";")[0])
    return n if 0 < n < 20 else None
  except (TypeError, ValueError):
    return None


def _oneway(tags: dict) -> bool:
  return tags.get("oneway") in ("yes", "true", "1", "-1") or tags.get("junction") in ("roundabout", "circular")


def lanes_per_direction(tags: dict) -> tuple[int, bool]:
  """(lanes in the busier direction, whether that came from a tag)."""
  fwd, bwd = _int(tags.get("lanes:forward")), _int(tags.get("lanes:backward"))
  if fwd or bwd:
    return max(fwd or 0, bwd or 0), True
  total = _int(tags.get("lanes"))
  if total:
    return (total if _oneway(tags) else max(1, math.ceil(total / 2))), True
  return DEFAULT_LANES_PER_DIR.get(tags.get("highway", ""), 1), False


def _turn_lane_profile(tags: dict) -> tuple[int, bool, bool]:
  """(distinct turn directions, has a lane drop, tagged at all)."""
  values = [tags.get(k) for k in ("turn:lanes", "turn:lanes:forward", "turn:lanes:backward")]
  values = [v for v in values if v]
  if not values:
    return 0, False, False
  dirs: set[str] = set()
  drop = False
  for v in values:
    for lane in v.split("|"):
      for t in lane.split(";"):
        t = t.strip()
        if t.startswith("merge_to"):
          drop = True
        elif t in ("left", "slight_left", "sharp_left", "reverse"):
          dirs.add("left")
        elif t in ("right", "slight_right", "sharp_right"):
          dirs.add("right")
        elif t in ("through", "", "none"):
          dirs.add("through")
  return len(dirs), drop, True


# ---- factor scores ------------------------------------------------------------------
def _clamp(v: float) -> int:
  return int(round(min(100.0, max(0.0, v))))


def traffic_control(tags: dict, length_m: int, ctx: WayContext) -> tuple[int, int]:
  km = max(length_m / 1000.0, MIN_KM)
  cost = sum(p * n for p, n in zip(CONTROL_PENALTY, ctx.controls)) + JUNCTION_PENALTY * ctx.junctions
  score = _clamp(100.0 - cost / km)
  # Junction topology is exact; control tagging is good for signals and
  # patchy for signs, so a busy way with no tagged control is less certain.
  events = sum(ctx.controls) + ctx.junctions
  conf = 80 if events == 0 else (70 if sum(ctx.controls) else 55)
  return score, conf


def is_corner(speed: float, curvature: float) -> bool:
  """Too tight to be a curve taken at speed: an L-bend, a cul-de-sac bulb,
  or the road turning at a junction."""
  return curvature > 0 and (1.0 / curvature < TIGHT_RADIUS_M or speed * speed * curvature > CORNER_LAT)


def maneuver_simplicity(tags: dict, length_m: int, ctx: WayContext) -> tuple[int, int]:
  speed, src = design_speed(tags)
  conf = {"advisory": 80, "posted": 70, "default": 55}[src]
  if tags.get("junction") in ("roundabout", "circular"):
    return 30, 85
  if ctx.max_curvature <= 0:
    return 100, conf + 10        # straight (or too short to bend)
  corner = is_corner(speed, ctx.max_curvature)
  lat = 0.0 if corner else speed * speed * ctx.max_curvature
  if lat <= LAT_EASY:
    score = 100.0
  elif lat <= LAT_HARD:
    score = 100.0 - 80.0 * (lat - LAT_EASY) / (LAT_HARD - LAT_EASY)
  else:
    score = max(0.0, 20.0 - 20.0 * (lat - LAT_HARD) / (LAT_ZERO - LAT_HARD))
  if corner:
    score = min(score, TIGHT_CORNER_SCORE)
  # Winding roads: lots of heading change per km even if no single curve is extreme.
  winding = ctx.turn_deg / max(length_m / 1000.0, MIN_KM)
  score -= min(20.0, max(0.0, winding - 90.0) / 30.0)
  return _clamp(score), conf


def lane_change_simplicity(tags: dict) -> tuple[int, int]:
  hw = tags.get("highway", "")
  if tags.get("junction") in ("roundabout", "circular"):
    return 40, 85
  lanes, lanes_tagged = lanes_per_direction(tags)
  dirs, drop, turn_tagged = _turn_lane_profile(tags)
  score = 95.0
  score -= min(30.0, 10.0 * max(0, lanes - 2))       # each lane past two: more cut-ins and choices
  if dirs >= 3:
    score -= 15.0
  elif dirs == 2:
    score -= 8.0
  if drop:
    score -= 15.0
  if hw in ("motorway_link", "trunk_link"):
    score -= 25.0                                    # ends in a merge or a diverge
  elif hw.endswith("_link"):
    score -= 10.0
  conf = (70 if lanes_tagged else 45) + (10 if turn_tagged else 0)
  return _clamp(score), conf


# ---- junction topology (after the parse) ------------------------------------------
@dataclass
class JunctionTable:
  """Per shared node: how many way-ends meet there and which classes."""
  ids: "object"           # np.ndarray int64, sorted node ids with valence >= 3
  min_class: "object"     # np.ndarray int8
  class_mask: "object"    # np.ndarray int32

  def lookup(self, node_ids) -> tuple["object", "object", "object"]:
    import numpy as np
    node_ids = np.asarray(node_ids, dtype=np.int64)
    if not len(self.ids):
      n = len(node_ids)
      return np.zeros(n, bool), np.zeros(n, np.int8), np.zeros(n, np.int32)
    pos = np.searchsorted(self.ids, node_ids)
    pos_c = np.minimum(pos, len(self.ids) - 1)
    hit = (pos < len(self.ids)) & (self.ids[pos_c] == node_ids)
    return hit, self.min_class[pos_c], self.class_mask[pos_c]


def junction_table(ways: list[tuple["object", str]]) -> JunctionTable:
  """``ways``: (node-id array, highway) for every seeded way.  A node is an
  at-grade junction when >= 3 way-ends meet (interior nodes count 2)."""
  import numpy as np
  if not ways:
    e = np.empty(0, np.int64)
    return JunctionTable(e, np.empty(0, np.int8), np.empty(0, np.int32))
  ids = np.concatenate([np.asarray(r, dtype=np.int64) for r, _ in ways])
  weight = np.concatenate([np.r_[1, np.full(max(0, len(r) - 2), 2, np.int8), 1][:len(r)] if len(r) >= 2
                           else np.ones(len(r), np.int8) for r, _ in ways]).astype(np.int32)
  cls = np.concatenate([np.full(len(r), CLASS_ORDER.get(h, 0), np.int8) for r, h in ways])
  order = np.argsort(ids, kind="stable")
  ids, weight, cls = ids[order], weight[order], cls[order]
  uniq, start = np.unique(ids, return_index=True)
  valence = np.add.reduceat(weight, start)
  min_cls = np.minimum.reduceat(cls, start)
  mask = np.bitwise_or.reduceat((np.int32(1) << cls.astype(np.int32)), start)
  keep = valence >= 3
  return JunctionTable(uniq[keep], min_cls[keep].astype(np.int8), mask[keep].astype(np.int32))


def way_context(node_ids, highway: str, controls: dict[int, int], junction, curve: tuple[float, float]) -> WayContext:
  """Controls and uncontrolled junctions along one way.

  ``junction``: this way's slice of ``JunctionTable.lookup`` over its node
  ids — (is_junction, min_class, class_mask) arrays."""
  ctx = WayContext(max_curvature=curve[0], turn_deg=curve[1])
  n = len(node_ids)
  if n == 0:
    return ctx
  is_junction, min_cls, mask = junction
  my_cls = CLASS_ORDER.get(highway, 0)
  last = n - 1
  for i in range(n):
    share = ENDPOINT_SHARE if i == 0 or i == last else 1.0
    j = bool(is_junction[i])
    kind = controls.get(int(node_ids[i])) if controls else None
    # A stop/yield sign on a junction node governs the minor road only.
    if kind in (STOP, GIVE_WAY) and j and my_cls > int(min_cls[i]):
      kind = None
    if kind is not None:
      ctx.controls[kind] += share
    elif j and int(mask[i]) & ~_GRADE_SEPARATED_MASK:   # ramps meeting motorways aren't cross traffic
      ctx.junctions += share
  return ctx


def extra_factors(tags: dict, length_m: int, ctx: WayContext) -> dict[str, tuple[int, int]]:
  return {
    "traffic_control": traffic_control(tags, length_m, ctx),
    "maneuver_simplicity": maneuver_simplicity(tags, length_m, ctx),
    "lane_change_simplicity": lane_change_simplicity(tags),
  }
