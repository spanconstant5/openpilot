"""Route-learning bundle schema (v1) — tight privacy allowlist.

Each exported field is listed explicitly.  The serializer refuses any key not in
``RECORD_ALLOWED_KEYS`` so a drift in the aggregator cannot leak a new field
(e.g. a GPS trace, a destination name, a VIN) into the uploaded bundles.

Design goals:
  * Tiny on-disk footprint so a comma can retain many weeks of data.
    Expect ~20-60 bytes/record after zstd.  Enums are small integers; counts
    are capped to u16.  A single bundle file is one JSON line per visit plus
    exactly one header line.
  * Interpretable off-car: JSON Lines (``.jsonl.zst``) stays greppable and
    inspectable without any code-gen build step.
  * Stable for a given PMTiles archive: segment identity is the tuple
    (zoom, tile_x, tile_y, segment_index_in_tile) plus ``pmtiles_sha``.  When
    the archive rolls, the receiver treats prior history as a separate epoch
    instead of guessing.

This module is deliberately pure Python stdlib + optional zstandard; do not
import openpilot code at module-import time so the schema can be shipped as a
library to the off-car recalibration tool unchanged.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field, asdict
from enum import IntEnum
from typing import Any, Iterable

SCHEMA_VERSION = 1
SCHEMA_NAME = "openpilot.route_learning.v1"


# ---------------------------------------------------------------------------
# Enums kept as small integers on the wire.
# ---------------------------------------------------------------------------
class RouteMode(IntEnum):
  FASTEST = 0
  BLENDED = 1
  CHILL = 2


class ManeuverType(IntEnum):
  STRAIGHT = 0
  LEFT = 1
  RIGHT = 2
  UTURN = 3
  MERGE_OR_FORK = 4
  EXIT = 5
  ROUNDABOUT = 6
  OTHER = 7


class AlertCategory(IntEnum):
  """Bit positions for the alerts bitfield (``alerts_u16``)."""
  STEER_SATURATED = 0
  STEER_REQUIRED = 1
  LANE_DEPARTURE = 2
  LOW_SPEED_LOCKOUT = 3
  DRIVER_DISTRACTED = 4
  POOR_VISIBILITY = 5
  CAMERA_MALFUNCTION = 6
  CONTROLS_MISMATCH = 7
  PARAMS_D_FAULT = 8
  LOW_MEMORY = 9
  LOW_BATTERY = 10
  # 11..15 reserved — the receiver MUST tolerate unknown bits so v1.x can add
  # new ones without a schema bump.


class DisengageSource(IntEnum):
  NONE = 0
  USER_CANCEL = 1
  USER_BRAKE = 2
  USER_STEER = 3
  SYSTEM_CRITICAL = 4
  SYSTEM_SOFT = 5


# ---------------------------------------------------------------------------
# Header + record dataclasses.  These are what the aggregator builds; the
# ``serialize_*`` helpers below enforce the allowlist.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BundleHeader:
  schema: str            # == SCHEMA_NAME
  schema_version: int    # == SCHEMA_VERSION
  bundle_id: str         # UUIDv7 string, idempotency key on the receiver
  device_id: str         # hex16, HMAC-SHA256(device_key, "route-learning-v1")[:8]
  software_commit: str   # first 12 chars of HEAD when the bundle is sealed
  scorer_version: str    # e.g. "av_route-2026.12.10"
  pmtiles_sha: str       # hex12 of the active Protomaps archive
  created_unix: int      # seconds since epoch, when the bundle is sealed
  record_count: int      # how many record lines follow this header


@dataclass(frozen=True)
class SegmentId:
  z: int                 # tile zoom, == ProtomapsRoadClassifier.SCORE_ZOOM
  x: int                 # tile x
  y: int                 # tile y
  i: int                 # segment index within the tile


@dataclass(frozen=True)
class TimeBucket:
  weekday: int           # 0 (Mon) .. 6 (Sun)
  hour: int              # 0 .. 23


@dataclass(frozen=True)
class SegmentVisit:
  seg: SegmentId
  direction: int         # 0 or 1; derived from heading at entry mod pi
  time_bucket: TimeBucket
  route_mode: int        # RouteMode value
  on_planned_route: bool
  planned_score_u7: int        # 0..100  (-1 if unknown)
  planned_confidence_u7: int   # 0..100  (-1 if unknown)
  sample_count: int            # ticks the vehicle was within this segment
  speed_mps_p50: int           # m/s * 10, truncated
  speed_mps_p90: int
  laneline_prob_p50_u7: int    # 0..100  (-1 if unknown)
  lead_prob_p50_u7: int        # 0..100  (-1 if unknown)
  lac_saturated_ticks: int
  steer_sat_alert_ticks: int
  user_cancel: bool
  user_brake_ticks: int
  disengage_source: int        # DisengageSource value, highest severity seen
  alerts_u16: int              # bitfield: bit k set iff AlertCategory(k) fired
  route_deviation_m: int       # max distance from planned route during visit
  low_speed_behavior: bool     # unusually slow for the segment's class
  maneuver_type: int           # ManeuverType value


# The allowlist is the single source of truth.  Any field name the aggregator
# emits that is not here will fail to serialize.  This includes header fields.
HEADER_ALLOWED_KEYS = {
  "schema", "schema_version", "bundle_id", "device_id", "software_commit",
  "scorer_version", "pmtiles_sha", "created_unix", "record_count",
  # Prior-bundle extras (Layer 1 output).  A visit bundle leaves these empty.
  "layer", "osm_region", "osm_center", "osm_radius_km", "overpass_queried_unix",
}

RECORD_ALLOWED_KEYS = {
  "seg", "direction", "time_bucket", "route_mode", "on_planned_route",
  "planned_score_u7", "planned_confidence_u7", "sample_count",
  "speed_mps_p50", "speed_mps_p90", "laneline_prob_p50_u7", "lead_prob_p50_u7",
  "lac_saturated_ticks", "steer_sat_alert_ticks", "user_cancel",
  "user_brake_ticks", "disengage_source", "alerts_u16", "route_deviation_m",
  "low_speed_behavior", "maneuver_type",
}

SEG_ALLOWED_KEYS = {"z", "x", "y", "i"}
TIME_BUCKET_ALLOWED_KEYS = {"weekday", "hour"}


# Hard-banned substrings that must never appear in any serialized record.  This
# is a belt-and-suspenders check on top of the allowlist in case a future enum
# value or detail string gets smuggled through.
BANNED_SUBSTRINGS = (
  # A "vin" JSON key.  Matched quoted: a bare "vin" substring also hits
  # legitimate OSM values such as highway=living_street.
  '"vin"',
  # destination identifiers / addresses
  "destination", "address", "street_name", "place_name",
  # raw location
  "longitude", "latitude", "gps_trace", "lon_lat",
  # media
  "camera", "image", "frame", "audio", "voice",
  # user identity
  "dongle", "user_email", "email",
)


class SchemaError(ValueError):
  """Raised when a record or header fails the allowlist check."""


def _assert_keys(value: dict, allowed: Iterable[str], where: str) -> None:
  extra = set(value) - set(allowed)
  if extra:
    raise SchemaError(f"{where}: disallowed keys {sorted(extra)}")


# A VIN-shaped value smuggled under any key: 17 chars from the VIN alphabet
# (no I/O/Q), mixing letters and digits.  Checked case-insensitively.
_VIN_RE = re.compile(r"(?<![A-Za-z0-9])(?=[A-HJ-NPR-Za-hj-npr-z0-9]*[0-9])"
                     r"(?=[A-HJ-NPR-Za-hj-npr-z0-9]*[A-HJ-NPR-Za-hj-npr-z])"
                     r"[A-HJ-NPR-Za-hj-npr-z0-9]{17}(?![A-Za-z0-9])")


def _assert_no_banned(line: str) -> None:
  lower = line.lower()
  for banned in BANNED_SUBSTRINGS:
    if banned in lower:
      raise SchemaError(f"serialized line contains banned substring {banned!r}")
  if _VIN_RE.search(line):
    raise SchemaError("serialized line contains a VIN-shaped value")


def header_to_dict(header: BundleHeader) -> dict[str, Any]:
  d = asdict(header)
  _assert_keys(d, HEADER_ALLOWED_KEYS, "header")
  return d


def visit_to_dict(visit: SegmentVisit) -> dict[str, Any]:
  d = asdict(visit)
  _assert_keys(d, RECORD_ALLOWED_KEYS, "record")
  _assert_keys(d["seg"], SEG_ALLOWED_KEYS, "record.seg")
  _assert_keys(d["time_bucket"], TIME_BUCKET_ALLOWED_KEYS, "record.time_bucket")
  # Range checks: the receiver will trust these, so enforce them on the way out.
  if not (0 <= d["direction"] <= 1):
    raise SchemaError("direction out of range")
  if not (0 <= d["time_bucket"]["weekday"] <= 6):
    raise SchemaError("weekday out of range")
  if not (0 <= d["time_bucket"]["hour"] <= 23):
    raise SchemaError("hour out of range")
  if d["route_mode"] not in {m.value for m in RouteMode}:
    raise SchemaError("route_mode out of enum")
  if d["disengage_source"] not in {s.value for s in DisengageSource}:
    raise SchemaError("disengage_source out of enum")
  if d["maneuver_type"] not in {m.value for m in ManeuverType}:
    raise SchemaError("maneuver_type out of enum")
  if not (0 <= d["alerts_u16"] <= 0xFFFF):
    raise SchemaError("alerts_u16 out of range")
  return d


def encode_header_line(header: BundleHeader) -> bytes:
  line = json.dumps(header_to_dict(header), separators=(",", ":"), sort_keys=True)
  _assert_no_banned(line)
  return line.encode("utf-8") + b"\n"


def encode_record_line(visit: SegmentVisit) -> bytes:
  line = json.dumps(visit_to_dict(visit), separators=(",", ":"), sort_keys=True)
  _assert_no_banned(line)
  return line.encode("utf-8") + b"\n"


# ---------------------------------------------------------------------------
# Pseudonymous device identity.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Layer 1 (OSM prior) records.
#
# Keyed by OSM ``way_id`` + direction, not by PMTiles ``(z,x,y,i)``, because
# the seeder runs off-car against raw OSM and has no PMTiles archive to
# consult.  The merger joins Layer 1 and Layer 2 through an optional
# segment_map.jsonl that pairs ``way_id`` with the PMTiles segment indices
# the archive produced for the same geometry.
#
# Factor priors are a subset of AV_FACTOR_WEIGHTS (see av_route.py).  Only
# OSM-visible factors appear here; ``historical_reliability`` is Layer 2
# only, and ``dynamic_conditions`` belongs to a live feed if we ever add
# one.  The last three come from node analysis + geometry (osm_factors.py)
# and only the PBF extract source produces them; Overpass seeds carry the
# first two.
# ---------------------------------------------------------------------------
OSM_SOURCEABLE_FACTORS = ("road_layout", "lane_markings", "traffic_control",
                          "maneuver_simplicity", "lane_change_simplicity")


@dataclass(frozen=True)
class FactorPrior:
  score: int        # 0..100
  confidence: int   # 0..100 — how much OSM tag evidence we had


@dataclass(frozen=True)
class WayPrior:
  osm_way_id: int
  direction: int                 # 0 = forward along way, 1 = reverse
  highway: str                   # raw highway tag value; used for diagnostics
  length_m: int                  # along-way length, truncated meters
  factors: dict[str, FactorPrior]  # keys from OSM_SOURCEABLE_FACTORS


WAY_PRIOR_ALLOWED_KEYS = {
  "osm_way_id", "direction", "highway", "length_m", "factors",
}
FACTOR_PRIOR_ALLOWED_KEYS = {"score", "confidence"}


def prior_to_dict(prior: WayPrior) -> dict[str, Any]:
  d = {
    "osm_way_id": prior.osm_way_id,
    "direction": prior.direction,
    "highway": prior.highway,
    "length_m": prior.length_m,
    "factors": {name: {"score": fp.score, "confidence": fp.confidence}
                for name, fp in prior.factors.items()},
  }
  _assert_keys(d, WAY_PRIOR_ALLOWED_KEYS, "prior")
  for name, fp in d["factors"].items():
    _assert_keys(fp, FACTOR_PRIOR_ALLOWED_KEYS, f"prior.factors[{name!r}]")
    if name not in OSM_SOURCEABLE_FACTORS:
      raise SchemaError(f"factor {name!r} is not OSM-sourceable")
  if not (0 <= d["direction"] <= 1):
    raise SchemaError("prior direction out of range")
  return d


def encode_prior_line(prior: WayPrior) -> bytes:
  line = json.dumps(prior_to_dict(prior), separators=(",", ":"), sort_keys=True)
  _assert_no_banned(line)
  return line.encode("utf-8") + b"\n"


def derive_device_id(device_key: bytes) -> str:
  """Return the 16-hex-char pseudonymous id for this device.

  ``device_key`` is 32 random bytes stored in Params (``RouteLearningDeviceKey``).
  Rotating the Params value cuts the link to all prior uploaded bundles — the
  receiver treats the new id as a brand-new device.
  """
  if len(device_key) < 16:
    raise ValueError("device_key must be at least 16 bytes")
  tag = hmac.new(device_key, b"route-learning-v1", hashlib.sha256).digest()
  return tag[:8].hex()


def content_sha256(data: bytes) -> str:
  return hashlib.sha256(data).hexdigest()
