"""Generate training data from expert episodes, in parallel, as .npz shards.

A dataset folder holds ``shard_XXXXX.npz`` files and ``dataset.json`` (spec and
counts).  Each sample is one 2 Hz observation: model inputs (map, nav
instructions, nav state, route points, ego) and labels (desire, action and the
10 s plan the expert actually drove).
"""
from __future__ import annotations

import itertools
import json
import os
import pathlib
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass

import numpy as np

KEYS = ('map', 'nav_instructions', 'nav_state', 'route_points', 'ego', 'desire', 'action', 'plan_pos', 'plan_vel')


@dataclass
class DatasetSpec:
  worlds: list  # world specs: 'procedural:SEED' or paths to route-learning .map.json sidecars
  episodes_per_world: int = 8
  seed: int = 0
  sample_every: int = 10
  perturb_prob: float = 0.015
  modes: tuple = (0, 1, 2)  # RouteMode values to sample trips from
  policy: str | None = None  # checkpoint: let this model drive and label its states with the expert (DAgger)


_POLICIES: dict = {}


def _policy(checkpoint: str):
  """One model per worker process, single-threaded so the pool's workers don't fight over cores."""
  if checkpoint not in _POLICIES:
    import torch
    from openpilot.tools.navsim.evaluate import ModelDriver
    from openpilot.tools.navsim.train import load_checkpoint
    torch.set_num_threads(1)
    _POLICIES[checkpoint] = ModelDriver(load_checkpoint(checkpoint)[0])
  return _POLICIES[checkpoint]


def _episode_batch(world_spec: str, episode_seeds: list[int], spec: dict) -> dict:
  from openpilot.selfdrive.navigation.av_route import RouteMode
  from openpilot.tools.navsim.routing import random_trip
  from openpilot.tools.navsim.sim import EpisodeConfig, WorldMapRenderer, plan_targets, run_dagger_episode, run_expert_episode
  from openpilot.tools.navsim.world import load_world

  policy = _policy(spec['policy']) if spec.get('policy') else None
  world = load_world(world_spec)
  renderer = WorldMapRenderer(world)
  out = {k: [] for k in KEYS}
  stats = {'episodes': 0, 'completed': 0, 'samples': 0, 'maneuvers': {}}
  for seed in episode_seeds:
    rng = np.random.default_rng(seed)
    try:
      trip = random_trip(world, rng, RouteMode(int(rng.choice(spec['modes']))))
    except RuntimeError:
      continue
    cfg = EpisodeConfig(sample_every=spec['sample_every'], perturb_prob=spec['perturb_prob'])
    log = run_dagger_episode(trip, policy, cfg, seed, renderer) if policy else run_expert_episode(trip, cfg, seed, renderer)
    stats['episodes'] += 1
    stats['completed'] += int(log.completed)
    for step in trip.route['legs'][0]['steps']:
      m = step['maneuver']
      key = f"{m['type']}:{m.get('modifier', '')}"
      stats['maneuvers'][key] = stats['maneuvers'].get(key, 0) + 1
    for s in log.samples:
      pos, vel = (s.plan_pos, s.plan_vel) if s.plan_pos is not None else plan_targets(log.traj, s.t_index)
      out['map'].append(s.map)
      out['nav_instructions'].append(s.nav_instructions.astype(np.uint8))
      out['nav_state'].append(s.nav_state.astype(np.float16))
      out['route_points'].append(s.route_points.astype(np.float16))
      out['ego'].append(s.ego.astype(np.float32))
      out['desire'].append(np.int8(s.desire))
      out['action'].append(s.action.astype(np.float32))
      out['plan_pos'].append(pos.astype(np.float16))
      out['plan_vel'].append(vel.astype(np.float16))
    stats['samples'] += len(log.samples)
  arrays = {k: np.stack(v) if v else np.empty(0) for k, v in out.items()}
  return {'arrays': arrays, 'stats': stats}


def generate(spec: DatasetSpec, out_dir: str | os.PathLike, workers: int | None = None, progress=None) -> dict:
  out = pathlib.Path(out_dir)
  out.mkdir(parents=True, exist_ok=True)
  workers = workers or max(1, (os.cpu_count() or 2))
  jobs = []
  per_job = 4
  for wi, world_spec in enumerate(spec.worlds):
    seeds = [spec.seed * 1_000_003 + wi * 10_007 + e for e in range(spec.episodes_per_world)]
    for j in range(0, len(seeds), per_job):
      jobs.append((world_spec, seeds[j:j + per_job]))
  totals = {'episodes': 0, 'completed': 0, 'samples': 0, 'maneuvers': {}}
  start = time.monotonic()
  shard = 0
  spec_dict = asdict(spec)
  with ProcessPoolExecutor(max_workers=workers) as pool:
    futures = [pool.submit(_episode_batch, w, s, spec_dict) for w, s in jobs]
    for done, fut in enumerate(as_completed(futures), 1):
      result = fut.result()
      arrays, stats = result['arrays'], result['stats']
      if stats['samples']:
        np.savez(out / f'shard_{shard:05d}.npz', **arrays)
        shard += 1
      for k in ('episodes', 'completed', 'samples'):
        totals[k] += stats[k]
      for k, v in stats['maneuvers'].items():
        totals['maneuvers'][k] = totals['maneuvers'].get(k, 0) + v
      if progress is not None:
        progress({'done': done, 'total': len(futures), 'samples': totals['samples'], 'seconds': time.monotonic() - start})
  meta = {'spec': spec_dict, 'shards': shard, **totals, 'seconds': round(time.monotonic() - start, 1)}
  (out / 'dataset.json').write_text(json.dumps(meta, indent=2))
  return meta


def load(dirs, max_samples: int = 0, rng: np.random.Generator | None = None) -> dict[str, np.ndarray]:
  """Every shard of one or more dataset folders, in one preallocated array per key.

  With ``max_samples``, a uniform random subset is kept shard by shard, so memory holds only the subset.
  """
  if isinstance(dirs, (str, os.PathLike)):
    dirs = [dirs]
  files = [f for d in dirs for f in sorted(pathlib.Path(d).glob('shard_*.npz'))]
  if not files:
    raise FileNotFoundError(f'no shards in {dirs}')
  sizes = []
  for f in files:
    with np.load(f) as z:
      sizes.append(len(z['desire']))
  total = sum(sizes)
  picks = None
  if max_samples and total > max_samples:
    rng = rng or np.random.default_rng(0)
    chosen = np.sort(rng.choice(total, max_samples, replace=False))
    edges = np.cumsum([0] + sizes)
    picks = [chosen[(chosen >= a) & (chosen < b)] - a for a, b in itertools.pairwise(edges)]
    total = max_samples
  out: dict[str, np.ndarray] = {}
  pos = 0
  for i, f in enumerate(files):
    with np.load(f) as z:
      n = sizes[i] if picks is None else len(picks[i])
      for k in KEYS:
        arr = z[k] if picks is None else z[k][picks[i]]
        if k not in out:
          out[k] = np.empty((total,) + arr.shape[1:], dtype=arr.dtype)
        out[k][pos:pos + n] = arr
      pos += n
  return out
