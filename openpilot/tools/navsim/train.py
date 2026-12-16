"""Train, fine-tune and distill nav models on navsim datasets.

  python -m openpilot.tools.navsim train --arch small --data DATA/train --val DATA/val --out runs/small
  python -m openpilot.tools.navsim train --arch big ...                       # the teacher
  python -m openpilot.tools.navsim train --arch small --teacher runs/big/model.pt ...   # distill big -> small
  python -m openpilot.tools.navsim train --arch small --init runs/small/model.pt ...     # a newer model off the starter

Each run folder gets model.pt (best validation), last.pt and metrics.jsonl.
A checkpoint records its parent (``--init``) and teacher, so model lineage stays traceable.
"""
from __future__ import annotations

import json
import math
import pathlib
import time
from dataclasses import asdict, dataclass

import numpy as np
import torch
import torch.nn.functional as F

from openpilot.tools.navsim import dataset as ds
from openpilot.tools.navsim.models import CURVATURE_SCALE, INPUT_NAMES, NAV_FEATURES_LEN, OUTPUT_NAMES, build_model, count_parameters
from openpilot.tools.navsim.sim import DESIRE_LEN, DESIRE_NAMES

INTERFACE_VERSION = 1
DESIRE_WEIGHTS = torch.tensor([0.3, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0])


@dataclass
class TrainConfig:
  arch: str = 'small'
  data: tuple = ()
  val: tuple = ()
  out: str = 'runs/navsim'
  epochs: int = 10
  batch_size: int = 256
  lr: float = 1e-3
  weight_decay: float = 1e-4
  init: str | None = None
  teacher: str | None = None
  distill_weight: float = 1.0
  threads: int = 0
  seed: int = 0
  max_samples: int = 0


def current_maneuver_only(nav_instructions: np.ndarray) -> np.ndarray:
  """Keep only the nearest maneuver, which is all navd publishes today (allManeuvers is empty on the car)."""
  out = np.zeros_like(nav_instructions)
  active = nav_instructions.reshape(len(nav_instructions), -1, 3).any(axis=2)
  first = np.where(active.any(axis=1), active.argmax(axis=1), -1)
  rows = np.flatnonzero(first >= 0)
  for r in rows:
    b = first[r] * 3
    out[r, b:b + 3] = nav_instructions[r, b:b + 3]
  return out


def to_batch(arrays: dict[str, np.ndarray], idx: np.ndarray, rng: np.random.Generator | None = None,
             current_only_prob: float = 0.3) -> dict[str, torch.Tensor]:
  nav_instructions = arrays['nav_instructions'][idx]
  if rng is not None and current_only_prob > 0:
    pick = rng.random(len(idx)) < current_only_prob
    if pick.any():
      nav_instructions = nav_instructions.copy()
      nav_instructions[pick] = current_maneuver_only(nav_instructions[pick])
  b = {
    'map': torch.from_numpy(arrays['map'][idx][:, None]),
    'nav_instructions': torch.from_numpy(nav_instructions.astype(np.float32)),
    'nav_state': torch.from_numpy(arrays['nav_state'][idx].astype(np.float32)),
    'route_points': torch.from_numpy(arrays['route_points'][idx].astype(np.float32)),
    'ego': torch.from_numpy(arrays['ego'][idx].astype(np.float32)),
  }
  if 'desire' in arrays:
    b.update({
      'desire': torch.from_numpy(arrays['desire'][idx].astype(np.int64)),
      'action': torch.from_numpy(arrays['action'][idx].astype(np.float32)),
      'plan_pos': torch.from_numpy(arrays['plan_pos'][idx].astype(np.float32)),
      'plan_vel': torch.from_numpy(arrays['plan_vel'][idx].astype(np.float32)),
    })
  return b


def compute_loss(out: dict, batch: dict, teacher: dict | None = None, distill_weight: float = 1.0) -> tuple[torch.Tensor, dict]:
  desire = F.cross_entropy(out['desire_logits'], batch['desire'], weight=DESIRE_WEIGHTS.to(out['desire_logits'].device))
  b = torch.exp(out['plan_log_std'])
  plan = ((out['plan_pos'] - batch['plan_pos']).abs() / b + out['plan_log_std']).mean()
  vel = (out['plan_vel'] - batch['plan_vel']).abs().mean()
  act = ((out['action'][:, 0] - batch['action'][:, 0]).abs() * CURVATURE_SCALE).mean() + (out['action'][:, 1] - batch['action'][:, 1]).abs().mean()
  loss = 2.0 * desire + plan + 0.5 * vel + 2.0 * act
  parts = {'desire': desire.item(), 'plan': plan.item(), 'vel': vel.item(), 'action': act.item()}
  if teacher is not None:
    t = 2.0
    kd = F.kl_div(F.log_softmax(out['desire_logits'] / t, 1), F.softmax(teacher['desire_logits'] / t, 1), reduction='batchmean') * t * t
    feat = F.mse_loss(out['nav_features'], teacher['nav_features'])
    plan_kd = (out['plan_pos'] - teacher['plan_pos']).abs().mean() / 10.0
    loss = loss + distill_weight * (kd + 0.1 * feat + plan_kd)
    parts.update({'kd_desire': kd.item(), 'kd_features': feat.item(), 'kd_plan': plan_kd.item()})
  return loss, parts


@torch.no_grad()
def evaluate(model, arrays: dict[str, np.ndarray], batch_size: int = 512) -> dict:
  model.eval()
  n = len(arrays['desire'])
  correct = total = 0
  conf = np.zeros((DESIRE_LEN, DESIRE_LEN), dtype=np.int64)
  ade = fde = curv = accel = vel = 0.0
  for i in range(0, n, batch_size):
    idx = np.arange(i, min(n, i + batch_size))
    batch = to_batch(arrays, idx)
    out = model(batch)
    pred = out['desire_logits'].argmax(1)
    np.add.at(conf, (batch['desire'].numpy(), pred.numpy()), 1)
    correct += (pred == batch['desire']).sum().item()
    total += len(idx)
    err = torch.linalg.norm(out['plan_pos'] - batch['plan_pos'], dim=2)
    ade += err.mean(1).sum().item()
    fde += err[:, -1].sum().item()
    vel += (out['plan_vel'] - batch['plan_vel']).abs().mean(1).sum().item()
    curv += (out['action'][:, 0] - batch['action'][:, 0]).abs().sum().item()
    accel += (out['action'][:, 1] - batch['action'][:, 1]).abs().sum().item()
  model.train()
  recall = {DESIRE_NAMES[k]: round(float(conf[k, k] / conf[k].sum()), 3) for k in range(DESIRE_LEN) if conf[k].sum() > 0}
  return {'desire_acc': round(correct / total, 4), 'desire_recall': recall, 'plan_ade_m': round(ade / total, 3),
          'plan_fde_10s_m': round(fde / total, 3), 'plan_vel_mae': round(vel / total, 3),
          'curvature_mae': round(curv / total, 5), 'accel_mae': round(accel / total, 4), 'samples': total}


def load_checkpoint(path: str | pathlib.Path, map_location='cpu') -> tuple[torch.nn.Module, dict]:
  ckpt = torch.load(path, map_location=map_location, weights_only=False)
  model = build_model(ckpt['config'])
  model.load_state_dict(ckpt['state_dict'])
  model.eval()
  return model, ckpt


def load_compatible(model: torch.nn.Module, state: dict) -> tuple[int, int]:
  """Copy every parameter whose name and shape match (warm start across architectures); returns (copied, total)."""
  own = model.state_dict()
  copied = 0
  for k, v in state.items():
    if k in own and own[k].shape == v.shape:
      own[k] = v.clone()
      copied += 1
  model.load_state_dict(own)
  return copied, len(own)


def save_checkpoint(path: pathlib.Path, model, cfg: TrainConfig, metrics: dict, lineage: list):
  torch.save({
    'config': {'arch': cfg.arch}, 'state_dict': model.state_dict(), 'metrics': metrics, 'lineage': lineage,
    'train_config': asdict(cfg), 'parameters': count_parameters(model),
    'interface': {'version': INTERFACE_VERSION, 'inputs': INPUT_NAMES, 'outputs': OUTPUT_NAMES,
                  'nav_features': NAV_FEATURES_LEN, 'desire': DESIRE_NAMES},
  }, path)


def train(cfg: TrainConfig, progress=None) -> dict:
  torch.manual_seed(cfg.seed)
  rng = np.random.default_rng(cfg.seed)
  if cfg.threads:
    torch.set_num_threads(cfg.threads)
  out = pathlib.Path(cfg.out)
  out.mkdir(parents=True, exist_ok=True)
  data = ds.load(list(cfg.data))
  if cfg.max_samples and len(data['desire']) > cfg.max_samples:
    keep = rng.choice(len(data['desire']), cfg.max_samples, replace=False)
    data = {k: v[keep] for k, v in data.items()}
  val = ds.load(list(cfg.val)) if cfg.val else None

  model = build_model({'arch': cfg.arch})
  lineage = []
  if cfg.init:
    init = torch.load(cfg.init, map_location='cpu', weights_only=False)
    copied, total = load_compatible(model, init['state_dict'])
    lineage = list(init.get('lineage', [])) + [{'init': str(cfg.init), 'arch': init['config']['arch'], 'copied': f'{copied}/{total}'}]
  teacher = None
  if cfg.teacher:
    teacher, tckpt = load_checkpoint(cfg.teacher)
    for p in teacher.parameters():
      p.requires_grad_(False)
    lineage.append({'teacher': str(cfg.teacher), 'arch': tckpt['config']['arch']})

  n = len(data['desire'])
  steps_per_epoch = max(1, n // cfg.batch_size)
  total_steps = steps_per_epoch * cfg.epochs
  warmup = max(1, min(200, total_steps // 10))
  opt = torch.optim.AdamW(model.parameters(), lr=cfg.lr, weight_decay=cfg.weight_decay)
  sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda s: min(1.0, (s + 1) / warmup) * 0.5 * (1 + math.cos(math.pi * min(s, total_steps) / total_steps)))
  log = (out / 'metrics.jsonl').open('a')
  header = {'event': 'start', 'config': asdict(cfg), 'samples': n, 'parameters': count_parameters(model), 'lineage': lineage, 'time': time.time()}  # noqa: TID251  wall clock for the log
  log.write(json.dumps(header) + '\n')
  log.flush()
  best = math.inf
  best_metrics: dict = {}
  step = 0
  start = time.monotonic()
  for epoch in range(cfg.epochs):
    order = rng.permutation(n)
    running: dict[str, float] = {}
    for i in range(steps_per_epoch):
      batch = to_batch(data, order[i * cfg.batch_size:(i + 1) * cfg.batch_size], rng)
      out_ = model(batch)
      t_out = None
      if teacher is not None:
        with torch.no_grad():
          t_out = teacher(batch)
      loss, parts = compute_loss(out_, batch, t_out, cfg.distill_weight)
      opt.zero_grad(set_to_none=True)
      loss.backward()
      torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
      opt.step()
      sched.step()
      step += 1
      for k, v in parts.items():
        running[k] = running.get(k, 0.0) + v
      running['loss'] = running.get('loss', 0.0) + loss.item()
      if step % 50 == 0:
        rec = {'event': 'step', 'epoch': epoch, 'step': step, 'total_steps': total_steps, 'lr': sched.get_last_lr()[0],
               'seconds': round(time.monotonic() - start, 1), **{k: round(v / (i + 1), 4) for k, v in running.items()}}
        log.write(json.dumps(rec) + '\n')
        log.flush()
        if progress:
          progress(rec)
    metrics = evaluate(model, val) if val is not None else {}
    rec = {'event': 'epoch', 'epoch': epoch, 'step': step, 'seconds': round(time.monotonic() - start, 1),
           'train_loss': round(running.get('loss', 0) / steps_per_epoch, 4), 'val': metrics}
    log.write(json.dumps(rec) + '\n')
    log.flush()
    if progress:
      progress(rec)
    save_checkpoint(out / 'last.pt', model, cfg, metrics, lineage)
    score = metrics.get('plan_ade_m', 0) + 5 * (1 - metrics.get('desire_acc', 0)) if metrics else -epoch
    if score < best:
      best, best_metrics = score, metrics
      save_checkpoint(out / 'model.pt', model, cfg, metrics, lineage)
  log.write(json.dumps({'event': 'done', 'best': best_metrics, 'seconds': round(time.monotonic() - start, 1)}) + '\n')
  log.close()
  return best_metrics
