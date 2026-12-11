"""Schema allowlist + no-banned-substrings tests (stdlib unittest)."""
from __future__ import annotations

import json
import unittest

from openpilot.selfdrive.navigation.route_learning.schema import (
  AlertCategory, BundleHeader, DisengageSource, ManeuverType, RouteMode,
  SCHEMA_NAME, SCHEMA_VERSION, SchemaError, SegmentId, SegmentVisit,
  TimeBucket, derive_device_id, encode_header_line, encode_record_line,
  BANNED_SUBSTRINGS,
)
from openpilot.selfdrive.navigation.route_learning import schema as _schema


def _good_header() -> BundleHeader:
  return BundleHeader(
    schema=SCHEMA_NAME, schema_version=SCHEMA_VERSION,
    bundle_id="018fbd00-0000-7000-8000-000000000000",
    device_id="0123456789abcdef", software_commit="ea1bd7bc2299",
    scorer_version="av_route-2026.12.10", pmtiles_sha="abcdef012345",
    created_unix=1_765_000_000, record_count=0,
  )


def _good_visit(**over) -> SegmentVisit:
  defaults = dict(
    seg=SegmentId(z=14, x=4210, y=6141, i=37), direction=0,
    time_bucket=TimeBucket(weekday=2, hour=17),
    route_mode=RouteMode.BLENDED.value, on_planned_route=True,
    planned_score_u7=72, planned_confidence_u7=55, sample_count=14,
    speed_mps_p50=130, speed_mps_p90=170,
    laneline_prob_p50_u7=88, lead_prob_p50_u7=12,
    lac_saturated_ticks=0, steer_sat_alert_ticks=0, user_cancel=False,
    user_brake_ticks=0, disengage_source=DisengageSource.NONE.value,
    alerts_u16=0, route_deviation_m=3, low_speed_behavior=False,
    maneuver_type=ManeuverType.STRAIGHT.value,
  )
  defaults.update(over)
  return SegmentVisit(**defaults)


class _PatchAttr:
  """Context manager replacement for pytest's monkeypatch.setattr."""
  def __init__(self, obj, name, value):
    self._obj, self._name, self._value = obj, name, value
    self._orig = getattr(obj, name)
  def __enter__(self):
    setattr(self._obj, self._name, self._value)
    return self
  def __exit__(self, *a):
    setattr(self._obj, self._name, self._orig)


class TestSchema(unittest.TestCase):
  def test_encoded_lines_roundtrip(self):
    h = json.loads(encode_header_line(_good_header()))
    r = json.loads(encode_record_line(_good_visit()))
    self.assertEqual(h["schema"], SCHEMA_NAME)
    self.assertEqual(r["seg"], {"z": 14, "x": 4210, "y": 6141, "i": 37})

  def test_banned_substrings_absent_from_good_records(self):
    record = encode_record_line(_good_visit()).decode().lower()
    for banned in BANNED_SUBSTRINGS:
      self.assertNotIn(banned, record, f"banned {banned!r} in record")

  def test_disallowed_record_key_rejected(self):
    orig = _schema.visit_to_dict
    def inject(v):
      d = orig(v)
      d["longitude"] = -87.63  # must never persist
      return d
    with _PatchAttr(_schema, "visit_to_dict", inject):
      with self.assertRaises(SchemaError):
        _schema.encode_record_line(_good_visit())

  def test_direction_range_enforced(self):
    with self.assertRaises(SchemaError):
      encode_record_line(_good_visit(direction=2))

  def test_route_mode_enum_enforced(self):
    with self.assertRaises(SchemaError):
      encode_record_line(_good_visit(route_mode=99))

  def test_disengage_source_enum_enforced(self):
    with self.assertRaises(SchemaError):
      encode_record_line(_good_visit(disengage_source=99))

  def test_alerts_u16_range_enforced(self):
    with self.assertRaises(SchemaError):
      encode_record_line(_good_visit(alerts_u16=0x1FFFF))

  def test_alerts_u16_tolerates_future_bits(self):
    bits = (1 << 15) | (1 << AlertCategory.STEER_SATURATED)
    line = encode_record_line(_good_visit(alerts_u16=bits))
    self.assertEqual(json.loads(line)["alerts_u16"], bits)

  def test_banned_substring_in_header_value_rejected(self):
    orig = _schema.header_to_dict
    def tainted(h):
      d = orig(h)
      d["scorer_version"] = "av_route-camera-overlay"  # 'camera' is banned
      return d
    with _PatchAttr(_schema, "header_to_dict", tainted):
      with self.assertRaises(SchemaError):
        _schema.encode_header_line(_good_header())

  def test_living_street_prior_not_flagged_as_vin(self):
    # Regression: the old bare "vin" substring rejected highway=living_street.
    p = _schema.WayPrior(123, 0, "living_street", 80,
                         {"road_layout": _schema.FactorPrior(score=20, confidence=95)})
    self.assertIn(b"living_street", _schema.encode_prior_line(p))

  def test_vin_key_and_vin_shaped_value_rejected(self):
    orig = _schema.header_to_dict
    for key, value in (("vin", "x"), ("scorer_version", "1HGCM82633A004352")):
      def tainted(h, key=key, value=value):
        d = orig(h)
        d[key] = value
        return d
      with _PatchAttr(_schema, "header_to_dict", tainted):
        with self.assertRaises(SchemaError, msg=key):
          _schema.encode_header_line(_good_header())

  def test_device_id_deterministic_and_pseudonymous(self):
    key = b"\x01" * 32
    self.assertEqual(derive_device_id(key), derive_device_id(key))
    self.assertEqual(len(derive_device_id(key)), 16)
    self.assertNotEqual(derive_device_id(b"\x02" * 32), derive_device_id(key))

  def test_device_id_requires_minimum_entropy(self):
    with self.assertRaises(ValueError):
      derive_device_id(b"short")

  def test_device_id_hex_only(self):
    int(derive_device_id(b"\xab" * 32), 16)  # does not raise


if __name__ == "__main__":
  unittest.main()
