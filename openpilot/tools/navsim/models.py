"""Nav-conditioned driving models: a small one for the car and a big one to teach it.

Both take the same inputs and produce the same outputs, so data, losses,
evaluation, distillation and export are shared:

inputs
  map               (B, 1, 128, 128) uint8   mapsd's frame, 2x downsampled
  nav_instructions  (B, 150)                 comma 0.9.x encoding of the maneuvers ahead
  nav_state         (B, 28)                  distance to maneuver/remaining, speed limit, type/modifier one-hots
  route_points      (B, 33, 2)               route ahead in the car frame at X_IDXS, meters
  ego               (B, 4)                   v/30, a/3, curvature*10, 1

outputs
  nav_features      (B, 256)   the interface a vision driving model can consume (as comma's navmodel did)
  desire_logits     (B, 8)     openpilot Desire: what to feed modeld's desire input
  plan_pos          (B, 33, 2) future positions at T_IDXS, x forward / y left, meters
  plan_log_std      (B, 33, 2)
  plan_vel          (B, 33)
  action            (B, 2)     curvature (1/m, left positive) and acceleration (m/s^2)

Every head reads only ``nav_features``, so the 256-wide vector is a true
bottleneck: newer models can be warm-started from it, distilled into it, or
fed it as an extra input.
"""
from __future__ import annotations

import torch
from torch import nn
import torch.nn.functional as F

from openpilot.tools.navsim.nav import MAP_SIZE, NAV_INSTRUCTION_LEN, NAV_STATE_LEN
from openpilot.tools.navsim.sim import DESIRE_LEN, PLAN_LEN

NAV_FEATURES_LEN = 256
EGO_LEN = 4
ROUTE_POINTS = 33
CURVATURE_SCALE = 50.0  # curvature is learned as curvature * 50 so it is O(1)
INPUT_NAMES = ['map', 'nav_instructions', 'nav_state', 'route_points', 'ego']
OUTPUT_NAMES = ['nav_features', 'desire_logits', 'plan_pos', 'plan_log_std', 'plan_vel', 'action']


def route_norm(route_points: torch.Tensor) -> torch.Tensor:
  """x / 50 and asinh(y): keeps meter-level lateral offsets visible (1 m -> 0.88) while a turn 100 m out stays O(5).

  The car's offset and heading relative to the route are what closed-loop control needs, so they must not be
  scaled into the noise next to the one-hot inputs.
  """
  pts = route_points.float()
  y = pts[..., 1]
  asinh_y = torch.sign(y) * torch.log(y.abs() + torch.sqrt(y * y + 1.0))  # asinh, spelled out because ONNX opset 17 lacks it
  return torch.stack([pts[..., 0] / 50.0, asinh_y], dim=-1)


def _vector_inputs(batch: dict[str, torch.Tensor]) -> torch.Tensor:
  return torch.cat([batch['nav_instructions'].float(), batch['nav_state'].float(),
                    route_norm(batch['route_points']).flatten(1), batch['ego'].float()], dim=1)


VECTOR_LEN = NAV_INSTRUCTION_LEN + NAV_STATE_LEN + ROUTE_POINTS * 2 + EGO_LEN


class Heads(nn.Module):
  def __init__(self, width: int = NAV_FEATURES_LEN, hidden: int = 256):
    super().__init__()
    self.body = nn.Sequential(nn.Linear(width, hidden), nn.GELU())
    self.desire = nn.Linear(hidden, DESIRE_LEN)
    self.plan = nn.Linear(hidden, PLAN_LEN * 5)
    self.action = nn.Linear(hidden, 2)

  def forward(self, features: torch.Tensor) -> dict[str, torch.Tensor]:
    h = self.body(features)
    plan = self.plan(h).view(-1, PLAN_LEN, 5)
    action = self.action(h)
    return {
      'nav_features': features,
      'desire_logits': self.desire(h),
      'plan_pos': plan[..., :2] * 10.0,
      'plan_log_std': plan[..., 2:4].clamp(-4.0, 4.0),
      'plan_vel': F.softplus(plan[..., 4]) * 5.0,
      'action': torch.stack([action[:, 0] / CURVATURE_SCALE, action[:, 1]], dim=1),
    }


class NavNetSmall(nn.Module):
  """~0.4M parameters: a strided CNN on a 64x64 map and an MLP on the nav vectors."""

  def __init__(self, width: int = 128):
    super().__init__()
    self.map = nn.Sequential(
      nn.Conv2d(1, 16, 5, stride=2, padding=2), nn.GELU(),   # 32
      nn.Conv2d(16, 32, 3, stride=2, padding=1), nn.GELU(),  # 16
      nn.Conv2d(32, 48, 3, stride=2, padding=1), nn.GELU(),  # 8
      nn.Conv2d(48, 64, 3, stride=2, padding=1), nn.GELU(),  # 4
      nn.Flatten(), nn.Linear(64 * 16, width), nn.GELU())
    self.vec = nn.Sequential(nn.Linear(VECTOR_LEN, width), nn.GELU(), nn.Linear(width, width), nn.GELU())
    self.fuse = nn.Sequential(nn.Linear(2 * width, NAV_FEATURES_LEN), nn.GELU(), nn.Linear(NAV_FEATURES_LEN, NAV_FEATURES_LEN))
    self.heads = Heads(NAV_FEATURES_LEN, 128)

  def features(self, batch):
    m = batch['map'].float() / 255.0
    m = F.avg_pool2d(m, 2)
    return self.fuse(torch.cat([self.map(m), self.vec(_vector_inputs(batch))], dim=1))

  def forward(self, batch):
    return self.heads(self.features(batch))


class ResBlock(nn.Module):
  def __init__(self, cin: int, cout: int, stride: int):
    super().__init__()
    self.c1 = nn.Conv2d(cin, cout, 3, stride=stride, padding=1, bias=False)
    self.n1 = nn.GroupNorm(8, cout)
    self.c2 = nn.Conv2d(cout, cout, 3, padding=1, bias=False)
    self.n2 = nn.GroupNorm(8, cout)
    self.skip = nn.Conv2d(cin, cout, 1, stride=stride, bias=False) if (stride != 1 or cin != cout) else nn.Identity()

  def forward(self, x):
    y = F.gelu(self.n1(self.c1(x)))
    return F.gelu(self.n2(self.c2(y)) + self.skip(x))


class NavNetBig(nn.Module):
  """~6M parameters: a ResNet on the full 128x128 map, a transformer over route points and maneuvers, wide fusion."""

  def __init__(self, d_model: int = 128):
    super().__init__()
    self.stem = nn.Sequential(nn.Conv2d(1, 32, 5, stride=2, padding=2, bias=False), nn.GroupNorm(8, 32), nn.GELU())  # 64
    self.trunk = nn.Sequential(ResBlock(32, 64, 2), ResBlock(64, 64, 1),     # 32
                               ResBlock(64, 128, 2), ResBlock(128, 128, 1),  # 16
                               ResBlock(128, 192, 2), ResBlock(192, 256, 2))  # 4
    self.map_out = nn.Sequential(nn.Flatten(), nn.Linear(256 * 16, 512), nn.GELU())
    self.point_in = nn.Linear(2 + 1, d_model)
    self.instr_in = nn.Linear(NAV_INSTRUCTION_LEN + NAV_STATE_LEN + EGO_LEN, d_model)
    layer = nn.TransformerEncoderLayer(d_model, 4, 4 * d_model, dropout=0.0, batch_first=True, norm_first=True, activation='gelu')
    self.encoder = nn.TransformerEncoder(layer, 3, enable_nested_tensor=False)
    self.register_buffer('point_index', torch.linspace(0, 1, ROUTE_POINTS).view(1, ROUTE_POINTS, 1))
    self.fuse = nn.Sequential(nn.Linear(512 + d_model, 768), nn.GELU(), nn.Linear(768, 512), nn.GELU(),
                              nn.Linear(512, NAV_FEATURES_LEN))
    self.heads = Heads(NAV_FEATURES_LEN, 256)

  def features(self, batch):
    m = batch['map'].float() / 255.0
    map_feat = self.map_out(self.trunk(self.stem(m)))
    pts = route_norm(batch['route_points'])
    tokens = self.point_in(torch.cat([pts, self.point_index.expand(pts.shape[0], -1, -1)], dim=2))
    instr = self.instr_in(torch.cat([batch['nav_instructions'].float(), batch['nav_state'].float(), batch['ego'].float()], dim=1))
    seq = self.encoder(torch.cat([instr[:, None], tokens], dim=1))
    return self.fuse(torch.cat([map_feat, seq[:, 0]], dim=1))

  def forward(self, batch):
    return self.heads(self.features(batch))


ARCHS = {'small': NavNetSmall, 'big': NavNetBig}


def build_model(config: dict) -> nn.Module:
  return ARCHS[config['arch']]()


def count_parameters(model: nn.Module) -> int:
  return sum(p.numel() for p in model.parameters())


class OnnxWrapper(nn.Module):
  """Positional inputs/outputs for ONNX export."""

  def __init__(self, model: nn.Module):
    super().__init__()
    self.model = model

  def forward(self, map, nav_instructions, nav_state, route_points, ego):  # noqa: A002
    out = self.model({'map': map, 'nav_instructions': nav_instructions, 'nav_state': nav_state,
                      'route_points': route_points, 'ego': ego})
    out['desire_probs'] = torch.softmax(out['desire_logits'], dim=1)
    return tuple(out[k] for k in OUTPUT_NAMES) + (out['desire_probs'],)


def dummy_batch(batch_size: int = 2) -> dict[str, torch.Tensor]:
  return {
    'map': torch.zeros(batch_size, 1, MAP_SIZE, MAP_SIZE, dtype=torch.uint8),
    'nav_instructions': torch.zeros(batch_size, NAV_INSTRUCTION_LEN),
    'nav_state': torch.zeros(batch_size, NAV_STATE_LEN),
    'route_points': torch.zeros(batch_size, ROUTE_POINTS, 2),
    'ego': torch.zeros(batch_size, EGO_LEN),
  }
