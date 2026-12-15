from openpilot.cereal import log
from opendbc.car.structs import car
from opendbc.car.toyota.values import CAR

from openpilot.selfdrive.car.car_events import CarEvents
from openpilot.selfdrive.selfdrived.events import ET


EventName = log.OnroadEvent.EventName
ButtonType = car.CarState.ButtonEvent.Type


def car_events():
  cp = car.CarParams.new_message(brand="toyota", carFingerprint=CAR.TOYOTA_COROLLA_TSS3)
  return CarEvents(cp)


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


def test_unexpected_signed_can_loss_is_critical():
  events = car_events().update(car_state(signerControlActive=True), car_state(signerUnavailable=False),
                               car.CarControl.new_message(enabled=True))

  assert EventName.signerUnavailable in events.names
  assert EventName.signerLost in events.names
  assert events.contains(ET.NO_ENTRY)
  assert events.contains(ET.IMMEDIATE_DISABLE)


def test_unavailability_without_signed_can_intent_only_blocks_entry():
  events = car_events().update(car_state(signerControlActive=False), car_state(signerUnavailable=False),
                               car.CarControl.new_message(enabled=True))

  assert EventName.signerUnavailable in events.names
  assert EventName.signerLost not in events.names
  assert events.contains(ET.NO_ENTRY)
  assert not events.contains(ET.IMMEDIATE_DISABLE)


def test_existing_unavailability_does_not_become_critical_later():
  events = car_events().update(car_state(signerControlActive=True), car_state(signerUnavailable=True),
                               car.CarControl.new_message(enabled=True))

  assert EventName.signerUnavailable in events.names
  assert EventName.signerLost not in events.names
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
    events = car_events().update(car_state(signerControlActive=True, **scenario), car_state(signerUnavailable=False),
                                 car.CarControl.new_message(enabled=True))
    assert EventName.signerUnavailable in events.names
    assert EventName.signerLost not in events.names
    assert not events.contains(ET.IMMEDIATE_DISABLE)
