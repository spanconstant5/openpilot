from types import SimpleNamespace

from openpilot.cereal import custom, log
from opendbc.car.structs import car
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.selfdrived.alertmanager import AlertManager
from openpilot.selfdrive.selfdrived.events import ET, EVENT_NAME, Events
from openpilot.selfdrive.selfdrived.selfdrived import PARK_MUTED_ALERTS, SelfdriveD
from openpilot.selfdrive.selfdrived.state import StateMachine
from openpilot.sunnypilot.mads.state import StateMachine as MadsStateMachine
from openpilot.sunnypilot.selfdrive.selfdrived.events import EventsSP

AudibleAlert = log.SelfdriveState.AudibleAlert
EventName = log.OnroadEvent.EventName
GearShifter = car.CarState.GearShifter
MadsState = custom.ModularAssistiveDrivingSystem.ModularAssistiveDrivingSystemState


class TestParkMutedAlerts(OpenpilotTestCase):
  def _car_off(self, event, gear):
    """One selfdrived cycle with MADS paused, as it is when the car is turned off in Park."""
    sd = SimpleNamespace(CP=car.CarParams.new_message(), sm=SimpleNamespace(frame=1000), is_metric=False, personality=0,
                         enabled=False, events=Events(), events_sp=EventsSP(), state_machine=StateMachine(), AM=AlertManager())
    mads = MadsStateMachine(SimpleNamespace(selfdrive=sd))
    mads.state = MadsState.paused

    sd.events.add(event)
    sd.state_machine.update(sd.events)
    mads.update()
    SelfdriveD.update_alerts(sd, car.CarState.new_message(gearShifter=gear))
    return sd.AM.current_alert, mads.state

  def test_names_exist(self):
    names = {f"{name}/{ET.IMMEDIATE_DISABLE}" for name in EVENT_NAME.values()}
    assert PARK_MUTED_ALERTS <= names

  def test_silent_in_park_but_still_disengages(self):
    for event in (EventName.canError, EventName.canBusMissing, EventName.vehicleSensorsInvalid):
      alert, mads_state = self._car_off(event, GearShifter.park)
      assert alert.audible_alert == AudibleAlert.none, event
      assert mads_state == MadsState.disabled, event

  def test_still_alarms_out_of_park(self):
    for gear in (GearShifter.drive, GearShifter.reverse, GearShifter.neutral, GearShifter.unknown):
      for event in (EventName.canError, EventName.canBusMissing, EventName.vehicleSensorsInvalid):
        alert, mads_state = self._car_off(event, gear)
        assert alert.audible_alert == AudibleAlert.warningImmediateSystem, (event, gear)
        assert mads_state == MadsState.disabled, (event, gear)

  def test_other_alarms_still_sound_in_park(self):
    alert, _ = self._car_off(EventName.controlsMismatch, GearShifter.park)
    assert alert.audible_alert == AudibleAlert.warningImmediateSystem
