"""TSS3 signer transport tests, ported from the sunnypilot (`sun`) TSS3 branch."""
import unittest
from types import SimpleNamespace

from opendbc.can import CANPacker, CANParser
from opendbc.car import structs
from opendbc.car.toyota.tss3 import PROBE_INTERVAL_NS, SIGNER_MAX_PENDING, SIGNER_TIMEOUT_NS, TSS3_AUX_BUS, TSS3_CHASSIS_BUS, \
                                    TSS3_SOURCE_BUS, SignerTransport

TSS3_PT_DBC = "toyota_tss3_pt_generated"
MS = 1_000_000

# One frame of each message openpilot reads on TSS3, captured on a Camry Hybrid 2026 with stock ACC engaged
TSS3_MSGS = {
  0x025: bytes.fromhex("000100005000007e0000000000000000000000000000000000000000bb6fee54"),
  0x030: bytes.fromhex("000000ffc400201b00ffc0ff9e00003f22000000ff9e007000000000b96152f6"),
  0x081: bytes.fromhex("00000018fd8a3f670000000400000000002800490049100c00491fbcb0598655"),
  0x08A: bytes.fromhex("0000000880002d47fe462afe467fff007fffff35c000100064003c005db7797f"),
  0x0AA: bytes.fromhex("1a6f1a6f1a6f1a6f"),
  0x0FE: bytes.fromhex("567d393f0000c36200000000000000002640000000ff000000000000d54aaf10"),
  0x101: bytes.fromhex("800000010000008b"),
  0x116: bytes.fromhex("000000007b4b235a"),
  0x127: bytes.fromhex("00100000003e8d0b"),
  0x251: bytes.fromhex("c01015908030a080"),
  0x27C: bytes.fromhex("91db10c040004000"),
  0x2E5: bytes.fromhex("0000154000000000"),
  0x3B7: bytes.fromhex("0000000020000008"),
  0x3F6: bytes.fromhex("81ea6e0480ba4808"),
  0x412: bytes.fromhex("140c404401ee9307"),
  0x51E: bytes.fromhex("80006e0000000000"),
  0x5AE: bytes.fromhex("240000370b080800000000001003800c19df8a40001000000000000000000000"),
  0x610: bytes.fromhex("00001d4ed0fffc00"),
  0x614: bytes.fromhex("00004a3000003303"),
  0x620: bytes.fromhex("000000008000001a"),
  0x622: bytes.fromhex("0000000000730000"),
}
TSS3_FRC_MSGS = {0x08A, 0x251, 0x27C, 0x3F6, 0x412, 0x5AE}  # from the FRC on TSS3_SOURCE_BUS

SIGNER_ARM, SIGNER_RELEASE = bytes.fromhex("07c9a80100000000"), bytes.fromhex("07c9a80000000000")
SIGNER_TRAILER = {"MSG_CNT_LOWER": 1, "RESET_FLAG": 2, "AUTHENTICATOR": 0x1234567}


def tss3_bus(address):
  return TSS3_SOURCE_BUS if address in TSS3_FRC_MSGS else TSS3_CHASSIS_BUS


def tss3_fingerprint():
  fp = {i: {} for i in range(8)}
  for address, data in TSS3_MSGS.items():
    fp[tss3_bus(address)][address] = len(data)
  return fp


def tss3_control(angle=0.0, active=True, accel=0.0, long_active=False, enabled=True, cancel=False, steer_alert=False):
  cc = structs.CarControl()
  cc.enabled = enabled
  cc.latActive = enabled and active
  cc.longActive = enabled and long_active
  cc.cruiseControl.cancel = cancel
  cc.actuators.steeringAngleDeg = angle
  cc.actuators.accel = accel
  cc.hudControl.leftLaneVisible = cc.hudControl.rightLaneVisible = True
  if steer_alert:
    cc.hudControl.visualAlert = structs.CarControl.HUDControl.VisualAlert.steerRequired
  return cc.as_reader()


def signer_state(responses=(), stock=None, can_valid=True, request_rejected=False, control_request_rejected=False):
  return SimpleNamespace(out=SimpleNamespace(canValid=can_valid, vCruise=70.0), tss3_signer_responses=list(responses),
                         tss3_stock_control_request=stock, tss3_signer_request_rejected=request_rejected,
                         tss3_control_request_rejected=control_request_rejected)


def signer_response(seq, status=0):
  return {"SERVICE_ID": 0xC9, "SIGNER_SEQUENCE": seq, "STATUS": status, "SIGNER_SEQUENCE_INVERTED": seq ^ 0xFF, **SIGNER_TRAILER}


def signer_requests(sends):
  return [(dat, bus) for addr, dat, bus in sends if addr == 0x777 and dat[0] >= 0x80]


def published_requests(sends):
  return [dat for addr, dat, _ in sends if addr == 0x08A]



class TestToyotaTSS3SignerTransport(unittest.TestCase):
  def setUp(self):
    self.packer = CANPacker(TSS3_PT_DBC)
    self.signer = SignerTransport(self.packer, stock_longitudinal=False)
    self.t = 1_000 * MS

  def step(self, CS=None, enabled=True, angle=1.0, accel=0.5):
    CS = CS or signer_state()
    sends = self.signer.receive(CS, enabled, self.t)
    sends += self.signer.send(CS, enabled, True, angle, True, accel, self.t)
    self.t += 10 * MS
    return sends

  def test_disengaged_probe_misses_do_not_revoke_proven_health(self):
    # A good probe marks the signer available.
    CS = signer_state()
    self.assertFalse(self.signer.available)
    self.signer.probe(CS, 1.0, self.t)
    self.signer.receive(signer_state([signer_response(1)]), False, self.t + 20 * MS)
    self.assertTrue(self.signer.available)

    # Missing disengaged probes are common while stock control owns the path. They must not
    # revoke health established by real signed control, even after many probe intervals.
    for i in range(10):
      self.t += 1_000 * MS
      self.signer.probe(CS, 2.0 + i, self.t)
      self.signer.receive(CS, False, self.t + SIGNER_TIMEOUT_NS + 1)
      self.assertTrue(self.signer.available)

    # A good probe brings it back and clears the miss count.
    self.t += 1_000 * MS
    self.signer.probe(CS, 4.0, self.t)
    self.signer.receive(signer_state([signer_response(self.signer.probe_sequence)]), False, self.t + 20 * MS)
    self.assertTrue(self.signer.available)

  def test_startup_remains_unavailable_without_a_response(self):
    CS = signer_state()
    for _ in range(3):
      self.signer.probe(CS, 1.0, self.t)
      self.signer.receive(CS, False, self.t + SIGNER_TIMEOUT_NS + 1)
      self.t += PROBE_INTERVAL_NS
    self.assertFalse(self.signer.available)

  def test_invalid_can_and_active_timeout_revoke_health(self):
    self.step()
    self.step(signer_state([signer_response(1)]))
    self.assertTrue(self.signer.available)

    self.signer.receive(signer_state(can_valid=False), False, self.t)
    self.assertFalse(self.signer.available)

    self.signer = SignerTransport(self.packer, stock_longitudinal=False)
    self.step()
    self.step(signer_state([signer_response(1)]))
    self.assertTrue(self.signer.available)
    self.signer.receive(signer_state(), True, self.t + SIGNER_TIMEOUT_NS + 1)
    self.assertFalse(self.signer.available)

  def test_probe_if_due_cadence(self):
    CS = signer_state()
    # Probes immediately on the first disengaged frame so availability is confirmed fast.
    self.assertTrue(signer_requests(self.signer.probe_if_due(CS, 1.0, self.t)))
    # Not again while that probe is still in flight.
    self.assertEqual(self.signer.probe_if_due(CS, 1.0, self.t + 50 * MS), [])
    self.signer.receive(signer_state([signer_response(1)]), False, self.t + 60 * MS)
    # Not again until the probe interval elapses, then it is due.
    self.assertEqual(self.signer.probe_if_due(CS, 1.0, self.t + 150 * MS), [])
    self.assertTrue(signer_requests(self.signer.probe_if_due(CS, 1.0, self.t + PROBE_INTERVAL_NS)))

  def test_immediate_probe_bypasses_cadence(self):
    CS = signer_state()
    self.assertTrue(signer_requests(self.signer.probe_if_due(CS, 1.0, self.t)))
    self.signer.receive(signer_state([signer_response(1)]), False, self.t + 20 * MS)
    self.signer.request_immediate_probe()
    self.assertTrue(signer_requests(self.signer.probe_if_due(CS, 1.0, self.t + 30 * MS)))

  def test_probe_result_is_not_published_on_engagement(self):
    self.signer.probe(signer_state(), 1.0, self.t)
    self.signer.receive(signer_state([signer_response(1)]), False, self.t + 20 * MS)
    self.t += 1_000 * MS
    self.signer.probe(signer_state(), 1.0, self.t)
    self.t += 20 * MS
    sends = self.step(signer_state([signer_response(2)]))
    self.assertEqual(published_requests(sends), [])
    self.assertFalse(self.signer.active)
    sends = self.step(signer_state([signer_response(3)]))
    self.assertEqual(len(published_requests(sends)), 1)
    self.assertTrue(self.signer.available)

  def test_request_fragments_and_signed_publication(self):
    sends = self.step()
    fragments = signer_requests(sends)
    self.assertEqual([dat[0] for dat, _ in fragments], [0x81, 0x90, 0xA1, 0xB0])
    self.assertTrue(all(bus == TSS3_CHASSIS_BUS for _, bus in fragments))
    application = b"".join(dat[1:] for dat, _ in fragments)

    sends = self.step(signer_state([signer_response(1)]))
    self.assertEqual(sends[0], (0x777, SIGNER_ARM, TSS3_AUX_BUS))
    frame = published_requests(sends)[0]
    self.assertEqual(frame[:28], application)
    parser = CANParser(TSS3_PT_DBC, [("CONTROL_REQUEST", float("nan"))], TSS3_CHASSIS_BUS)
    parser.update([(0, [(0x08A, frame, TSS3_CHASSIS_BUS)])])
    self.assertEqual({s: parser.vl["CONTROL_REQUEST"][s] for s in SIGNER_TRAILER}, SIGNER_TRAILER)
    self.assertEqual(parser.vl["CONTROL_REQUEST"]["LATERAL_REQUEST_ID"], 11)
    self.assertAlmostEqual(parser.vl["CONTROL_REQUEST"]["LONGITUDINAL_REQUEST_ACCEL_UPPER"], 0.5)

  def test_configurable_signer_bus_does_not_move_publication(self):
    self.signer = SignerTransport(self.packer, stock_longitudinal=False, signer_bus=TSS3_SOURCE_BUS)
    fragments = signer_requests(self.step())
    self.assertTrue(fragments and all(bus == TSS3_SOURCE_BUS for _, bus in fragments))

    sends = self.step(signer_state([signer_response(1)]))
    self.assertEqual([bus for address, _, bus in sends if address == 0x08A], [TSS3_CHASSIS_BUS])

  def test_configurable_publication_bus_does_not_move_signer(self):
    self.signer = SignerTransport(self.packer, stock_longitudinal=False, publication_bus=TSS3_SOURCE_BUS)
    fragments = signer_requests(self.step())
    self.assertTrue(fragments and all(bus == TSS3_CHASSIS_BUS for _, bus in fragments))

    sends = self.step(signer_state([signer_response(1)]))
    self.assertEqual([bus for address, _, bus in sends if address == 0x08A], [TSS3_SOURCE_BUS])

  def test_stock_longitudinal_only_replaces_lateral_fields_and_sequence(self):
    stock_frame = TSS3_MSGS[0x08A]
    parser = CANParser(TSS3_PT_DBC, [("CONTROL_REQUEST", float("nan"))], TSS3_SOURCE_BUS)
    parser.update([(0, [(0x08A, stock_frame, TSS3_SOURCE_BUS)])])
    self.signer = SignerTransport(self.packer, stock_longitudinal=True)
    stock = signer_state(stock=dict(parser.vl["CONTROL_REQUEST"]))
    application = b"".join(dat[1:] for dat, _ in signer_requests(self.step(stock)))
    for i, (ours, theirs) in enumerate(zip(application, stock_frame[:28], strict=True)):
      mask = {18: 0, 19: 0, 24: 0, 25: 0, 21: 0xC0, 26: 0xC0}.get(i, 0xFF)  # as panda checks it
      self.assertEqual(ours & mask, theirs & mask, i)

  def test_pipeline_publishes_in_order_at_100hz(self):
    for _ in range(SIGNER_MAX_PENDING + 2):
      self.step()
    self.assertEqual(len(self.signer.pending), SIGNER_MAX_PENDING)

    sequences = []
    for seq in range(1, 9):
      frames = published_requests(self.step(signer_state([signer_response(seq)])))
      self.assertEqual(len(frames), 1)
      sequences.append(frames[0][26] & 0x3F)
    self.assertEqual(sequences, list(range(8)))

  def test_lost_response_drops_earlier_requests_and_keeps_request_timing(self):
    self.step()
    self.step()
    # response for the second request, the first was lost
    self.assertEqual(published_requests(self.step(signer_state([signer_response(2)])))[0][26] & 0x3F, 1)
    self.assertNotIn(1, self.signer.pending)

    self.step(signer_state([signer_response(3)]))
    # request 4 was lost, request 5 is two steps after the last published and waits 20 ms
    self.assertEqual(published_requests(self.step(signer_state([signer_response(5)]))), [])

  def test_signer_error_and_invalid_responses_are_skipped(self):
    self.step()
    bad = dict(signer_response(1), SIGNER_SEQUENCE_INVERTED=0)
    self.assertEqual(published_requests(self.step(signer_state([bad, signer_response(99)]))), [])
    assert 1 in self.signer.pending
    self.step(signer_state([signer_response(1, status=5)]))
    self.assertNotIn(1, self.signer.pending)

  def test_release_on_disable_invalid_can_and_timeout(self):
    for release in ({"enabled": False}, {"CS": signer_state(can_valid=False)}):
      with self.subTest(**{k: str(v) for k, v in release.items()}):
        self.setUp()
        self.step()
        self.step(signer_state([signer_response(1)]))
        sends = self.step(**release)
        assert (0x777, SIGNER_RELEASE, TSS3_AUX_BUS) in sends
        self.assertEqual((self.signer.active, len(self.signer.pending)), (False, 0))

    self.setUp()
    self.step()
    self.step(signer_state([signer_response(1)]))
    self.assertTrue(self.signer.available)
    for _ in range(SIGNER_TIMEOUT_NS // (10 * MS) + 1):
      sends = self.step()
    assert (0x777, SIGNER_RELEASE, TSS3_AUX_BUS) in sends
    self.assertFalse(self.signer.available)

  def test_rejected_publication_releases_and_rearms(self):
    self.step()
    self.step()
    self.step(signer_state([signer_response(1)]))
    sends = self.step(signer_state([signer_response(2)], control_request_rejected=True))
    self.assertEqual([dat for addr, dat, _ in sends if addr == 0x777 and dat[0] == 0x07], [SIGNER_RELEASE])
    self.step()
    assert (0x777, SIGNER_ARM, TSS3_AUX_BUS) in self.step(signer_state([signer_response(4)]))

  def test_rejected_publication_during_driver_disengagement_keeps_signer_available(self):
    self.step()
    self.step(signer_state([signer_response(1)]))
    self.assertTrue(self.signer.active and self.signer.available)

    sends = self.step(signer_state(control_request_rejected=True), enabled=False)

    self.assertIn((0x777, SIGNER_RELEASE, TSS3_AUX_BUS), sends)
    self.assertFalse(self.signer.active)
    self.assertTrue(self.signer.available)

  def test_angle_reference_reset(self):
    self.assertTrue(self.signer.angle_reference_reset(self.t))
    self.step()
    self.assertFalse(self.signer.angle_reference_reset(self.t))
    self.step(signer_state(request_rejected=True))
    self.assertTrue(self.signer.angle_reference_reset(self.t))
    self.assertFalse(self.signer.angle_reference_reset(self.t))
    self.assertTrue(self.signer.angle_reference_reset(self.t + 200 * MS))
