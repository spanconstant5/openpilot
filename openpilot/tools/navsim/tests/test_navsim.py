"""Fast checks for navsim: world, routing through John's AV route selector, nav encoding, the sim, models, training and export.

Run with: PYTHONPATH=<repo root> python -m pytest openpilot/tools/navsim/tests -q
"""
import json
import math
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.navigation.av_route import RouteMode
from openpilot.tools.navsim.evaluate import OFF_ROUTE_METERS
from openpilot.tools.navsim.nav import (NAV_INSTRUCTION_LEN, NAV_STATE_LEN, Maneuver, NavInstruction, RoutePointSampler, downsample_map,
                                        encode_nav_instructions, encode_nav_state)
from openpilot.tools.navsim.routing import plan_trip, random_trip
from openpilot.tools.navsim.sim import DESIRE_NAMES, PLAN_LEN, EpisodeConfig, WorldMapRenderer, run_expert_episode
from openpilot.tools.navsim.world import World, load_world, procedural_city


@pytest.fixture(scope='module')
def world() -> World:
  return procedural_city(7, blocks=(9, 6))


@pytest.fixture(scope='module')
def trip(world):
  rng = np.random.default_rng(3)
  t = random_trip(world, rng, RouteMode.BLENDED)
  assert t is not None
  return t


def test_world_is_connected_and_classified(world):
  assert len(world.ways) > 50
  nodes = world.drivable_nodes()
  assert len(nodes) > 30
  for w in world.ways[:20]:
    assert w.points.shape[1] == 2 and len(w.points) >= 2
  lon, lat = world.to_lonlat(np.array([100.0, -50.0]))
  assert np.allclose(world.to_local(np.array([[lon, lat]]))[0], [100.0, -50.0], atol=0.05)
  doc = json.loads(json.dumps(world.to_json()))
  assert len(doc['ways']) == len(world.ways)


def test_load_world_specs():
  assert len(load_world('procedural:11').ways) == len(procedural_city(11).ways)
  with pytest.raises((ValueError, FileNotFoundError)):
    load_world('nonsense')


@pytest.mark.parametrize('mode', list(RouteMode))
def test_plan_trip_uses_av_route_selector(world, mode):
  nodes = world.drivable_nodes()
  trip = None
  for a, b in ((nodes[0], nodes[-1]), (nodes[1], nodes[-2]), (nodes[2], nodes[len(nodes) // 2])):
    trip = plan_trip(world, a, b, mode)
    if trip is not None:
      break
  assert trip is not None
  route = trip.route
  assert route['distance'] > 0 and route['duration'] > 0
  steps = route['legs'][0]['steps']
  assert steps[0]['maneuver']['type'] == 'depart' and steps[-1]['maneuver']['type'] == 'arrive'
  report = trip.report
  assert report['selected']['mode'] == mode.name.lower()
  assert 'av_score' in report['selected']


def test_nav_instruction_encoding():
  enc = encode_nav_instructions([Maneuver(45.0, 'turn', 'left'), Maneuver(300.0, 'turn', 'right'), Maneuver(5000.0, 'turn', 'left')])
  assert enc.shape == (NAV_INSTRUCTION_LEN,)
  assert enc.sum() == 2  # the far one is out of range
  assert enc[(25 + 2) * 3 + 1] == 1.0  # 45 m -> bin 2 past the offset, left
  assert enc[(25 + 15) * 3 + 2] == 1.0  # 300 m -> bin 15, right
  state = encode_nav_state(NavInstruction(valid=True, maneuverDistance=250, maneuverType='turn', maneuverModifier='right', distanceRemaining=2000))
  assert state.shape == (NAV_STATE_LEN,) and state[0] == 1.0
  assert not encode_nav_state(NavInstruction()).any()


def test_route_points_in_car_frame(world):
  # a straight route due east; the car heads east (bearing 90), so the route is straight ahead
  pts = world.to_lonlat(np.array([[0.0, 0.0], [500.0, 0.0]]))
  sampler = RoutePointSampler(pts)
  rp = sampler(float(pts[0][0]), float(pts[0][1]), 90.0)
  assert rp.shape == (33, 2)
  assert np.all(np.abs(rp[:, 1]) < 0.5)
  assert rp[-1, 0] > 150
  # heading north instead: the route is to the right (negative y)
  rp_n = sampler(float(pts[0][0]), float(pts[0][1]), 0.0)
  assert rp_n[-1, 1] < -150


def test_downsample_map():
  frame = np.zeros((256, 256), dtype=np.uint8)
  frame[:2, :2] = 200
  small = downsample_map(frame)
  assert small.shape == (128, 128) and small[0, 0] == 200 and small[1, 1] == 0


def test_live_inputs_match_training_shapes():
  from openpilot.tools.navsim.live import LiveNavInputs
  from openpilot.tools.navsim.models import INPUT_NAMES, dummy_batch
  live = LiveNavInputs()
  coords = [SimpleNamespace(longitude=-87.0 + i * 1e-4, latitude=42.0) for i in range(30)]
  live.update_route(SimpleNamespace(coordinates=coords))
  # navd today sends only the current maneuver; the live builder falls back to it
  msg = SimpleNamespace(maneuverDistance=120.0, maneuverType='turn', maneuverModifier='left', distanceRemaining=900.0,
                        timeRemaining=80.0, speedLimit=13.0, showFull=False, allManeuvers=[])
  live.update_instruction(msg)
  live.update_gps(-87.0, 42.0, 90.0)
  live.update_map(np.zeros((256, 256), dtype=np.uint8).tobytes())
  inputs = live.inputs(10.0, 0.0, 0.0)
  assert inputs['nav_instructions'].sum() == 1
  ref = dummy_batch(1)
  for name in INPUT_NAMES:
    assert tuple(inputs[name].shape) == tuple(ref[name].shape), name


def test_expert_episode_completes(trip):
  log = run_expert_episode(trip, EpisodeConfig(perturb_prob=0.0), seed=1, renderer=WorldMapRenderer(trip.world))
  assert log.completed
  assert log.off_route_max < OFF_ROUTE_METERS  # pure pursuit cuts tight corners by a few meters
  assert len(log.samples) > 10
  s = log.samples[len(log.samples) // 2]
  assert s.map.shape == (128, 128) and s.map.dtype == np.uint8
  assert 0 <= s.desire < len(DESIRE_NAMES)
  assert log.traj.shape[1] == 6


def test_models_forward_and_shapes():
  import torch
  from openpilot.tools.navsim.models import ARCHS, build_model, dummy_batch
  for arch in ARCHS:
    model = build_model({'arch': arch}).eval()
    with torch.no_grad():
      out = model(dummy_batch(2))
    assert out['desire_logits'].shape == (2, len(DESIRE_NAMES))
    assert out['plan_pos'].shape == (2, PLAN_LEN, 2)
    assert out['action'].shape == (2, 2)
    assert torch.isfinite(out['plan_pos']).all()


def test_train_distill_eval_export(tmp_path, trip):
  from openpilot.tools.navsim.dataset import DatasetSpec, generate, load
  from openpilot.tools.navsim.evaluate import evaluate_model
  from openpilot.tools.navsim.export import export_onnx
  from openpilot.tools.navsim.train import TrainConfig, load_checkpoint, train

  meta = generate(DatasetSpec(['procedural:5'], episodes_per_world=2, seed=4), tmp_path / 'data', workers=1)
  assert meta['samples'] > 50
  data = load(tmp_path / 'data')
  assert data['map'].shape[1:] == (128, 128)

  common = {'data': (str(tmp_path / 'data'),), 'val': (str(tmp_path / 'data'),), 'epochs': 1, 'max_samples': 256, 'threads': 2}
  train(TrainConfig(arch='small', out=str(tmp_path / 'teacher'), batch_size=64, **common))
  train(TrainConfig(arch='small', out=str(tmp_path / 'student'), batch_size=64, teacher=str(tmp_path / 'teacher' / 'model.pt'), **common))
  rows = [json.loads(line) for line in (tmp_path / 'student' / 'metrics.jsonl').read_text().splitlines()]
  assert any(r['event'] == 'epoch' and math.isfinite(r['val']['plan_ade_m']) for r in rows)

  model, ckpt = load_checkpoint(tmp_path / 'student' / 'model.pt')
  assert ckpt['lineage'] and ckpt['lineage'][0]['arch'] == 'small'
  ev = evaluate_model(model, ['procedural:6'], trips_per_world=1)
  assert ev['trips'] == 1 and 0.0 <= ev['mean_route_progress'] <= 1.0

  info = export_onnx(tmp_path / 'student' / 'model.pt', tmp_path / 'student.onnx')
  assert info['max_abs_diff'] < 1e-3


def test_dagger_episode_labels_policy_states(trip):
  from openpilot.tools.navsim.sim import run_dagger_episode

  def drifting_policy(obs):  # steers slightly left all the time, so the expert has to take over and recover
    return {'action': np.array([0.004, 1.0])}

  log = run_dagger_episode(trip, drifting_policy, EpisodeConfig(), seed=2, renderer=WorldMapRenderer(trip.world), takeover=3.0)
  assert log.completed
  assert log.off_route_max > 2.0  # the policy really drove
  assert all(s.plan_pos is not None and s.plan_pos.shape == (PLAN_LEN, 2) for s in log.samples)
  assert any(s.action[0] < 0 for s in log.samples)  # expert labels steer back right
