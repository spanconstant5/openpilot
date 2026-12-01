from unittest.mock import patch

from opendbc.car.can_definitions import CanData
from opendbc.car.car_helpers import fingerprint
from opendbc.car.toyota.discovery import TSS3_NORMAL_BUS_LAYOUT, tss3_normal_bus_topology
from opendbc.car.toyota.values import CAR
from opendbc.car.vin import VIN_UNKNOWN


def frames(bus=0):
  return [CanData(address, bytes(length), bus) for address, length in TSS3_NORMAL_BUS_LAYOUT]


def test_tss3_layout_requires_every_normal_bus_frame():
  captured = frames()
  assert tss3_normal_bus_topology([captured])
  for index, frame in enumerate(captured):
    others = captured[:index] + captured[index + 1:]
    assert not tss3_normal_bus_topology([others])
    assert not tss3_normal_bus_topology([[*others, CanData(frame.address, frame.dat, 2)]])
    assert not tss3_normal_bus_topology([[*others, CanData(frame.address, frame.dat, 128)]])
    assert not tss3_normal_bus_topology([[*others, CanData(frame.address, frame.dat[:-1], 0)]])


def test_tss3_layout_uses_direct_toyota_bus0_fw_query():
  switches = []

  def collect_normal_bus(recv, *_args, **_kwargs):
    recv()
    return None

  with patch('opendbc.car.car_helpers.normal_bus_query_brand', side_effect=collect_normal_bus), \
       patch('opendbc.car.car_helpers.get_vin', return_value=(-1, -1, VIN_UNKNOWN)) as vin, \
       patch('opendbc.car.car_helpers.get_fw_versions', return_value=[]) as query, \
       patch('opendbc.car.car_helpers.get_present_ecus') as generic_ecus, \
       patch('opendbc.car.car_helpers.get_fw_versions_ordered') as generic_query, \
       patch('opendbc.car.car_helpers.match_fw_to_car', return_value=(True, {CAR.TOYOTA_COROLLA_TSS3})), \
       patch('opendbc.car.car_helpers.can_fingerprint', return_value=(None, {})):
    actual = fingerprint(lambda wait_for_one=False: [frames()], lambda rows: None, switches.append, None)

  assert actual[0] == CAR.TOYOTA_COROLLA_TSS3
  assert switches == [False, False]
  assert vin.call_args.args[2] == (0,)
  assert query.call_args.kwargs == {'query_brand': 'toyota', 'normal_bus_only': True}
  generic_ecus.assert_not_called()
  generic_query.assert_not_called()
