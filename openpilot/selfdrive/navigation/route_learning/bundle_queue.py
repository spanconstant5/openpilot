"""On-disk queue for route-learning bundles.

Layout::

    <root>/
      staging/<bundle-id>.jsonl.zst.part   # being written right now
      ready/<unix>-<bundle-id>.jsonl.zst   # sealed, awaiting upload
      done/<unix>-<bundle-id>.jsonl.zst    # uploaded (kept briefly, then evicted)

Invariants (tested):
  1. A file in ``ready/`` is always a complete, zstd-decompressable bundle.
     Writes to ``staging/`` are renamed into ``ready/`` with ``os.replace`` so
     a reboot mid-write leaves a ``.part`` behind that ``sweep()`` deletes.
  2. Total bytes in ``staging`` + ``ready`` + ``done`` stays under ``quota_bytes``.
     When the quota is hit, oldest ``done/`` files are evicted first, then
     oldest ``ready/`` files.  ``staging/`` is never evicted (data in flight).
  3. Marking a bundle uploaded is also atomic (``os.replace`` ready → done).

No network, no openpilot imports, no Params.  The aggregator wraps this.
"""
from __future__ import annotations

import io
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

try:
  import zstandard as zstd
  _HAVE_ZSTD = True
except ImportError:  # tests can fall back; the on-car build always has it
  _HAVE_ZSTD = False


DEFAULT_QUOTA_BYTES = 250 * 1024 * 1024  # 250 MiB


def _uuidv7() -> str:
  """Minimal UUIDv7 — timestamp-sortable id, no external dependency."""
  ms = int(time.time() * 1000) & 0xFFFFFFFFFFFF
  rand_a = int.from_bytes(os.urandom(2), "big") & 0x0FFF
  rand_b = int.from_bytes(os.urandom(8), "big") & 0x3FFFFFFFFFFFFFFF
  value = (ms << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
  return str(uuid.UUID(int=value))


@dataclass(frozen=True)
class QueuedBundle:
  bundle_id: str
  path: Path
  size: int
  created_unix: int


class BundleQueue:
  def __init__(self, root: str | os.PathLike, quota_bytes: int = DEFAULT_QUOTA_BYTES,
               *, zstd_level: int = 10):
    self.root = Path(root)
    self.staging = self.root / "staging"
    self.ready = self.root / "ready"
    self.done = self.root / "done"
    for d in (self.staging, self.ready, self.done):
      d.mkdir(parents=True, exist_ok=True)
    self.quota_bytes = int(quota_bytes)
    self._zstd_level = zstd_level
    self.sweep()

  # ----- writers ----------------------------------------------------------
  def new_bundle_id(self) -> str:
    return _uuidv7()

  def open_writer(self, bundle_id: str) -> "BundleWriter":
    part = self.staging / f"{bundle_id}.jsonl.zst.part"
    if part.exists():
      part.unlink()
    return BundleWriter(self, bundle_id, part)

  def _seal(self, bundle_id: str, part: Path) -> Path:
    created = int(time.time())
    final = self.ready / f"{created:010d}-{bundle_id}.jsonl.zst"
    os.replace(part, final)
    self._enforce_quota()
    return final

  # ----- readers / state --------------------------------------------------
  def list_ready(self) -> list[QueuedBundle]:
    return self._list(self.ready)

  def list_done(self) -> list[QueuedBundle]:
    return self._list(self.done)

  def _list(self, d: Path) -> list[QueuedBundle]:
    out: list[QueuedBundle] = []
    for p in sorted(d.iterdir()):
      if p.suffix != ".zst":
        continue
      try:
        stem = p.name
        unix_s, rest = stem.split("-", 1)
        bundle_id = rest[: -len(".jsonl.zst")]
        out.append(QueuedBundle(bundle_id, p, p.stat().st_size, int(unix_s)))
      except Exception:
        continue
    return out

  def mark_uploaded(self, bundle: QueuedBundle) -> None:
    dest = self.done / bundle.path.name
    os.replace(bundle.path, dest)
    self._enforce_quota()

  def drop(self, bundle: QueuedBundle) -> None:
    """Remove a bundle entirely — used by tests and corrupt-bundle handling."""
    try:
      bundle.path.unlink()
    except FileNotFoundError:
      pass

  # ----- maintenance ------------------------------------------------------
  def sweep(self) -> None:
    """Clean up partial writes from a prior process."""
    for p in self.staging.iterdir():
      try:
        p.unlink()
      except FileNotFoundError:
        pass

  def total_bytes(self) -> int:
    return sum(p.stat().st_size for d in (self.staging, self.ready, self.done)
               for p in d.iterdir() if p.is_file())

  def _enforce_quota(self) -> None:
    # Evict oldest done/ then oldest ready/ until under quota.
    def iter_candidates():
      for p in sorted(self.done.iterdir()):
        yield p
      for p in sorted(self.ready.iterdir()):
        yield p

    candidates = iter_candidates()
    while self.total_bytes() > self.quota_bytes:
      try:
        victim = next(candidates)
      except StopIteration:
        break
      try:
        victim.unlink()
      except FileNotFoundError:
        continue


class BundleWriter:
  """Context manager that writes zstd-compressed JSON Lines atomically."""

  def __init__(self, queue: BundleQueue, bundle_id: str, part_path: Path):
    self._queue = queue
    self.bundle_id = bundle_id
    self._part = part_path
    self._raw = open(part_path, "wb")
    if _HAVE_ZSTD:
      self._cctx = zstd.ZstdCompressor(level=queue._zstd_level)
      self._stream = self._cctx.stream_writer(self._raw)
      self._uncompressed = self._stream
    else:  # used by unit tests on machines without zstandard installed
      self._cctx = None
      self._stream = None
      self._uncompressed = self._raw
    self._bytes_written = 0
    self._closed = False
    self._sealed_path: Path | None = None

  def write_line(self, line: bytes) -> None:
    if self._closed:
      raise RuntimeError("writer closed")
    if not line.endswith(b"\n"):
      raise ValueError("line must end in newline")
    self._uncompressed.write(line)
    self._bytes_written += len(line)

  @property
  def bytes_written(self) -> int:
    return self._bytes_written

  def abort(self) -> None:
    if self._closed:
      return
    self._closed = True
    try:
      if self._stream is not None:
        self._stream.close()
      self._raw.close()
    finally:
      try:
        self._part.unlink()
      except FileNotFoundError:
        pass

  def seal(self) -> Path:
    if self._closed:
      assert self._sealed_path is not None
      return self._sealed_path
    self._closed = True
    if self._stream is not None:
      # End the zstd frame WITHOUT closing: stream_writer.close() also
      # closes the underlying file, and we still need to fsync it.
      self._stream.flush(zstd.FLUSH_FRAME)
    self._raw.flush()
    os.fsync(self._raw.fileno())
    self._raw.close()
    self._sealed_path = self._queue._seal(self.bundle_id, self._part)
    return self._sealed_path

  # context manager — seal on normal exit, abort on error
  def __enter__(self) -> "BundleWriter":
    return self

  def __exit__(self, exc_type, exc, tb) -> None:
    if exc_type is not None:
      self.abort()
    else:
      self.seal()
