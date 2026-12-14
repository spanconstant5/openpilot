import unittest
from types import SimpleNamespace

from opendbc.can import CANPacker
from opendbc.car.toyota.tss3 import PROBE_INTERVAL_NS, SIGNER_TIMEOUT_NS, TSS3_AUX_BUS, SignerTransport


MS = 1_000_000
SIGNER_RELEASE = bytes.fromhex("07c9a80000000000")
SIGNER_TRAILER = {"MSG_CNT_LOWER": 1, "RESET_FLAG": 2, "AUTHENTICATOR": 0x1234567}


def signer_state(responses=(), can_valid=True, request_rejected=False, control_request_rejected=False):
  return SimpleNamespace(
    out=SimpleNamespace(canValid=can_valid, vCruise=70.0),
    tss3_signer_responses=list(responses),
    tss3_stock_control_request=None,
    tss3_signer_request_rejected=request_rejected,
    tss3_control_request_rejected=control_request_rejected,
  )


def signer_response(seq, status=0):
  return {
    "SERVICE_ID": 0xC9,
    "SIGNER_SEQUENCE": seq,
    "STATUS": status,
    "SIGNER_SEQUENCE_INVERTED": seq ^ 0xFF,
    **SIGNER_TRAILER,
  }


def signer_requests(sends):
  return [(data, bus) for address, data, bus in sends if address == 0x777 and data[0] >= 0x80]


class TestToyotaTSS3SignerTransport(unittest.TestCase):
  def setUp(self):
    self.signer = SignerTransport(CANPacker("toyota_tss3_pt_generated"), stock_longitudinal=False)
    self.t = 1_000 * MS

  def step(self, CS=None, enabled=True):
    CS = CS or signer_state()
    sends = self.signer.receive(CS, enabled, self.t)
    sends += self.signer.send(CS, enabled, True, 1.0, True, 0.5, self.t)
    self.t += 10 * MS
    return sends

  def test_probe_misses_keep_health_but_signer_error_revokes_and_recovers(self):
    # Disengaged probes are diagnostic: the EPS is often silent while stock control owns the
    # request path, so missed probes must not demote a signer that already answered.
    CS = signer_state()
    self.signer.probe(CS, 1.0, self.t)
    self.signer.receive(signer_state([signer_response(1)]), False, self.t + 20 * MS)
    self.assertTrue(self.signer.available)

    for angle in (2.0, 3.0, 4.0):
      self.t += 1_000 * MS
      self.signer.probe(CS, angle, self.t)
      self.signer.receive(CS, False, self.t + SIGNER_TIMEOUT_NS + 1)
      self.assertTrue(self.signer.available)

    # an explicit signer error is evidence of a failure
    self.t += 1_000 * MS
    self.signer.probe(CS, 5.0, self.t)
    self.signer.receive(signer_state([signer_response(5, status=1)]), False, self.t + 20 * MS)
    self.assertFalse(self.signer.available)

    self.t += 1_000 * MS
    self.signer.probe(CS, 6.0, self.t)
    self.signer.receive(signer_state([signer_response(6)]), False, self.t + 20 * MS)
    self.assertTrue(self.signer.available)

  def test_probe_if_due_cadence_and_single_in_flight(self):
    CS = signer_state()
    self.assertTrue(signer_requests(self.signer.probe_if_due(CS, 1.0, self.t)))
    self.assertEqual(self.signer.probe_if_due(CS, 1.0, self.t + 50 * MS), [])
    self.signer.receive(signer_state([signer_response(1)]), False, self.t + 60 * MS)
    self.assertEqual(self.signer.probe_if_due(CS, 1.0, self.t + 150 * MS), [])
    self.assertTrue(signer_requests(self.signer.probe_if_due(CS, 1.0, self.t + PROBE_INTERVAL_NS)))

  def test_driver_disengagement_keeps_confirmed_availability(self):
    self.step()
    self.step(signer_state([signer_response(1)]))
    self.assertTrue(self.signer.active and self.signer.available)

    sends = self.step(signer_state(control_request_rejected=True), enabled=False)
    self.assertIn((0x777, SIGNER_RELEASE, TSS3_AUX_BUS), sends)
    self.assertFalse(self.signer.active)
    self.assertTrue(self.signer.available)

  def test_invalid_can_clears_probe_health(self):
    self.signer.probe(signer_state(), 1.0, self.t)
    self.signer.receive(signer_state([signer_response(1)]), False, self.t + 20 * MS)
    self.assertTrue(self.signer.available)
    self.signer.receive(signer_state(can_valid=False), False, self.t + 30 * MS)
    self.assertFalse(self.signer.available)
    self.assertEqual(self.signer.probe_misses, 0)


if __name__ == "__main__":
  unittest.main()
