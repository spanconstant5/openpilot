#!/usr/bin/env python3
"""Guided, receive-only first-time signer research enrollment.

The wizard deliberately separates observation from control. It records three
operator-labelled, parked vehicle states, resolves the physical harness roles by
consensus, and writes a local profile for later authorized research. It temporarily
uses Panda noOutput and relay separation, but never transmits CAN, unlocks an ECU,
dumps memory, loads a signer, or selects a control-message route.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import time
import zipfile
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openpilot.selfdrive.car import signer_start


SETUP_SCHEMA = "signer-setup-state-v1"
PROFILE_SCHEMA = "signer-setup-profile-v1"
DEFAULT_ROOT = Path("/data/signer-setup")
TOPOLOGY_PROFILE_HINT = "toyota_tss3"
STAGES = ("nrtd", "ready", "return_nrtd")
EXPECTED_WAIT_STAGE = {"nrtd": "await_nrtd", "ready": "await_ready", "return_nrtd": "await_return_nrtd"}
MIN_FREE_BYTES = 4 * 1024**3
MIN_SUBSTANTIVE_FRAMES = 5
MIN_NRTD_JACCARD = 0.8
TSK_DUMPER_URL = "https://docs.google.com/document/d/15SGc75xf2APEI8hePDwYObwrK4ig_fO7kr5fY2eaN4Q/edit?tab=t.0"


def _now() -> str:
  return datetime.now(UTC).isoformat()


def _atomic_json(path: Path, value: Any) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
  temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
  temporary.replace(path)


def read_state(root: Path = DEFAULT_ROOT) -> dict[str, Any] | None:
  try:
    value = json.loads((root / "state.json").read_text(encoding="utf-8"))
    return value if value.get("schema") == SETUP_SCHEMA else None
  except (OSError, ValueError, TypeError):
    return None


def _write_state(root: Path, state: dict[str, Any]) -> dict[str, Any]:
  state["schema"] = SETUP_SCHEMA
  state["updated_utc"] = _now()
  _atomic_json(root / "state.json", state)
  return state


def begin_setup(root: Path = DEFAULT_ROOT, *, replace_existing: bool = False) -> dict[str, Any]:
  current = read_state(root)
  if current and current.get("stage") not in ("complete", "blocked", "error") and not replace_existing:
    raise RuntimeError("A first-time setup session is already in progress.")
  root.mkdir(parents=True, exist_ok=True)
  free_bytes = shutil.disk_usage(root).free
  if free_bytes < MIN_FREE_BYTES:
    raise RuntimeError(f"At least 4 GiB free space is required; only {free_bytes / 1024**3:.1f} GiB is available.")
  stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
  session_id = f"{stamp}-{os.getpid()}-{time.time_ns() & 0xFFFF:04x}"
  session_dir = root / "sessions" / session_id
  session_dir.mkdir(parents=True, exist_ok=False)
  return _write_state(root, {
    "session_id": session_id,
    "session_dir": str(session_dir),
    "stage": "await_nrtd",
    "progress": 0,
    "title": "Step 1 of 3: Not Ready To Drive",
    "instruction": "Park safely. Put the vehicle in Not Ready To Drive mode, keep openpilot disengaged, " +
                   "then return here and tap CAPTURE NRTD.",
    "captures": {},
    "topology_profile_hint": TOPOLOGY_PROFILE_HINT,
    "passive_intercept": True,
    "done": False,
    "error": False,
  })


def _validate_snapshot(snapshot: dict[str, Any]) -> None:
  if snapshot.get("v_ego_mps") is not None and float(snapshot["v_ego_mps"]) > 0.3:
    raise RuntimeError("Capture refused because the vehicle is moving. Park before continuing.")
  if snapshot.get("openpilot_enabled"):
    raise RuntimeError("Capture refused because openpilot is engaged. Disengage before continuing.")


def _validate_passive_intercept_snapshot(snapshot: dict[str, Any]) -> None:
  if not snapshot.get("panda_states_seen"):
    raise RuntimeError("Capture refused because Panda safety state is unavailable.")
  modes = snapshot.get("panda_safety_modes", [])
  if not modes or any(mode != "noOutput" for mode in modes):
    raise RuntimeError(f"Capture refused because Panda is not in noOutput safety mode: {modes}.")
  if any(snapshot.get("panda_controls_allowed", [])):
    raise RuntimeError("Capture refused because Panda reports controls allowed.")


class _ParkedCaptureGuard:
  """Continuously enforce the parked/disengaged capture boundary."""
  def __init__(self, timeout: float = 2.0):
    import openpilot.cereal.messaging as messaging
    self.sm = messaging.SubMaster(["deviceState", "pandaStates", "carState", "selfdriveState"])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
      self.sm.update(100)
      if self.sm.seen["pandaStates"] and self.sm.seen["carState"]:
        break

  def snapshot(self, update_timeout: int = 0) -> dict[str, Any]:
    self.sm.update(update_timeout)
    pandas = self.sm["pandaStates"] if self.sm.seen["pandaStates"] else []
    snapshot = {
      "device_started": bool(self.sm["deviceState"].started) if self.sm.seen["deviceState"] else None,
      "ignition": any(bool(p.ignitionLine or p.ignitionCan) for p in pandas),
      "car_state_seen": bool(self.sm.seen["carState"]),
      "standstill": bool(self.sm["carState"].standstill) if self.sm.seen["carState"] else None,
      "v_ego_mps": round(float(self.sm["carState"].vEgo), 3) if self.sm.seen["carState"] else None,
      "openpilot_enabled": bool(self.sm["selfdriveState"].enabled) if self.sm.seen["selfdriveState"] else None,
      "panda_states_seen": bool(self.sm.seen["pandaStates"]),
      "panda_safety_modes": [str(p.safetyModel) for p in pandas],
      "panda_controls_allowed": [bool(p.controlsAllowed) for p in pandas],
    }
    _validate_snapshot(snapshot)
    return snapshot

  def check(self) -> None:
    self.snapshot()

  def check_passive_intercept(self) -> None:
    _validate_passive_intercept_snapshot(self.snapshot())


def _state_snapshot(timeout: float = 2.0) -> dict[str, Any]:
  """Record generic runtime signals and block a capture if the car is moving/engaged."""
  try:
    return _ParkedCaptureGuard(timeout).snapshot()
  except RuntimeError:
    raise
  except Exception as exc:
    return {"snapshot_error": f"{type(exc).__name__}: {exc}"}


def _read_json(path: Path) -> dict[str, Any]:
  return json.loads(path.read_text(encoding="utf-8"))


def _stage_result(stage_root: Path) -> tuple[Path, dict[str, Any]]:
  latest = Path((stage_root / "LATEST").read_text(encoding="utf-8").strip())
  return latest, _read_json(latest / "report.json")


def _raw_inventory(path: Path) -> dict[int, dict[int, dict[str, Any]]]:
  inventory: dict[int, dict[int, dict[str, Any]]] = defaultdict(dict)
  with path.open(encoding="utf-8") as stream:
    for line in stream:
      try:
        frame = json.loads(line)
        bus, address = int(frame["bus"]), int(frame["address"])
      except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        continue
      if bus >= signer_start.RECEIPT_BUS_MIN:
        continue
      item = inventory[bus].setdefault(address, {"count": 0})
      item["count"] += 1
  return inventory


def _topology_consensus(reports: dict[str, dict[str, Any]]) -> dict[str, Any]:
  observations = []
  for stage, report in reports.items():
    topology = report["topology"]
    if topology.get("topology_resolved"):
      observations.append({
        "stage": stage,
        "chassis_bus": topology.get("observed_chassis_bus"),
        "camera_bus": topology.get("observed_camera_bus"),
        "confidence": float(topology.get("confidence", 0.0)),
        "classification": topology.get("status"),
      })
  pairs = Counter((item["chassis_bus"], item["camera_bus"]) for item in observations)
  selected = pairs.most_common(1)[0][0] if pairs else None
  matching = [item for item in observations if (item["chassis_bus"], item["camera_bus"]) == selected]
  conflicts = [item for item in observations if (item["chassis_bus"], item["camera_bus"]) != selected]
  confidence = sum(float(item["confidence"]) for item in matching) / len(matching) if matching else 0.0
  supported_pair = selected in ((0, 2), (2, 0))
  accepted = (supported_pair and len(matching) >= 2 and not conflicts
              and all(float(item["confidence"]) >= 0.65 for item in matching))
  if selected == (0, 2):
    mode = "standard"
  elif selected == (2, 0):
    mode = "reversed"
  elif selected is not None:
    mode = "nonstandard"
  else:
    mode = "unresolved"
  return {
    "accepted_for_capture_analysis": accepted,
    "mode": mode,
    "selected_chassis_bus": selected[0] if selected else None,
    "selected_camera_bus": selected[1] if selected else None,
    "confidence": round(confidence, 3),
    "observations": observations,
    "conflicts": conflicts,
    "automatic_control_routing": False,
    "routing_note": (
      "The mapping is saved for offline analysis only. It never selects a control safety policy or message route automatically."
    ),
  }


def _state_differential(stage_dirs: dict[str, Path], reports: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
  inventories = {stage: _raw_inventory(path / "can_capture.jsonl") for stage, path in stage_dirs.items()}
  durations = {
    stage: max(float((reports or {}).get(stage, {}).get("capture", {}).get("capture_seconds", 1.0)), 0.001)
    for stage in STAGES
  }
  baseline, ready, returned = (inventories[stage] for stage in STAGES)
  buses = sorted(set(baseline) | set(ready) | set(returned))
  ready_only: list[dict[str, Any]] = []
  nrtd_only: list[dict[str, Any]] = []
  large_rate_changes: list[dict[str, Any]] = []
  stability: dict[str, float] = {}
  for bus in buses:
    first_ids, ready_ids, returned_ids = set(baseline.get(bus, {})), set(ready.get(bus, {})), set(returned.get(bus, {}))
    union_nrtd = first_ids | returned_ids
    stability[str(bus)] = round(len(first_ids & returned_ids) / max(len(union_nrtd), 1), 3)
    for address in sorted(ready_ids - union_nrtd):
      ready_only.append({"bus": bus, "address": f"0x{address:03X}", "ready_frames": ready[bus][address]["count"]})
    for address in sorted((first_ids & returned_ids) - ready_ids):
      nrtd_only.append({"bus": bus, "address": f"0x{address:03X}"})
    for address in sorted(ready_ids & union_nrtd):
      ready_count = ready[bus][address]["count"]
      first_rate = baseline.get(bus, {}).get(address, {}).get("count", 0) / durations["nrtd"]
      returned_rate = returned.get(bus, {}).get(address, {}).get("count", 0) / durations["return_nrtd"]
      nrtd_rate = max(first_rate, returned_rate)
      ready_rate = ready_count / durations["ready"]
      ratio = ready_rate / max(nrtd_rate, 0.001)
      if ready_count >= MIN_SUBSTANTIVE_FRAMES and nrtd_rate * min(durations["nrtd"], durations["return_nrtd"]) >= MIN_SUBSTANTIVE_FRAMES \
          and (ratio >= 2.0 or ratio <= 0.5):
        large_rate_changes.append({"bus": bus, "address": f"0x{address:03X}",
                                   "ready_to_nrtd_ratio": round(ratio, 3)})
  substantive_ready_only = [item for item in ready_only if item["ready_frames"] >= MIN_SUBSTANTIVE_FRAMES]
  ready_sync = any(messages.get(0x00F, {}).get("count", 0) >= MIN_SUBSTANTIVE_FRAMES for messages in ready.values())
  nrtd_sync = any(messages.get(0x00F, {}).get("count", 0) >= MIN_SUBSTANTIVE_FRAMES
                  for inv in (baseline, returned) for messages in inv.values())
  meaningful_stability = [value for bus, value in stability.items()
                          if set(baseline.get(int(bus), {})) | set(returned.get(int(bus), {}))]
  nrtd_repeat_stable = bool(meaningful_stability) and min(meaningful_stability) >= MIN_NRTD_JACCARD
  contrast = bool(substantive_ready_only or large_rate_changes or (ready_sync and not nrtd_sync))
  return {
    "ready_only_messages": ready_only,
    "substantive_ready_only_messages": substantive_ready_only,
    "nrtd_only_messages": nrtd_only,
    "large_rate_changes": large_rate_changes,
    "nrtd_repeat_id_jaccard": stability,
    "nrtd_repeat_stable": nrtd_repeat_stable,
    "sync_0x00f": {"ready": ready_sync, "nrtd": nrtd_sync},
    "state_contrast_observed": contrast,
    "note": "State labels are operator assertions; generic CAN traffic cannot independently prove READY on every vehicle.",
  }


def _identity_consensus(reports: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
  exact_by_stage = {
    stage: str(report.get("vehicle", {}).get("car_fingerprint", ""))
    for stage, report in reports.items()
    if report.get("vehicle", {}).get("available", False)
    and report.get("vehicle", {}).get("car_fingerprint") not in (None, "", "MOCK")
    and not report.get("vehicle", {}).get("fuzzy_fingerprint", True)
  }
  conflicts = sorted(set(exact_by_stage.values())) if len(set(exact_by_stage.values())) > 1 else []
  stage_order = {stage: index for index, stage in enumerate(STAGES)}
  selected_stage = max(
    reports,
    key=lambda stage: (
      stage in exact_by_stage,
      len(reports[stage].get("firmware_inventory", [])),
      any("eps" in str(entry.get("ecu", "")).lower() for entry in reports[stage].get("firmware_inventory", [])),
      stage_order.get(stage, -1),
    ),
  )
  firmware_by_key: dict[str, dict[str, Any]] = {}
  for stage in STAGES:
    for entry in reports[stage].get("firmware_inventory", []):
      firmware_by_key[json.dumps(entry, sort_keys=True, default=str)] = entry
  firmware = [firmware_by_key[key] for key in sorted(firmware_by_key)]
  consensus = {
    "selected_stage": selected_stage,
    "exact_fingerprints_by_stage": exact_by_stage,
    "exact_fingerprint_conflicts": conflicts,
    "firmware_counts_by_stage": {stage: len(reports[stage].get("firmware_inventory", [])) for stage in STAGES},
    "merged_firmware_count": len(firmware),
  }
  return reports[selected_stage]["vehicle"], firmware, consensus


def build_profile(reports: dict[str, dict[str, Any]], stage_dirs: dict[str, Path], snapshots: dict[str, Any],
                  session_dir: Path | None = None) -> dict[str, Any]:
  identity, firmware, identity_consensus = _identity_consensus(reports)
  topology = _topology_consensus(reports)
  differential = _state_differential(stage_dirs, reports)
  exact_identity = (identity.get("available", False) and identity.get("car_fingerprint") not in (None, "", "MOCK")
                    and not identity.get("fuzzy_fingerprint", True))
  eps_firmware = any("eps" in str(entry.get("ecu", "")).lower() for entry in firmware)
  research_complete = bool(topology["accepted_for_capture_analysis"] and exact_identity and eps_firmware
                           and not identity_consensus["exact_fingerprint_conflicts"]
                           and differential["state_contrast_observed"] and differential["nrtd_repeat_stable"])
  capture_reports = {
    stage: str((stage_dirs[stage] / "report.json").relative_to(session_dir)) if session_dir else "report.json"
    for stage in STAGES
  }
  return {
    "schema": PROFILE_SCHEMA,
    "created_utc": _now(),
    "vehicle_enrollment": signer_start.vehicle_enrollment(identity, firmware),
    "vehicle": identity,
    "identity_consensus": identity_consensus,
    "firmware_inventory": firmware,
    "operator_labelled_snapshots": snapshots,
    "topology_consensus": topology,
    "state_differential": differential,
    "capture_reports": capture_reports,
    "research_dataset_status": "COMPLETE" if research_complete else "MORE_DATA_REQUIRED",
    "functional_signer_ready": False,
    "functional_signer_note": (
      "This profile is an evidence package, not a signer. A vehicle-specific, authorized acquisition and offline analysis stage is still required."
    ),
    "active_follow_on": {
      "reference": TSK_DUMPER_URL,
      "automatic": False,
      "requirements": [
        "use the supported TSK Manager first and Calvin's dump branch only as its documented fallback",
        "stop unless the dumper preflight reports ready to dump",
        "verify that the ECU identity and memory profile are supported before any active acquisition",
        "maintain 12 V power and keep the vehicle parked in the mode requested by the operator runbook",
      ],
    },
    "control_policy": {
      "automatic_bus_switching": False,
      "reason": "A capture-role inference is not sufficient evidence to change safety or steering routing.",
    },
  }


def _write_final_package(root: Path, state: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
  session_dir = Path(state["session_dir"])
  reports: dict[str, dict[str, Any]] = {}
  stage_dirs: dict[str, Path] = {}
  snapshots: dict[str, Any] = {}
  for stage in STAGES:
    capture = state["captures"][stage]
    stage_dirs[stage] = Path(capture["run_dir"])
    reports[stage] = _read_json(stage_dirs[stage] / "report.json")
    snapshots[stage] = capture.get("snapshot", {})
  profile = build_profile(reports, stage_dirs, snapshots, session_dir)
  _atomic_json(session_dir / "profile.json", profile)
  handoff = [
    "# First-time signer research setup", "",
    f"- Dataset status: **{profile['research_dataset_status']}**",
    f"- Harness mode: `{profile['topology_consensus']['mode']}`",
    f"- Chassis bus: `{profile['topology_consensus']['selected_chassis_bus']}`",
    f"- Camera/FRC bus: `{profile['topology_consensus']['selected_camera_bus']}`",
    f"- State contrast observed: `{profile['state_differential']['state_contrast_observed']}`", "",
    "This is a locally reusable evidence profile, not a functional signer. It does not select control safety or routing.", "",
    f"Authorized active follow-on reference: {TSK_DUMPER_URL}", "",
  ]
  (session_dir / "HANDOFF.md").write_text("\n".join(handoff), encoding="utf-8")
  package_files = [path for path in sorted(session_dir.rglob("*")) if path.is_file() and path.suffix != ".zip"]
  manifest = {}
  for path in package_files:
    digest = hashlib.sha256()
    with path.open("rb") as source:
      while chunk := source.read(1024 * 1024):
        digest.update(chunk)
    manifest[str(path.relative_to(session_dir))] = {"size": path.stat().st_size, "sha256": digest.hexdigest()}
  _atomic_json(session_dir / "manifest.json", manifest)
  archive = session_dir.with_suffix(".zip")
  with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as output:
    for path in [*package_files, session_dir / "manifest.json"]:
      output.write(path, arcname=f"{session_dir.name}/{path.relative_to(session_dir)}")
  enrollment_id = profile["vehicle_enrollment"]["enrollment_id"]
  vehicle_root = root / "vehicles" / enrollment_id
  vehicle_root.mkdir(parents=True, exist_ok=True)
  (vehicle_root / "LATEST").write_text(str(session_dir) + "\n", encoding="utf-8")
  (root / "LATEST").write_text(str(session_dir) + "\n", encoding="utf-8")
  _atomic_json(root / "active.json", {"session_dir": str(session_dir), "archive": str(archive), "profile": profile})
  return archive, profile


def _validate_stage_report(report: dict[str, Any], requested_duration: float) -> None:
  capture = report.get("capture", {})
  if capture.get("cancelled"):
    raise RuntimeError("Capture was interrupted and was not accepted. Repeat this stage.")
  if int(capture.get("frame_count", 0)) <= 0:
    raise RuntimeError("No CAN frames were received. Check the harness/ignition state and repeat this stage.")
  captured = float(capture.get("capture_seconds", 0.0))
  if captured < requested_duration * 0.9:
    raise RuntimeError(f"Capture ended after {captured:.1f}s; at least {requested_duration * 0.9:.1f}s is required. Repeat this stage.")
  if report.get("passive_intercept", {}).get("requested") and report.get("topology", {}).get("status") == "bridged_or_mirrored":
    raise RuntimeError("The passive relay separation did not take effect; CAN0 and CAN2 remained mirrored. Do not use this capture.")


def capture_stage(stage: str, root: Path = DEFAULT_ROOT, duration: float = 60.0,
                  wait_timeout: float = 180.0) -> dict[str, Any]:
  if stage not in STAGES:
    raise ValueError(f"Unknown setup stage: {stage}")
  state = read_state(root)
  valid_stages = {EXPECTED_WAIT_STAGE[stage], f"launching_{stage}"}
  if state is None or state.get("stage") not in valid_stages:
    raise RuntimeError(f"Setup is not waiting for {stage}; current stage is {state.get('stage') if state else 'none'}.")
  try:
    guard = _ParkedCaptureGuard()
    snapshot = guard.snapshot()
  except RuntimeError:
    raise
  except Exception as exc:
    raise RuntimeError(f"Capture refused because the parked/engagement guard is unavailable: {type(exc).__name__}: {exc}") from exc
  state.update(stage=f"capturing_{stage}", progress={"nrtd": 15, "ready": 45, "return_nrtd": 75}[stage],
               title=f"Capturing {stage.replace('_', ' ').upper()}",
               instruction="Stay parked and disengaged. Stock camera/FRC assistance is temporarily isolated during this receive-only capture.",
               done=False, error=False, pid=os.getpid())
  _write_state(root, state)
  session_dir = Path(state["session_dir"])
  stage_root = session_dir / "captures" / stage
  from openpilot.common.params import Params
  relay_params = Params()
  relay_params.put_bool("SignerSetupRelayOpen", True, block=True)
  try:
    # pandad polls at 10 Hz. Give it time to set and verify NO_OUTPUT before
    # driving the relay, then re-check the parked/disengaged guard.
    time.sleep(1.0)
    relay_snapshot = guard.snapshot()
    _validate_passive_intercept_snapshot(relay_snapshot)
    archive, report = signer_start.collect_live(
      duration, min(wait_timeout, 10.0), stage_root,
      capture_guard=guard.check_passive_intercept,
      topology_profile_hint=str(state.get("topology_profile_hint") or TOPOLOGY_PROFILE_HINT),
      passive_intercept=True,
    )
  finally:
    relay_params.remove("SignerSetupRelayOpen")
  _validate_stage_report(report, duration)
  run_dir, _ = _stage_result(stage_root)
  archive.unlink(missing_ok=True)
  state = read_state(root) or state
  state["captures"][stage] = {
    "operator_asserted_mode": "Not Ready To Drive" if stage != "ready" else "Ready To Drive",
    "snapshot": {"before_relay_request": snapshot, "after_relay_request": relay_snapshot},
    "archive": None,
    "run_dir": str(run_dir),
    "topology": report["topology"],
  }
  if stage == "nrtd":
    state.update(stage="await_ready", progress=33, title="Step 2 of 3: Ready To Drive",
                 instruction="Start the vehicle into Ready To Drive, remain parked, keep openpilot disengaged, " +
                             "then return here and tap CAPTURE READY.")
  elif stage == "ready":
    state.update(stage="await_return_nrtd", progress=66, title="Step 3 of 3: Return to NRTD",
                 instruction="Turn the vehicle off or return it to Not Ready To Drive, remain parked, " +
                             "then return here and tap CAPTURE NRTD.")
  else:
    state.update(stage="analyzing", progress=90, title="Comparing all three states",
                 instruction="Resolving a topology consensus and building the local enrollment profile.")
  _write_state(root, state)
  if stage == "return_nrtd":
    archive, profile = _write_final_package(root, state)
    state.update(stage="complete" if profile["research_dataset_status"] == "COMPLETE" else "blocked",
                 progress=100, title="First-time dataset saved",
                 instruction=f"Saved locally at {archive}. " +
                             f"Status: {profile['research_dataset_status']}. This is not yet a functional signer.",
                 archive=str(archive), profile_status=profile["research_dataset_status"], done=True)
    _write_state(root, state)
  return state


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
  parser.add_argument("--begin", action="store_true")
  parser.add_argument("--capture-stage", choices=STAGES)
  parser.add_argument("--duration", type=float, default=60.0)
  parser.add_argument("--wait-timeout", type=float, default=180.0)
  args = parser.parse_args()
  if args.begin == bool(args.capture_stage):
    parser.error("choose exactly one of --begin or --capture-stage")
  if not 10.0 <= args.duration <= 60.0:
    parser.error("--duration must be between 10 and 60 seconds")
  signal.signal(signal.SIGINT, signer_start._request_stop)
  signal.signal(signal.SIGTERM, signer_start._request_stop)
  try:
    if args.begin:
      state = begin_setup(args.root)
    else:
      state = capture_stage(args.capture_stage, args.root, args.duration, args.wait_timeout)
  except Exception as exc:
    state = read_state(args.root) or {}
    if args.begin and state:
      print(json.dumps({"error": f"{type(exc).__name__}: {exc}", "state": state}, sort_keys=True))
      return 1
    retry_stage = EXPECTED_WAIT_STAGE.get(args.capture_stage) if args.capture_stage else None
    state.update(stage=retry_stage or "error", progress=state.get("progress", 0),
                 title="Capture rejected" if retry_stage else "First-time setup stopped",
                 instruction=f"{type(exc).__name__}: {exc}" + (" Tap the capture button to retry this stage." if retry_stage else ""),
                 error=True, done=not bool(retry_stage), pid=None)
    _write_state(args.root, state)
    return 1
  print(json.dumps(state, sort_keys=True))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
