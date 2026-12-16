"""The starter pipeline: data -> big teacher -> small student -> DAgger rounds -> closed-loop eval -> ONNX.

Everything lands under one root folder that the app also reads:

  ROOT/data/train, ROOT/data/val        datasets
  ROOT/data/daggerN                     states the small model visited in DAgger round N, labeled by the expert
  ROOT/runs/big, ROOT/runs/small        checkpoints and metrics (expert data only)
  ROOT/runs/big_rN, ROOT/runs/small_rN  after DAgger round N (the final models are the last round)
  ROOT/runs/<name>/model.onnx           exported models
  ROOT/runs/<name>/eval.json            closed-loop results
"""
from __future__ import annotations

import json
import pathlib
from dataclasses import dataclass

from openpilot.tools.navsim.dataset import DatasetSpec, generate


@dataclass
class StarterConfig:
  root: str = 'navsim_runs'
  quick: bool = False
  train_worlds: int = 60
  episodes_per_world: int = 12
  big_epochs: int = 3
  big_max_samples: int = 60000
  small_epochs: int = 4
  small_max_samples: int = 0
  eval_worlds: int = 5
  eval_trips: int = 4
  dagger_rounds: int = 2
  distill: bool = False  # train the small model against the big one too (slower: the teacher runs every step)
  dagger_episodes: int = 8
  dagger_epochs: int = 2


def run_starter(cfg: StarterConfig, log=print) -> dict:
  root = pathlib.Path(cfg.root)
  if cfg.quick:
    cfg.train_worlds, cfg.episodes_per_world, cfg.big_epochs, cfg.big_max_samples = 4, 4, 1, 4000
    cfg.small_epochs, cfg.eval_worlds, cfg.eval_trips = 2, 1, 2
    cfg.dagger_episodes, cfg.dagger_epochs = 2, 1
  data, runs = root / 'data', root / 'runs'
  summary: dict = {}
  if not (data / 'train' / 'dataset.json').exists():
    log('generating training data')
    summary['train_data'] = generate(DatasetSpec([f'procedural:{i}' for i in range(cfg.train_worlds)], cfg.episodes_per_world, seed=1), data / 'train')
  if not (data / 'val' / 'dataset.json').exists():
    log('generating validation data')
    summary['val_data'] = generate(DatasetSpec([f'procedural:{1000 + i}' for i in range(max(2, cfg.train_worlds // 10))], 8, seed=2), data / 'val')

  from openpilot.tools.navsim.evaluate import evaluate_model
  from openpilot.tools.navsim.export import export_onnx
  from openpilot.tools.navsim.train import TrainConfig, load_checkpoint, train

  def step_log(rec):
    if rec['event'] == 'epoch':
      log(f"  epoch {rec['epoch']}: {json.dumps(rec['val'])}")

  def stage(name: str, cfg_: TrainConfig, what: str):
    if (runs / name / 'model.pt').exists():
      log(f'{what}: already trained, keeping runs/{name}')
      return
    log(what)
    summary[name] = train(cfg_, step_log)

  train_dirs = [str(data / 'train')]
  val = (str(data / 'val'),)
  stage('big', TrainConfig(arch='big', data=tuple(train_dirs), val=val, out=str(runs / 'big'), epochs=cfg.big_epochs, batch_size=128, lr=5e-4,
                           max_samples=cfg.big_max_samples), 'training the big teacher on expert driving')
  stage('small', TrainConfig(arch='small', data=tuple(train_dirs), val=val, out=str(runs / 'small'), epochs=cfg.small_epochs, batch_size=256,
                             lr=1e-3, max_samples=cfg.small_max_samples, teacher=str(runs / 'big' / 'model.pt') if cfg.distill else None),
        'training the small model' + (', distilled from the big one' if cfg.distill else ''))
  big, small = 'big', 'small'
  for r in range(1, cfg.dagger_rounds + 1):
    # DAgger: the small model drives, the expert labels where it goes, both models learn from their mistakes.
    dagger = data / f'dagger{r}'
    if not (dagger / 'dataset.json').exists():
      log(f'DAgger round {r}: the small model drives, the expert labels')
      summary[f'dagger{r}_data'] = generate(DatasetSpec([f'procedural:{i}' for i in range(cfg.train_worlds)], cfg.dagger_episodes, seed=100 + r,
                                                        policy=str(runs / small / 'model.pt')), dagger)
    train_dirs.append(str(dagger))
    stage(f'big_r{r}', TrainConfig(arch='big', data=tuple(train_dirs), val=val, out=str(runs / f'big_r{r}'), epochs=cfg.dagger_epochs, batch_size=128,
                                   lr=2.5e-4, max_samples=cfg.big_max_samples, init=str(runs / big / 'model.pt')), f'DAgger round {r}: fine-tuning big')
    stage(f'small_r{r}', TrainConfig(arch='small', data=tuple(train_dirs), val=val, out=str(runs / f'small_r{r}'), epochs=cfg.dagger_epochs,
                                     batch_size=256, lr=5e-4, max_samples=cfg.small_max_samples, init=str(runs / small / 'model.pt'),
                                     teacher=str(runs / f'big_r{r}' / 'model.pt') if cfg.distill else None), f'DAgger round {r}: training small')
    big, small = f'big_r{r}', f'small_r{r}'
  summary['final'] = {'big': big, 'small': small}

  eval_worlds = [f'procedural:{2000 + i}' for i in range(cfg.eval_worlds)]
  for name in sorted({'big', 'small', big, small}):
    log(f'closed-loop evaluation: {name}')
    model, _ = load_checkpoint(runs / name / 'model.pt')
    res = evaluate_model(model, eval_worlds, cfg.eval_trips)
    (runs / name / 'eval.json').write_text(json.dumps(res, indent=2))
    summary[f'{name}_eval'] = {k: v for k, v in res.items() if k != 'per_trip'}
    summary[f'{name}_onnx'] = export_onnx(runs / name / 'model.pt', runs / name / 'model.onnx')
  (root / 'starter_summary.json').write_text(json.dumps(summary, indent=2, default=str))
  return summary
