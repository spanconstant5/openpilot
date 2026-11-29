from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from typing import Any

from openpilot.selfdrive.car.signer_setup import DEFAULT_ROOT, EXPECTED_WAIT_STAGE, STAGES, _write_state, begin_setup, read_state


LOG_FILE = DEFAULT_ROOT / "launcher.log"
STALE_LAUNCH_SECONDS = 15.0


def process_running(pid: int | None) -> bool:
  if not pid or pid <= 1:
    return False
  try:
    os.kill(pid, 0)
    return True
  except (OSError, ValueError):
    return False


def setup_running() -> bool:
  state = read_state()
  return bool(state and state.get("stage", "").startswith(("launching_", "capturing_", "analyzing"))
              and not _stale_capture(state))


def _state_age_seconds(state: dict[str, Any]) -> float:
  try:
    updated = datetime.fromisoformat(str(state["updated_utc"]))
    if updated.tzinfo is None:
      updated = updated.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - updated).total_seconds())
  except (KeyError, TypeError, ValueError):
    return float("inf")


def _stale_capture(state: dict[str, Any] | None) -> bool:
  if state is None or not str(state.get("stage", "")).startswith(("launching_", "capturing_", "analyzing")):
    return False
  pid = state.get("pid")
  return bool((pid and not process_running(pid)) or (not pid and _state_age_seconds(state) > STALE_LAUNCH_SECONDS))


def _capture_for_stage(stage: str) -> str | None:
  for capture, waiting in EXPECTED_WAIT_STAGE.items():
    if waiting == stage:
      return capture
  return None


def status_label() -> str:
  state = read_state()
  if state is None:
    return "BEGIN"
  stage = str(state.get("stage", ""))
  if _stale_capture(state):
    return "ERROR"
  labels = {
    "await_nrtd": "CAPTURE NRTD",
    "await_ready": "CAPTURE READY",
    "await_return_nrtd": "CAPTURE NRTD",
    "complete": "NEW TEST",
    "blocked": "NEW TEST",
    "error": "RESTART",
  }
  if stage.startswith(("launching_", "capturing_", "analyzing")):
    return "RUNNING"
  return labels.get(stage, "BEGIN")


def status_title() -> str:
  state = read_state()
  return str(state.get("title", "First-Time Signer Setup")) if state else "First-Time Signer Setup"


def status_instruction() -> str:
  state = read_state()
  if state is None:
    return ("Create a parked, three-state first-time enrollment package. The wizard records NRTD, READY, and returned-NRTD " +
            "traffic, detects harness roles by consensus, and saves the result locally without changing ECU or panda state.")
  return str(state.get("instruction", ""))


def status_message() -> str:
  state = read_state()
  if state is None:
    return status_instruction()
  text = f"{state.get('title', 'First-Time Signer Setup')}\n\n{state.get('instruction', '')}"
  if _stale_capture(state):
    text += "\n\nThe capture process stopped unexpectedly. Tap again to restart the full three-state setup."
  if state.get("archive"):
    text += f"\n\nLocal package:\n{state['archive']}"
  return text


def action_prompt() -> tuple[str, str]:
  state = read_state()
  if state is None or state.get("stage") in ("complete", "blocked", "error") or _stale_capture(state):
    return "Begin first-time setup", (
      "Start a new three-state setup? Keep the vehicle parked throughout. The captures contain private vehicle identifiers and raw CAN data."
    )
  stage = str(state.get("stage", ""))
  prompts = {
    "await_nrtd": ("Capture Not Ready To Drive", "Confirm the vehicle is parked in NRTD and openpilot is disengaged, then begin the 60-second capture."),
    "await_ready": ("Capture Ready To Drive", "Confirm the vehicle is Ready To Drive but still parked, with openpilot disengaged, " +
                    "then begin the 60-second capture."),
    "await_return_nrtd": ("Capture returned NRTD", "Confirm the vehicle has returned to NRTD and remains parked, then begin the final 60-second capture."),
  }
  title, prompt = prompts.get(stage, ("Setup is running", status_instruction()))
  if stage in prompts:
    prompt += " Stock camera/FRC assistance will be temporarily isolated; do not drive or move the vehicle."
  return title, prompt


def run_action(duration: int = 60, wait_timeout: int = 180) -> tuple[bool, str]:
  state = read_state()
  if state is None or state.get("stage") in ("complete", "blocked", "error") or _stale_capture(state):
    try:
      begin_setup(replace_existing=_stale_capture(state))
      return True, status_message()
    except (OSError, RuntimeError, ValueError) as exc:
      return False, f"Could not begin setup: {exc}"
  stage = str(state.get("stage", ""))
  capture = _capture_for_stage(stage)
  if capture not in STAGES:
    return False, status_message()
  if setup_running():
    return False, "A setup capture is already running."
  DEFAULT_ROOT.mkdir(parents=True, exist_ok=True)
  state.update(stage=f"launching_{capture}", title=f"Preparing {capture.replace('_', ' ').upper()} capture",
               instruction="Stay parked and keep openpilot disengaged.", pid=None)
  _write_state(DEFAULT_ROOT, state)
  command = [sys.executable, "-m", "openpilot.selfdrive.car.signer_setup", "--capture-stage", capture,
             "--duration", str(duration), "--wait-timeout", str(wait_timeout)]
  try:
    with LOG_FILE.open("ab", buffering=0) as log_file:
      process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT,
                                 close_fds=True, start_new_session=True)
  except OSError as exc:
    state.update(stage=EXPECTED_WAIT_STAGE[capture], title="Could not start capture", instruction=str(exc), error=True)
    _write_state(DEFAULT_ROOT, state)
    return False, f"Could not start capture: {exc}"
  latest = read_state() or state
  if latest.get("stage") == f"launching_{capture}":
    latest["pid"] = process.pid
    _write_state(DEFAULT_ROOT, latest)
  return True, f"Capture started as process {process.pid}. Stay parked in the selected vehicle mode."


def overlay_status() -> dict[str, Any] | None:
  state = read_state()
  if state is None or state.get("stage") in ("complete", "blocked", "error"):
    return None
  return {
    "title": str(state.get("title", "First-Time Signer Setup")),
    "instruction": str(state.get("instruction", "")),
    "progress": int(state.get("progress", 0)),
  }
