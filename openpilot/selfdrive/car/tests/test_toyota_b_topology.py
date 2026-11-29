from pathlib import Path

from openpilot.selfdrive.car.toyota_b_topology import (
  COROLLA_REPIN,
  TOYOTA_B_HARNESS,
  interpret,
  load_inventory,
  render_markdown,
  save_report,
)


def _msgs(*addresses: int, count: int = 60) -> dict[int, dict[str, int]]:
  return {addr: {"count": count} for addr in addresses}


# stock Toyota-B: chassis/EPS traffic on bus 0, camera/ADAS on bus 2
STOCK = {
  0: _msgs(0x030, 0x0AA, 0x101, 0x116),  # EPS status + wheel speeds + brake + gas
  2: _msgs(0x2E4, 0x180, 0x191),         # LKA + radar + LTA
}

# Corolla EPS-tap repin: EPS/signer markers moved onto the camera-side bus 2
REPINNED = {
  0: _msgs(0x0AA, 0x101),                              # residual chassis traffic
  2: _msgs(0x2E4, 0x180, 0x030, 0x7A1, 0x7A9, 0x777),  # camera + EPS/signer tapped here
}

# no EPS/signer markers anywhere -> cannot tell
NO_EPS = {
  0: _msgs(0x0AA),
  2: _msgs(0x2E4),
}


def test_stock_wiring_needs_repin() -> None:
  report = interpret(STOCK, capture_seconds=10.0, frame_count=420)
  v = report["verdict"]
  assert v["eps_path_bus"] == COROLLA_REPIN["stock_signer_bus"] == 0
  assert v["repin_needed"] is True
  assert "stock" in v["headline"].lower()
  # bus 0 maps to CAN0 (orange/green, car side) per the official diagram
  assert report["bus_map"]["0"]["stock_toyota_b_wire"] == "CAN0"
  assert report["bus_map"]["2"]["stock_toyota_b_wire"] == "CAN2"


def test_eps_tap_repin_detected() -> None:
  report = interpret(REPINNED, capture_seconds=10.0, frame_count=480)
  v = report["verdict"]
  assert v["eps_path_bus"] == COROLLA_REPIN["target_signer_bus"] == 2
  assert v["repin_needed"] is False
  assert "repin" in v["headline"].lower()
  # EPS markers are reported on bus 2, not bus 0
  assert report["eps_signer_path"]["resolved_eps_bus"] == 2


def test_no_eps_markers_is_inconclusive() -> None:
  report = interpret(NO_EPS, capture_seconds=10.0, frame_count=120)
  v = report["verdict"]
  assert v["eps_path_bus"] is None
  assert v["repin_needed"] is None
  assert v["headline"] == "inconclusive"


def test_control_request_alone_does_not_prove_repin() -> None:
  # 0x08A on bus 2 with NO EPS markers must NOT read as a completed repin
  inventory = {0: _msgs(0x0AA, 0x101), 2: _msgs(0x2E4, 0x08A)}
  report = interpret(inventory, capture_seconds=10.0, frame_count=240)
  assert report["verdict"]["eps_path_bus"] is None
  assert report["verdict"]["repin_needed"] is None


def test_save_and_offline_reinterpret_roundtrip(tmp_path: Path) -> None:
  report = interpret(REPINNED, capture_seconds=10.0, frame_count=480)
  run_dir = save_report(report, REPINNED, 10.0, tmp_path)
  assert (run_dir / "topology.json").exists()
  assert (run_dir / "topology.md").exists()
  assert (tmp_path / "LATEST").read_text().strip() == str(run_dir)

  reloaded = load_inventory(run_dir / "inventory.json")
  again = interpret(reloaded, capture_seconds=0.0, frame_count=0)
  assert again["verdict"]["headline"] == report["verdict"]["headline"]
  assert again["verdict"]["eps_path_bus"] == 2


def test_markdown_renders_reference_table() -> None:
  md = render_markdown(interpret(STOCK, capture_seconds=10.0, frame_count=420))
  assert "Toyota-B harness topology" in md
  assert "CAN0" in md and "CAN2" in md
  assert TOYOTA_B_HARNESS["can_wires"]["CAN0"]["high"] in md  # "orange"
