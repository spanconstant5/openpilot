"""Queue atomicity, quota eviction, and reboot recovery (stdlib unittest)."""
from __future__ import annotations

import base64
import os
import tempfile
import unittest
from pathlib import Path

from openpilot.selfdrive.navigation.route_learning.bundle_queue import (
  BundleQueue, DEFAULT_QUOTA_BYTES,
)


class _TempRoot:
  def __enter__(self):
    self._td = tempfile.TemporaryDirectory()
    return Path(self._td.name)
  def __exit__(self, *a):
    self._td.cleanup()


class TestQueue(unittest.TestCase):
  def test_sealed_bundle_appears_in_ready(self):
    with _TempRoot() as root:
      q = BundleQueue(root)
      bid = q.new_bundle_id()
      with q.open_writer(bid) as w:
        w.write_line(b"hello\n")
      ready = q.list_ready()
      self.assertEqual(len(ready), 1)
      self.assertEqual(ready[0].bundle_id, bid)
      # Regression: with zstandard present, seal() used to close the file
      # before fsync.  The sealed bundle must decompress to what was written.
      data = ready[0].path.read_bytes()
      try:
        import zstandard
      except ImportError:
        self.assertEqual(data, b"hello\n")
      else:
        with zstandard.ZstdDecompressor().stream_reader(__import__("io").BytesIO(data)) as r:
          self.assertEqual(r.read(), b"hello\n")
      self.assertGreater(ready[0].size, 0)

  def test_aborted_write_leaves_no_ready_file(self):
    with _TempRoot() as root:
      q = BundleQueue(root)
      w = q.open_writer(q.new_bundle_id())
      w.write_line(b"partial\n")
      w.abort()
      self.assertEqual(q.list_ready(), [])
      q2 = BundleQueue(root)
      self.assertEqual(q2.total_bytes(), 0)

  def test_reboot_recovery_sweeps_stale_part_files(self):
    with _TempRoot() as root:
      q = BundleQueue(root)
      w = q.open_writer(q.new_bundle_id())
      w.write_line(b"half a record\n")
      # Simulate a crash: close the streams but DO NOT rename to ready/
      if w._stream is not None:
        w._stream.close()
      w._raw.close()
      w._closed = True
      stale = list((root / "staging").iterdir())
      self.assertTrue(stale and stale[0].name.endswith(".part"))

      # Next boot sweeps staging clean
      BundleQueue(root)
      self.assertEqual(list((root / "staging").iterdir()), [])

  def test_mark_uploaded_moves_to_done(self):
    with _TempRoot() as root:
      q = BundleQueue(root)
      with q.open_writer(q.new_bundle_id()) as w:
        w.write_line(b"x\n")
      q.mark_uploaded(q.list_ready()[0])
      self.assertEqual(q.list_ready(), [])
      self.assertEqual(len(q.list_done()), 1)

  def test_quota_evicts_done_before_ready(self):
    # Incompressible payloads (~450 B even after zstd) so the 1 KiB quota is
    # really exceeded whether or not zstandard is installed.
    def payload() -> bytes:
      return base64.b64encode(os.urandom(450)) + b"\n"
    with _TempRoot() as root:
      q = BundleQueue(root, quota_bytes=1024)
      with q.open_writer(q.new_bundle_id()) as w:
        w.write_line(payload())
      q.mark_uploaded(q.list_ready()[0])
      with q.open_writer(q.new_bundle_id()) as w:
        w.write_line(payload())
      with q.open_writer(q.new_bundle_id()) as w:
        w.write_line(payload())
      # The done/ copy should be gone; a ready/ bundle should remain.
      self.assertEqual(q.list_done(), [])
      self.assertGreaterEqual(len(q.list_ready()), 1)
      self.assertLessEqual(q.total_bytes(), q.quota_bytes + 400)

  def test_newline_required(self):
    with _TempRoot() as root:
      q = BundleQueue(root)
      with self.assertRaises(ValueError):
        with q.open_writer(q.new_bundle_id()) as w:
          w.write_line(b"no trailing newline")


if __name__ == "__main__":
  unittest.main()
