"""Closed-loop evaluation: let a model drive trips in the simulator.

The model gets exactly the inputs it would get on the car and its ``action``
output (curvature, acceleration) drives the simulated car.  Metrics:

* completion: reached the destination
* off-route: left the lane-level path by more than ``OFF_ROUTE_METERS``
* lateral error: mean / max distance from the expert's path
* desire agreement: model desire vs the expert's label, per class
"""
from __future__ import annotations

import time

import numpy as np
import torch

from openpilot.selfdrive.navigation.av_route import RouteMode
from openpilot.tools.navsim.routing import random_trip
from openpilot.tools.navsim.sim import DESIRE_NAMES, Episode, EpisodeConfig, WorldMapRenderer
from openpilot.tools.navsim.world import load_world

OFF_ROUTE_METERS = 6.0
STALL_SECONDS = 30.0  # no 5 m of route progress for this long ends the trip


class ModelDriver:
  """Runs a trained model on episode observations (at the model rate, 20 Hz)."""

  def __init__(self, model):
    self.model = model

  @torch.no_grad()
  def __call__(self, obs: dict) -> dict:
    batch = {
      'map': torch.from_numpy(obs['map'][None, None].copy()),
      'nav_instructions': torch.from_numpy(obs['nav_instructions'][None]),
      'nav_state': torch.from_numpy(obs['nav_state'][None]),
      'route_points': torch.from_numpy(obs['route_points'][None]),
      'ego': torch.from_numpy(obs['ego'][None]),
    }
    out = self.model(batch)
    return {k: v[0].numpy() for k, v in out.items()}


def drive(episode: Episode, driver, model_every: int = 2, max_seconds: float = 600.0, on_frame=None) -> dict:
  """Drive an episode with a model; ``model_every`` sim steps per model call (20 Hz sim)."""
  steps = int(max_seconds * 20)
  out = None
  lat_errors, desire_pairs = [], []
  off_route = stalled = False
  last_progress, last_progress_step = 0.0, 0
  for k in range(steps):
    label_desire, label_curv, label_accel = episode.label()
    if k % model_every == 0:
      obs = episode.observe()
      out = driver(obs)
      desire_pairs.append((label_desire, int(np.argmax(out['desire_logits']))))
      if on_frame is not None:
        on_frame(episode, obs, out, (label_desire, label_curv, label_accel))
    curvature, accel = float(out['action'][0]), float(out['action'][1])
    episode.apply(curvature, accel, perturb=False)
    if episode.expert.done:  # within 3 m of the destination: arrived (stopping there is scored by the speed plan, not here)
      break
    err = episode.lateral_error()
    lat_errors.append(err)
    if err > OFF_ROUTE_METERS:
      off_route = True
      break
    if episode.expert.s > last_progress + 5.0:
      last_progress, last_progress_step = episode.expert.s, k
    elif k - last_progress_step > STALL_SECONDS * 20:
      stalled = True
      break
  pairs = np.array(desire_pairs) if desire_pairs else np.zeros((0, 2), dtype=int)
  return {'completed': bool(episode.expert.done and not off_route), 'off_route': off_route, 'stalled': stalled,
          'lateral_mean': float(np.mean(lat_errors)) if lat_errors else 0.0,
          'lateral_max': float(np.max(lat_errors)) if lat_errors else 0.0,
          'progress_m': float(episode.expert.s), 'route_m': float(episode.ref.s[-1]),
          'seconds': episode.step_count / 20.0, 'desire_pairs': pairs}


def evaluate_model(model, worlds: list[str], trips_per_world: int = 4, seed: int = 123, progress=None) -> dict:
  driver = ModelDriver(model)
  results = []
  pairs = []
  start = time.monotonic()
  for wi, spec in enumerate(worlds):
    world = load_world(spec)
    renderer = WorldMapRenderer(world)
    for t in range(trips_per_world):
      rng = np.random.default_rng(seed + wi * 1000 + t)
      trip = random_trip(world, rng, RouteMode(int(rng.integers(3))))
      ep = Episode(trip, EpisodeConfig(), seed=seed + t, renderer=renderer)
      r = drive(ep, driver)
      pairs.append(r.pop('desire_pairs'))
      r['world'] = spec
      results.append(r)
      if progress:
        progress({'done': len(results), 'total': len(worlds) * trips_per_world, 'last': r})
  pairs_all = np.concatenate([p for p in pairs if len(p)]) if pairs else np.zeros((0, 2), dtype=int)
  agreement = {}
  for k, name in enumerate(DESIRE_NAMES):
    mask = pairs_all[:, 0] == k
    if mask.any():
      agreement[name] = round(float((pairs_all[mask, 1] == k).mean()), 3)
  progress_frac = [min(1.0, r['progress_m'] / max(r['route_m'], 1)) for r in results]
  return {
    'trips': len(results),
    'completion_rate': round(float(np.mean([r['completed'] for r in results])), 3),
    'off_route_rate': round(float(np.mean([r['off_route'] for r in results])), 3),
    'stall_rate': round(float(np.mean([r['stalled'] for r in results])), 3),
    'mean_route_progress': round(float(np.mean(progress_frac)), 3),
    'lateral_error_mean_m': round(float(np.mean([r['lateral_mean'] for r in results])), 3),
    'lateral_error_max_m': round(float(np.max([r['lateral_max'] for r in results])), 3),
    'desire_agreement': agreement,
    'seconds': round(time.monotonic() - start, 1),
    'per_trip': results,
  }
