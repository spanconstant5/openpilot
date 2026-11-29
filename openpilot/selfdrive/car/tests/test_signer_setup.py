import json
import zipfile
from pathlib import Path

from openpilot.selfdrive.car.signer_setup import (
  PROFILE_SCHEMA, _identity_consensus, _state_differential, _topology_consensus, _validate_passive_intercept_snapshot,
  _validate_snapshot, _validate_stage_report, _write_final_package, begin_setup, build_profile, read_state,
)


def report(chassis: int, camera: int, *, confidence: float = 0.9, mode: str | None = None) -> dict:
  status = mode or ("resolved_standard" if (chassis, camera) == (0, 2) else "resolved_reversed")
  return {
    "topology": {
      "topology_resolved": True,
      "observed_chassis_bus": chassis,
      "observed_camera_bus": camera,
      "confidence": confidence,
      "status": status,
    },
    "vehicle_enrollment": {"enrollment_id": "toyota-test"},
    "vehicle": {"available": True, "brand": "toyota", "car_fingerprint": "TEST", "fuzzy_fingerprint": False},
    "firmware_inventory": [{"ecu": "eps", "address": "0x7A1"}],
    "capture": {"capture_seconds": 60.0, "frame_count": 100, "cancelled": False},
  }


def write_capture(directory: Path, frames: list[tuple[int, int, str]]) -> None:
  directory.mkdir(parents=True)
  with (directory / "can_capture.jsonl").open("w", encoding="utf-8") as output:
    for bus, address, data in frames:
      output.write(json.dumps({"bus": bus, "address": address, "data": data}) + "\n")


def test_begin_setup_creates_recoverable_state(tmp_path: Path) -> None:
  state = begin_setup(tmp_path)
  assert state["stage"] == "await_nrtd"
  assert Path(state["session_dir"]).is_dir()
  assert read_state(tmp_path)["session_id"] == state["session_id"]
  try:
    begin_setup(tmp_path)
    raise AssertionError("active setup was replaced without an explicit recovery")
  except RuntimeError:
    pass
  replacement = begin_setup(tmp_path, replace_existing=True)
  assert replacement["session_id"] != state["session_id"]


def test_topology_consensus_accepts_reversed_for_analysis_not_control() -> None:
  reports = {stage: report(2, 0) for stage in ("nrtd", "ready", "return_nrtd")}
  result = _topology_consensus(reports)
  assert result["accepted_for_capture_analysis"]
  assert result["mode"] == "reversed"
  assert result["selected_chassis_bus"] == 2
  assert result["selected_camera_bus"] == 0
  assert not result["automatic_control_routing"]


def test_topology_consensus_blocks_conflicting_states() -> None:
  reports = {"nrtd": report(0, 2), "ready": report(2, 0), "return_nrtd": report(0, 2)}
  result = _topology_consensus(reports)
  assert not result["accepted_for_capture_analysis"]
  assert result["conflicts"]


def test_topology_consensus_blocks_nonstandard_pair_and_weak_member() -> None:
  nonstandard = {stage: report(1, 3) for stage in ("nrtd", "ready", "return_nrtd")}
  assert not _topology_consensus(nonstandard)["accepted_for_capture_analysis"]
  weak = {stage: report(0, 2, confidence=0.9) for stage in ("nrtd", "ready", "return_nrtd")}
  weak["nrtd"]["topology"]["confidence"] = 0.4
  assert not _topology_consensus(weak)["accepted_for_capture_analysis"]


def test_state_differential_finds_ready_only_and_repeat_stability(tmp_path: Path) -> None:
  dirs = {stage: tmp_path / stage for stage in ("nrtd", "ready", "return_nrtd")}
  common = [(0, 0x100, "00" * 8), (2, 0x08A, "11" * 8)]
  write_capture(dirs["nrtd"], common)
  ready_only = [(2, 0x00F, "22" * 8), (2, 0x321, "33" * 8)] * 5
  write_capture(dirs["ready"], common + ready_only)
  write_capture(dirs["return_nrtd"], common)
  result = _state_differential(dirs)
  assert {item["address"] for item in result["ready_only_messages"]} == {"0x00F", "0x321"}
  assert result["sync_0x00f"] == {"ready": True, "nrtd": False}
  assert result["state_contrast_observed"]
  assert result["nrtd_repeat_stable"]
  assert result["nrtd_repeat_id_jaccard"] == {"0": 1.0, "2": 1.0}


def test_profile_is_reusable_evidence_not_functional_signer(tmp_path: Path) -> None:
  dirs = {stage: tmp_path / stage for stage in ("nrtd", "ready", "return_nrtd")}
  common = [(0, 0x100, "00" * 8), (2, 0x08A, "11" * 8)]
  write_capture(dirs["nrtd"], common)
  write_capture(dirs["ready"], common + [(2, 0x00F, "22" * 8)] * 5)
  write_capture(dirs["return_nrtd"], common)
  reports = {stage: report(0, 2) for stage in dirs}
  profile = build_profile(reports, dirs, {stage: {"standstill": True} for stage in dirs})
  assert profile["schema"] == PROFILE_SCHEMA
  assert profile["research_dataset_status"] == "COMPLETE"
  assert not profile["functional_signer_ready"]
  assert not profile["control_policy"]["automatic_bus_switching"]


def test_final_package_sets_local_active_profile_without_nested_zip_duplication(tmp_path: Path) -> None:
  session = tmp_path / "sessions" / "run"
  captures = {}
  common = [(0, 0x100, "00" * 8), (2, 0x08A, "11" * 8)]
  for stage in ("nrtd", "ready", "return_nrtd"):
    run_dir = session / "captures" / stage / "run"
    frames = common + ([(2, 0x00F, "22" * 8)] * 5 if stage == "ready" else [])
    write_capture(run_dir, frames)
    (run_dir / "report.json").write_text(json.dumps(report(0, 2)), encoding="utf-8")
    (run_dir.parent / "redundant.zip").write_bytes(b"nested archive")
    captures[stage] = {"run_dir": str(run_dir), "snapshot": {"standstill": True}}
  state = {"session_dir": str(session), "captures": captures}
  archive, profile = _write_final_package(tmp_path, state)
  assert archive.is_file()
  assert profile["research_dataset_status"] == "COMPLETE"
  active = json.loads((tmp_path / "active.json").read_text(encoding="utf-8"))
  assert active["profile"]["schema"] == PROFILE_SCHEMA
  with zipfile.ZipFile(archive) as package:
    assert any(name.endswith("/profile.json") for name in package.namelist())
    assert not any(name.endswith("redundant.zip") for name in package.namelist())


def test_transient_ready_frame_is_not_state_contrast(tmp_path: Path) -> None:
  dirs = {stage: tmp_path / stage for stage in ("nrtd", "ready", "return_nrtd")}
  common = [(0, 0x100, "00" * 8), (2, 0x08A, "11" * 8)]
  write_capture(dirs["nrtd"], common)
  write_capture(dirs["ready"], common + [(2, 0x321, "33" * 8)])
  write_capture(dirs["return_nrtd"], common)
  result = _state_differential(dirs)
  assert result["ready_only_messages"]
  assert not result["substantive_ready_only_messages"]
  assert not result["state_contrast_observed"]


def test_unstable_returned_nrtd_blocks_completion(tmp_path: Path) -> None:
  dirs = {stage: tmp_path / stage for stage in ("nrtd", "ready", "return_nrtd")}
  write_capture(dirs["nrtd"], [(0, 0x100, "00" * 8), (2, 0x08A, "11" * 8)])
  write_capture(dirs["ready"], [(0, 0x100, "00" * 8), (2, 0x08A, "11" * 8), *([(2, 0x321, "33" * 8)] * 5)])
  write_capture(dirs["return_nrtd"], [(0, 0x777, "00" * 8), (2, 0x666, "11" * 8)])
  reports = {stage: report(0, 2) for stage in dirs}
  profile = build_profile(reports, dirs, {})
  assert not profile["state_differential"]["nrtd_repeat_stable"]
  assert profile["research_dataset_status"] == "MORE_DATA_REQUIRED"


def test_identity_uses_later_exact_cache_and_blocks_conflict() -> None:
  reports = {stage: report(0, 2) for stage in ("nrtd", "ready", "return_nrtd")}
  reports["nrtd"]["vehicle"].update(car_fingerprint=None, fuzzy_fingerprint=True)
  reports["ready"]["vehicle"].update(car_fingerprint=None, fuzzy_fingerprint=True)
  identity, _, consensus = _identity_consensus(reports)
  assert identity["car_fingerprint"] == "TEST"
  assert consensus["selected_stage"] == "return_nrtd"
  reports["ready"]["vehicle"]["car_fingerprint"] = "OTHER"
  reports["ready"]["vehicle"]["fuzzy_fingerprint"] = False
  assert _identity_consensus(reports)[2]["exact_fingerprint_conflicts"] == ["OTHER", "TEST"]


def test_capture_validation_rejects_empty_short_cancelled_and_moving() -> None:
  for capture in (
    {"capture_seconds": 60, "frame_count": 0, "cancelled": False},
    {"capture_seconds": 10, "frame_count": 10, "cancelled": False},
    {"capture_seconds": 60, "frame_count": 10, "cancelled": True},
  ):
    try:
      _validate_stage_report({"capture": capture}, 60)
      raise AssertionError("invalid capture accepted")
    except RuntimeError:
      pass
  _validate_stage_report({"capture": {"capture_seconds": 59, "frame_count": 10, "cancelled": False}}, 60)
  try:
    _validate_stage_report({
      "capture": {"capture_seconds": 60, "frame_count": 10, "cancelled": False},
      "passive_intercept": {"requested": True},
      "topology": {"status": "bridged_or_mirrored"},
    }, 60)
    raise AssertionError("mirrored passive-intercept capture accepted")
  except RuntimeError:
    pass
  for snapshot in ({"v_ego_mps": 0.31}, {"openpilot_enabled": True}):
    try:
      _validate_snapshot(snapshot)
      raise AssertionError("unsafe snapshot accepted")
    except RuntimeError:
      pass


def test_passive_intercept_requires_verified_no_output() -> None:
  _validate_passive_intercept_snapshot({
    "panda_states_seen": True,
    "panda_safety_modes": ["noOutput"],
    "panda_controls_allowed": [False],
  })
  for snapshot in (
    {"panda_states_seen": False},
    {"panda_states_seen": True, "panda_safety_modes": ["toyota"], "panda_controls_allowed": [False]},
    {"panda_states_seen": True, "panda_safety_modes": ["noOutput"], "panda_controls_allowed": [True]},
  ):
    try:
      _validate_passive_intercept_snapshot(snapshot)
      raise AssertionError("unsafe Panda state accepted")
    except RuntimeError:
      pass
