"""Signer availability events (ported from the sunnypilot `sun` TSS3 branch)."""
from iqpilot.cereal import car, log
from iqdbc.car.toyota.values import CAR

from iqpilot.selfdrive.car.car_specific import CarSpecificEvents
from iqpilot.selfdrive.selfdrived.events import ET


EventName = log.OnroadEvent.EventName
ButtonType = car.CarState.ButtonEvent.Type


def car_events():
  cp = car.CarParams.new_message(brand="toyota", carFingerprint=CAR.TOYOTA_COROLLA_TSS3, pcmCruise=True)
  return CarSpecificEvents(cp)


def car_state(**kwargs):
  state = car.CarState.new_message(
    canValid=True,
    gearShifter="drive",
    cruiseState={"available": True, "enabled": True},
    signerUnavailable=True,
  )
  for field, value in kwargs.items():
    setattr(state, field, value)
  return state


def update(CS, CS_prev):
  return car_events().update(CS, CS_prev, car.CarControl.new_message(enabled=True))


def test_unexpected_signed_can_loss_is_critical():
  events = update(car_state(signerControlActive=True), car_state(signerUnavailable=False))
  assert events.has(EventName.signerUnavailable)
  assert events.has(EventName.signerLost)
  assert events.contains(ET.NO_ENTRY)
  assert events.contains(ET.IMMEDIATE_DISABLE)


def test_unavailability_without_signed_can_intent_only_blocks_entry():
  events = update(car_state(signerControlActive=False), car_state(signerUnavailable=False))
  assert events.has(EventName.signerUnavailable)
  assert not events.has(EventName.signerLost)
  assert events.contains(ET.NO_ENTRY)
  assert not events.contains(ET.IMMEDIATE_DISABLE)


def test_existing_unavailability_does_not_become_critical_later():
  events = update(car_state(signerControlActive=True), car_state(signerUnavailable=True))
  assert events.has(EventName.signerUnavailable)
  assert not events.has(EventName.signerLost)
  assert not events.contains(ET.IMMEDIATE_DISABLE)


def test_intentional_disengagement_does_not_raise_critical_signer_alert():
  scenarios = (
    {"brakePressed": True},
    {"steeringDisengage": True},
    {"steeringPressed": True},
    {"cruiseState": {"available": True, "enabled": False}},
    {"buttonEvents": [{"type": ButtonType.cancel, "pressed": True}]},
  )
  for scenario in scenarios:
    events = update(car_state(signerControlActive=True, **scenario), car_state(signerUnavailable=False))
    assert events.has(EventName.signerUnavailable)
    assert not events.has(EventName.signerLost)
    assert not events.contains(ET.IMMEDIATE_DISABLE)
