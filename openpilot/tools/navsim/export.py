"""Export a checkpoint to ONNX (openpilot's model interchange format) and verify it against PyTorch.

The ONNX graph has named inputs ``map`` (uint8), ``nav_instructions``,
``nav_state``, ``route_points``, ``ego`` and named outputs ``nav_features``,
``desire_logits``, ``plan_pos``, ``plan_log_std``, ``plan_vel``, ``action``,
``desire_probs``.  A JSON sidecar records the interface and the training
metrics.  From ONNX the model can be compiled with tinygrad like openpilot's
driving model.
"""
from __future__ import annotations

import json
import pathlib

import numpy as np
import torch

from openpilot.tools.navsim.models import INPUT_NAMES, OUTPUT_NAMES, OnnxWrapper, dummy_batch
from openpilot.tools.navsim.train import load_checkpoint


def export_onnx(checkpoint: str | pathlib.Path, out: str | pathlib.Path | None = None, verify: bool = True) -> dict:
  model, ckpt = load_checkpoint(checkpoint)
  out = pathlib.Path(out) if out else pathlib.Path(checkpoint).with_suffix('.onnx')
  wrapper = OnnxWrapper(model).eval()
  batch = dummy_batch(1)
  rng = np.random.default_rng(0)
  batch['map'] = torch.from_numpy(rng.integers(0, 256, batch['map'].shape, dtype=np.uint8))
  for k in ('nav_instructions', 'nav_state', 'route_points', 'ego'):
    batch[k] = torch.from_numpy(rng.normal(size=batch[k].shape).astype(np.float32))
  args = tuple(batch[k] for k in INPUT_NAMES)
  output_names = OUTPUT_NAMES + ['desire_probs']
  torch.onnx.export(wrapper, args, str(out), input_names=INPUT_NAMES, output_names=output_names, opset_version=17,
                    dynamo=False)
  info = {'onnx': str(out), 'arch': ckpt['config']['arch'], 'parameters': ckpt.get('parameters'),
          'interface': ckpt.get('interface'), 'metrics': ckpt.get('metrics'), 'lineage': ckpt.get('lineage'),
          'inputs': {k: list(v.shape) for k, v in zip(INPUT_NAMES, args, strict=True)}}
  if verify:
    import onnxruntime as ort
    sess = ort.InferenceSession(str(out), providers=['CPUExecutionProvider'])
    got = sess.run(None, {k: v.numpy() for k, v in zip(INPUT_NAMES, args, strict=True)})
    with torch.no_grad():
      want = wrapper(*args)
    info['max_abs_diff'] = float(max(np.abs(g - w.numpy()).max() for g, w in zip(got, want, strict=True)))
  pathlib.Path(str(out) + '.json').write_text(json.dumps(info, indent=2))
  return info
