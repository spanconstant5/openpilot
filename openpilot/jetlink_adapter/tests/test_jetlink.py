import json
import os
import uuid
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from jetlink.openpilot.testing import check_adapter, check_fallback, check_seam

from openpilot import jetlink_adapter
from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.system.manager import process as process_mod
from openpilot.system.manager.process import RestartingPythonProcess
from openpilot.selfdrive.ui import jetlink_models as jm
from openpilot.selfdrive.ui.ui_state import ui_state

HOOKS = ('should_run', 'status', 'reason', 'prepare', 'handed_over', 'state', 'shutdown_step', 'swap_events')


@pytest.fixture(autouse=True)
def own_params(monkeypatch):
  # link_on() reads the setting as a file: never the machine's own params
  monkeypatch.setenv('OPENPILOT_PREFIX', f'jetlinktest_{uuid.uuid4().hex[:8]}')


def test_adapter():
  assert check_adapter(jetlink_adapter, heavy=('openpilot.common.params', 'openpilot.common.swaglog', 'openpilot.cereal')) == []


def test_modeld_seam():
  assert check_seam(os.path.join(BASEDIR, 'openpilot/selfdrive/modeld/modeld.py')) == []


def test_fallback():
  assert check_fallback(jetlink_adapter._Off('jetlink is missing'), HOOKS, link_on=jetlink_adapter.link_on) == []


def test_keys_are_declared_params():
  params = Params()
  for key in jetlink_adapter.KEYS:
    if key is not None:
      params.check_key(key)   # raises for a param params_keys.h does not declare
  params.check_key('JetlinkModelList')
  params.check_key('Offroad_JetlinkUnavailable')


def test_offroad_alert_declared():
  with open(os.path.join(BASEDIR, 'openpilot/selfdrive/selfdrived/alerts_offroad.json')) as f:
    assert '%1' in json.load(f)['Offroad_JetlinkUnavailable']['text']


def test_owner_is_registered_and_optional():
  from openpilot.system.manager.process_config import managed_processes
  assert isinstance(managed_processes[jetlink_adapter.OWNER], RestartingPythonProcess)
  with open(os.path.join(BASEDIR, 'openpilot/selfdrive/selfdrived/selfdrived.py')) as f:
    assert '- {jetlink_adapter.OWNER}' in f.read()


def test_link_off_by_default():
  assert not jetlink_adapter.link_on()
  assert jetlink_adapter.should_run(False, Params(), None) is False


class TestRestartingProcess:
  def make(self):
    proc = RestartingPythonProcess('jetlinkd', 'openpilot.jetlink_adapter', lambda *a: True)
    proc.t = 100.0
    proc.now = lambda: proc.t
    return proc

  def test_restarts_and_backs_off_early_deaths(self):
    proc = self.make()
    started = []
    def fake_start(p):
      started.append(p.t)
      p.proc = Mock(exitcode=None)
    def fake_stop(p, *a, **k):
      p.proc = None
    with patch.object(process_mod.PythonProcess, 'start', fake_start), patch.object(RestartingPythonProcess, 'stop', fake_stop):
      proc.start()
      assert started == [100.0]
      proc.proc.exitcode = 1        # died within QUICK_DEATH
      proc.t = 105.0
      proc.start()
      assert started == [100.0] and proc.backoff == proc.BACKOFF
      proc.t = 105.0 + proc.BACKOFF
      proc.start()
      assert started == [100.0, 115.0]
      proc.proc.exitcode = 1        # lived long enough: restarted at once, backoff reset
      proc.t = 200.0
      proc.start()
      assert started[-1] == 200.0 and proc.backoff == 0.0


class FakeParams:
  def __init__(self):
    self.d = {}
  def get(self, key, return_default=False):
    return self.d.get(key, 0 if return_default and key == 'JetlinkLink' else None)
  def put(self, key, value):
    self.d[key] = value
  def remove(self, key):
    self.d.pop(key, None)


class TestModelPick:
  @pytest.fixture(autouse=True)
  def ui(self):
    self.jm = jm
    self.params = FakeParams()
    status = SimpleNamespace(enabled=False, reason=None, progress=None, active=False, present=False, transport='USB',
                             model=None, default_model='Springbock')
    with patch.object(ui_state, 'params', self.params), patch.object(ui_state, 'jetlink', status, create=True):
      yield

  def test_default_label_and_pick(self):
    assert self.jm.picked_label() == 'default (Springbock)'
    self.jm.pick('a' * 40, 'Big One')
    assert self.params.d['JetlinkBigModel'] == {'ref': 'a' * 40, 'displayName': 'Big One'}
    assert self.jm.picked_label() == 'Big One'
    self.jm.pick(None, None)
    assert 'JetlinkBigModel' not in self.params.d

  def test_refresh_stores_list_and_keeps_it_on_failure(self):
    catalog = {'bundles': [{'ref': 'b' * 40, 'display_name': 'Model B'}, {'ref': 'c' * 40, 'display_name': 'Model C'}]}
    refresher = self.jm.ListRefresher()
    with patch.object(jetlink_adapter, 'big_catalog', return_value=catalog):
      refresher._run()
    assert refresher.state == 'updated'
    assert [m['name'] for m in self.jm.model_list()] == ['Model B', 'Model C']
    with patch.object(jetlink_adapter, 'big_catalog', return_value=None):
      refresher._run()
    assert refresher.state == 'failed' and len(self.jm.model_list()) == 2

  def test_stale_pick_carries_over_to_listed_ref(self):
    self.jm.pick('d' * 40, 'Old')
    catalog = {'bundles': [{'ref': 'e' * 40, 'display_name': 'New'}]}
    with patch.object(jetlink_adapter, 'big_catalog', return_value=catalog), \
         patch.object(jetlink_adapter, 'listed_ref', return_value='e' * 40):
      self.jm.ListRefresher()._run()
    assert self.params.d['JetlinkBigModel']['ref'] == 'e' * 40

  def test_status_line(self):
    assert self.jm.status_line() == 'off'
    self.params.put('JetlinkLink', 1)
    ui_state.jetlink.enabled = True
    ui_state.jetlink.present = True
    assert self.jm.status_line() == 'connected: USB'
    ui_state.jetlink.progress = {'stage': 'building', 'frac': 0.5, 'msg': 'preparing model'}
    assert self.jm.status_line() == 'preparing model (50%)'
