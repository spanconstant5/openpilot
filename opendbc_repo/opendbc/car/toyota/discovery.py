"""Passive discovery helpers for Toyota networks available on normal bus 0."""

from collections.abc import Iterable

from opendbc.car.can_definitions import CanData


# TSS3's chassis network has a distinctive set of CAN-FD and classic-CAN
# frames. This identifies the Toyota query family only; the exact platform is
# still selected from live ECU firmware, never from this layout alone.
TSS3_NORMAL_BUS_LAYOUT = {
  (0x030, 32),  # EPS_STATUS
  (0x08A, 32),  # CONTROL_REQUEST while the harness relay is closed
  (0x0AA, 8),   # WHEEL_SPEEDS
  (0x101, 8),   # BRAKE_MODULE
  (0x116, 8),   # GAS_PEDAL
}


def tss3_normal_bus_topology(packets: Iterable[Iterable[CanData]]) -> bool:
  observed = {
    (frame.address, len(frame.dat))
    for packet in packets
    for frame in packet
    if frame.src == 0 and frame.address < 0x800
  }
  return TSS3_NORMAL_BUS_LAYOUT <= observed
