#!/usr/bin/env python3
"""Tell a TSS3 car from a TSS2 one by the CAN messages in a log.

Reads openpilot rlogs (needs openpilot on PYTHONPATH) or `candump -L` text files.
Prints IDs, sizes and rates only, never message contents.
"""
import argparse
import re
import sys
from collections import Counter, defaultdict

TSS3 = {0x08A: "CONTROL_REQUEST", 0x081: "CONTROL_RESULT", 0x030: "EPS_STATUS", 0x025: "STEER_ANGLE_SENSOR"}
TSS2 = {0x2E4: "STEERING_LKA", 0x191: "STEERING_LTA", 0x343: "ACC_CONTROL", 0x260: "STEER_TORQUE_SENSOR", 0x1D2: "PCM_CRUISE"}
CANDUMP = re.compile(r"\((\d+\.\d+)\)\s+(\S+)\s+([0-9A-Fa-f]+)(##[0-9A-Fa-f]|#)([0-9A-Fa-f]*)")


def read_candump(path):
  with open(path, encoding="utf-8", errors="replace") as f:
    for line in f:
      m = CANDUMP.match(line.strip())
      if m:
        yield float(m[1]), m[2], int(m[3], 16), len(m[5]) // 2


def read_rlog(path):
  try:
    from openpilot.tools.lib.logreader import LogReader
  except ImportError:
    sys.exit("Reading an rlog needs openpilot. Run this inside an openpilot checkout, or use a candump -L file.")
  for msg in LogReader(path):
    try:
      if msg.which() != "can":
        continue
    except Exception:  # message type newer than this openpilot
      continue
    for c in msg.can:
      if c.src < 128:  # higher numbers are echoes of frames openpilot sent
        yield msg.logMonoTime * 1e-9, str(c.src), c.address, len(c.dat)


def scan(frames):
  count, size, start, end = Counter(), defaultdict(int), None, None
  for t, bus, addr, length in frames:
    start = t if start is None else min(start, t)
    end = t if end is None else max(end, t)
    count[bus, addr] += 1
    size[bus, addr] = max(size[bus, addr], length)
  return count, size, (end - start) if count else 0.0


def verdict(size):
  sizes = defaultdict(set)
  for (_, addr), length in size.items():
    sizes[addr].add(length)
  tss3 = all(32 in sizes[a] for a in (0x08A, 0x030))
  tss2 = [a for a in TSS2 if a in sizes]
  if tss3 and not tss2:
    return "TSS3"
  if tss2 and not tss3:
    return "TSS2 or older"
  if tss3:
    return "unclear: both TSS3 and TSS2 messages found"
  return "unclear: neither found. Was the car on, and is the harness on the right network?"


def main():
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("log")
  parser.add_argument("--all", action="store_true", help="list every message")
  args = parser.parse_args()

  with open(args.log, "rb") as f:
    first_line = f.readline(200)
  is_text = CANDUMP.match(first_line.decode("ascii", errors="replace").strip()) is not None
  count, size, duration = scan(read_candump(args.log) if is_text else read_rlog(args.log))
  if not count:
    sys.exit("No CAN messages found.")

  print(f"{duration:.0f} s, {len(count)} different messages")
  names = {**TSS3, **TSS2}
  for (bus, addr), n in sorted(count.items()):
    if args.all or addr in names:
      print(f"  bus {bus}  0x{addr:03X}  {size[bus, addr]:2d} bytes  {n / duration if duration else 0:6.1f} Hz  {names.get(addr, '')}")
  print("Result:", verdict(size))


if __name__ == "__main__":
  main()
