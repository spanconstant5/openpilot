"""Passive Toyota-B harness topology reader (ZoomPilot `top`).

Reads the CAN buses openpilot already sees, works out which physical Toyota-B
harness wire each panda bus is carrying, and saves the result to a persistent
file so the mapping can be interpreted later. It answers two questions:

  1. "what is where" - which network (chassis/car-ADAS, camera-ADAS, passthrough)
     is electrically present on panda bus 0 / 1 / 2, mapped back to the physical
     Toyota-B wires (CAN0/CAN1/CAN2, their colours and connectors).
  2. "if/what needs to be changed" - whether the wiring matches a STOCK Toyota-B
     harness or shows the Corolla EPS-tap repin, and where the EPS/signer path
     currently sits relative to where the TSS3 signer expects it.

SAFETY: this tool is strictly PASSIVE. It only subscribes to the `can` stream
that pandad already publishes. It NEVER transmits CAN, opens a diagnostic
session, or writes any ECU. It is safe to run parked or while driving; it reads
nothing the device was not already receiving. (Matches signer_start.py's #1
invariant: no CAN transmission.)

The Toyota marker intelligence (which message IDs mean chassis vs camera) is
imported from signer_start.py so there is a single source of truth; this module
adds only the physical-wire mapping and the repin verdict, and does not modify
the capture engine or topology thresholds.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openpilot.selfdrive.car.signer_start import (
  RECEIPT_BUS_MIN,
  MessageStats,
  analyze_topology,
)

REPORT_SCHEMA = "toyota-b-topology-v1"
DEFAULT_OUTPUT_ROOT = Path("/data/toyota-b-topology")

# comma.ai official "Toyota_B_Harness" diagram. Wire colours, CAN names and the
# connector each pair lands on are read directly from that drawing. Exact pin
# numbers are deliberately NOT transcribed here: the physical repin is pin-level
# and high-stakes, so pins are left to the official diagram and the repin plan
# rather than asserted by a value this tool cannot verify from CAN.
TOYOTA_B_HARNESS: dict[str, Any] = {
  "diagram": "comma.ai Toyota_B_Harness (official); repin target = user's annotated copy",
  "wire_spec": "UL1007 26AWG",
  "connectors": {
    "to_car": {"part": "TE 1376106-1", "pins": "1376109-1", "role": "plugs into the car where the camera was"},
    "to_camera": {"part": "TE 1318386-1", "pins": "1123343-1", "role": "plugs into the forward camera"},
    "to_comma": {"part": "Molex 501646-1800", "pins": "501648-1000", "role": "plugs into the comma device"},
  },
  "can_wires": {
    # panda_bus is the comma harness convention (chassis=0, camera=2); the capture confirms it.
    "CAN0": {"high": "orange", "low": "green", "connector": "to_car", "network": "car-side ADAS / chassis", "panda_bus": 0},
    "CAN1": {"high": "pink", "low": "blue", "connector": "both (passthrough)", "network": "powertrain / body passthrough", "panda_bus": 1},
    "CAN2": {"high": "orange", "low": "green", "connector": "to_camera", "network": "camera-side ADAS", "panda_bus": 2},
  },
  "power": {"IGN": "brown", "GND": "black"},
}

# Corolla TSS3 repin intent, grounded in opendbc/car/toyota/tss3.py on the zoom line:
#   TSS3_CHASSIS_BUS = 0 (default signed CONTROL_REQUEST path, other TSS3 ports)
#   TSS3_SOURCE_BUS  = 2 (Corolla repin: EPS signer + applied control path live here)
# So on a correctly repinned Corolla, EPS/signer traffic moves from bus 0 to bus 2.
COROLLA_REPIN: dict[str, Any] = {
  "reference": "opendbc/car/toyota/tss3.py: TSS3_SOURCE_BUS=2, TSS3_CHASSIS_BUS=0",
  "stock_signer_bus": 0,
  "target_signer_bus": 2,
  # EPS/signer markers whose BUS distinguishes stock (bus 0) from the EPS-tap repin (bus 2).
  # Note: 0x08A alone does NOT discriminate - the camera emits it on bus 2 even stock.
  "eps_signer_markers": {
    0x030: "EPS status",
    0x7A1: "EPS diagnostic request",
    0x7A9: "EPS diagnostic response",
    0x777: "signer transport",
  },
  "control_request": {0x08A: "TSS3 CONTROL_REQUEST (signed control path; on bus 2 even when stock)"},
}

_stop_requested = False


def _request_stop(_signum: int, _frame: Any) -> None:
  global _stop_requested
  _stop_requested = True


def capture_live(duration: float, wait_timeout: float) -> tuple[dict[int, dict[int, MessageStats]], float, int]:
  """Passively drain the `can` stream into a per-bus inventory. No transmission."""
  import openpilot.cereal.messaging as messaging

  inventory: dict[int, dict[int, MessageStats]] = defaultdict(dict)
  frame_count = 0
  capture_start: float | None = None
  can_sock = messaging.sub_sock("can", conflate=False, timeout=1000)
  wait_deadline = time.monotonic() + wait_timeout
  while not _stop_requested:
    now = time.monotonic()
    if capture_start is None and now >= wait_deadline:
      break
    if capture_start is not None and now - capture_start >= duration:
      break
    events = messaging.drain_sock(can_sock, wait_for_one=True)
    if not events:
      continue
    if capture_start is None:
      capture_start = time.monotonic()
    for event in events:
      event_ns = int(event.logMonoTime)
      for message in event.can:
        bus, address, dat = int(message.src), int(message.address), bytes(message.dat)
        inventory[bus].setdefault(address, MessageStats()).add(dat, event_ns)
        frame_count += 1
  seconds = 0.0 if capture_start is None else min(time.monotonic() - capture_start, duration)
  return dict(inventory), seconds, frame_count


def _normalize(inventory: dict[Any, Any], capture_seconds: float) -> dict[int, dict[int, dict[str, Any]]]:
  """Accept a live inventory (MessageStats) or a reloaded one (plain dicts) and return a uniform form."""
  norm: dict[int, dict[int, dict[str, Any]]] = {}
  for bus_key, messages in inventory.items():
    bus = int(bus_key)
    norm[bus] = {}
    for addr_key, stats in messages.items():
      address = int(addr_key, 0) if isinstance(addr_key, str) else int(addr_key)
      norm[bus][address] = stats.as_dict(capture_seconds) if isinstance(stats, MessageStats) else dict(stats)
  return norm


def _wire_for_bus(bus: int) -> tuple[str | None, dict[str, Any] | None]:
  for name, wire in TOYOTA_B_HARNESS["can_wires"].items():
    if wire["panda_bus"] == bus:
      return name, wire
  return None, None


def _buses_carrying(norm: dict[int, dict[int, dict[str, Any]]], address: int) -> list[int]:
  return sorted(bus for bus, messages in norm.items() if bus < RECEIPT_BUS_MIN and address in messages)


def interpret(inventory: dict[Any, Any], capture_seconds: float, frame_count: int) -> dict[str, Any]:
  """Run the shared Toyota topology analysis, then map it onto the physical Toyota-B wiring."""
  topology = analyze_topology(inventory, brand="toyota")
  norm = _normalize(inventory, capture_seconds)

  bus_map: dict[str, Any] = {}
  for bus in sorted(b for b in norm if b < RECEIPT_BUS_MIN):
    wire_name, wire = _wire_for_bus(bus)
    eps_here = {f"0x{a:03X}": n for a, n in COROLLA_REPIN["eps_signer_markers"].items() if a in norm[bus]}
    ctrl_here = {f"0x{a:03X}": n for a, n in COROLLA_REPIN["control_request"].items() if a in norm[bus]}
    bus_map[str(bus)] = {
      "unique_ids": len(norm[bus]),
      "frames": sum(int(m.get("count", 0)) for m in norm[bus].values()),
      "can_fd_observed": any(m.get("can_fd_observed") for m in norm[bus].values()),
      "stock_toyota_b_wire": wire_name,
      "stock_wire": wire,
      "eps_signer_markers_here": eps_here,
      "control_request_here": ctrl_here,
    }

  # The EPS-tap repin is identified by WHERE the EPS/signer markers sit, not by 0x08A.
  eps_buses: dict[str, list[int]] = {
    f"0x{a:03X} ({n})": _buses_carrying(norm, a) for a, n in COROLLA_REPIN["eps_signer_markers"].items()
  }
  eps_bus_votes: dict[int, int] = defaultdict(int)
  for buses in eps_buses.values():
    for bus in buses:
      eps_bus_votes[bus] += 1
  eps_path_bus = max(eps_bus_votes, key=eps_bus_votes.get) if eps_bus_votes else None

  verdict = _verdict(topology, eps_path_bus, eps_bus_votes)

  return {
    "schema": REPORT_SCHEMA,
    "generated_utc": datetime.now(UTC).isoformat(),
    "capture": {"seconds": round(capture_seconds, 2), "frames": frame_count,
                "physical_buses": sorted(b for b in norm if b < RECEIPT_BUS_MIN)},
    "harness_reference": TOYOTA_B_HARNESS,
    "repin_reference": COROLLA_REPIN,
    "shared_topology_analysis": topology,
    "bus_map": bus_map,
    "eps_signer_path": {
      "markers_by_bus": eps_buses,
      "resolved_eps_bus": eps_path_bus,
      "stock_bus": COROLLA_REPIN["stock_signer_bus"],
      "corolla_repin_target_bus": COROLLA_REPIN["target_signer_bus"],
    },
    "verdict": verdict,
  }


def _verdict(topology: dict[str, Any], eps_path_bus: int | None, eps_votes: dict[int, int]) -> dict[str, Any]:
  lines: list[str] = []
  status = topology.get("status")
  needs_change: bool | None = None

  if eps_path_bus is None:
    headline = "inconclusive"
    lines.append("No EPS/signer markers (0x030/0x7A1/0x7A9/0x777) were captured on any physical bus. " +
                 "Capture again with the car in Ready-To-Drive and openpilot disengaged so EPS traffic is present.")
  elif eps_path_bus == COROLLA_REPIN["stock_signer_bus"]:
    headline = "stock Toyota-B wiring (EPS on bus 0)"
    needs_change = True
    lines.append(f"EPS/signer traffic is on bus {eps_path_bus} (CAN0, orange/green, TO CAR side) - the stock Toyota-B location.")
    lines.append(f"For the Corolla TSS3 repin the signer/control path must be on bus {COROLLA_REPIN['target_signer_bus']} " +
                 f"(CAN2, camera side); the repin HAS NOT moved it yet. {COROLLA_REPIN['reference']}.")
  elif eps_path_bus == COROLLA_REPIN["target_signer_bus"]:
    headline = "Corolla EPS-tap repin present (EPS on bus 2)"
    needs_change = False
    lines.append(f"EPS/signer traffic is on bus {eps_path_bus} (CAN2, camera side) - where the Corolla repin and " +
                 "tss3.py TSS3_SOURCE_BUS=2 expect it. The EPS-tap repin appears to be in place.")
    lines.append("Confirm against the physical pin map (official diagram + your repin plan) before relying on it.")
  else:
    headline = f"nonstandard: EPS on bus {eps_path_bus}"
    needs_change = True
    lines.append(f"EPS/signer traffic is on bus {eps_path_bus}, which is neither the stock bus " +
                 f"{COROLLA_REPIN['stock_signer_bus']} nor the Corolla target bus {COROLLA_REPIN['target_signer_bus']}. " +
                 "Physically verify the harness before any routing work.")

  lines.append(f"Shared analyze_topology() status: {status} " +
               f"(observed chassis bus {topology.get('observed_chassis_bus')}, camera bus {topology.get('observed_camera_bus')}). " +
               "Note: an EPS-tap repin can read as 'reversed'/'nonstandard' here because EPS (a chassis marker) " +
               "appears on the camera bus - that is expected for the repin, not an error.")
  return {
    "headline": headline,
    "repin_needed": needs_change,
    "eps_path_bus": eps_path_bus,
    "eps_marker_votes_by_bus": {str(b): v for b, v in sorted(eps_votes.items())},
    "notes": lines,
  }


def render_markdown(report: dict[str, Any]) -> str:
  cap = report["capture"]
  v = report["verdict"]
  out: list[str] = []
  out.append("# Toyota-B harness topology\n")
  out.append(f"- generated: {report['generated_utc']}")
  out.append(f"- capture: {cap['seconds']}s, {cap['frames']} frames, physical buses {cap['physical_buses']}")
  out.append(f"- diagram: {report['harness_reference']['diagram']}\n")
  out.append(f"## Verdict: {v['headline']}\n")
  out.append(f"- repin needed: {v['repin_needed']}")
  out.append(f"- EPS/signer path bus: {v['eps_path_bus']} (stock=0, Corolla target=2)")
  for note in v["notes"]:
    out.append(f"- {note}")
  out.append("\n## What is on each bus\n")
  out.append("| panda bus | stock Toyota-B wire | network | unique IDs | frames | EPS/signer markers here |")
  out.append("|---|---|---|---|---|---|")
  for bus, info in sorted(report["bus_map"].items()):
    wire = info["stock_wire"] or {}
    colours = f"{wire.get('high', '?')}/{wire.get('low', '?')}" if wire else "?"
    eps = ", ".join(info["eps_signer_markers_here"]) or "-"
    out.append(f"| {bus} | {info['stock_toyota_b_wire']} ({colours}) | {wire.get('network', '?')} " +
               f"| {info['unique_ids']} | {info['frames']} | {eps} |")
  out.append("\n## Stock Toyota-B reference (comma official diagram)\n")
  for name, wire in report["harness_reference"]["can_wires"].items():
    out.append(f"- {name}: {wire['high']}(H)/{wire['low']}(L) on panda bus {wire['panda_bus']} " +
               f"- {wire['network']} ({wire['connector']})")
  out.append(f"- IGN={report['harness_reference']['power']['IGN']}, GND={report['harness_reference']['power']['GND']}, " +
             f"wire {report['harness_reference']['wire_spec']}")
  out.append("\nPin-level detail is intentionally not asserted here; use the official diagram and your repin plan for pins.\n")
  return "\n".join(out) + "\n"


def _atomic_write(path: Path, text: str) -> None:
  tmp = path.with_suffix(path.suffix + ".tmp")
  tmp.write_text(text, encoding="utf-8")
  tmp.replace(path)


def save_report(report: dict[str, Any], inventory: dict[Any, Any], capture_seconds: float,
                output_root: Path) -> Path:
  """Persist the interpreted report, the raw per-bus inventory, and a LATEST pointer."""
  output_root.mkdir(parents=True, exist_ok=True)
  stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime())
  run_dir = output_root / f"{stamp}-{os.getpid()}"
  run_dir.mkdir(parents=True, exist_ok=True)

  serial_inventory = {str(bus): {f"0x{addr:X}": stats for addr, stats in msgs.items()}
                      for bus, msgs in _normalize(inventory, capture_seconds).items()}
  _atomic_write(run_dir / "topology.json", json.dumps(report, indent=2, sort_keys=True) + "\n")
  _atomic_write(run_dir / "inventory.json", json.dumps(serial_inventory, indent=2, sort_keys=True) + "\n")
  _atomic_write(run_dir / "topology.md", render_markdown(report))
  _atomic_write(output_root / "LATEST", str(run_dir) + "\n")
  return run_dir


def load_inventory(path: Path) -> dict[int, dict[int, dict[str, Any]]]:
  """Reload a saved inventory.json so a capture can be interpreted offline."""
  raw = json.loads(path.read_text(encoding="utf-8"))
  return {int(bus): {int(addr, 0): stats for addr, stats in msgs.items()} for bus, msgs in raw.items()}


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--duration", type=float, default=60.0, help="passive capture seconds after first CAN frame")
  parser.add_argument("--wait-timeout", type=float, default=180.0, help="seconds to wait for the first CAN frame")
  parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT, help="persistent output directory")
  parser.add_argument("--interpret", type=Path, default=None,
                      help="re-interpret a saved inventory.json instead of capturing live")
  args = parser.parse_args()

  if args.interpret is not None:
    inventory = load_inventory(args.interpret)
    report = interpret(inventory, capture_seconds=0.0, frame_count=sum(len(m) for m in inventory.values()))
    run_dir = save_report(report, inventory, 0.0, args.output_root)
  else:
    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)
    inventory, seconds, frames = capture_live(args.duration, args.wait_timeout)
    if not inventory:
      print("No CAN captured. Is the car on and pandad running?", file=sys.stderr)
      return 1
    report = interpret(inventory, seconds, frames)
    run_dir = save_report(report, inventory, seconds, args.output_root)

  print(render_markdown(report))
  print(f"saved to {run_dir}")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
