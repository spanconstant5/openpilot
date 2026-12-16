#!/usr/bin/env python3
# simple pandad wrapper that updates the panda first
import os
import usb1
import time
import signal
import subprocess
from pathlib import Path

from panda import Panda, PandaDFU, PandaProtocolMismatch, FW_PATH
from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.system.hardware import HARDWARE
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.pandad.signals import PANDA_RECOVERY_SIGNAL


# Cooperative handoff for short-lived direct-Panda tools. SIGWINCH is ignored
# by an unmodified wrapper, so a mismatched kit fails closed.
DIRECT_PANDA_LEASE_SIGNAL = signal.SIGWINCH
DIRECT_PANDA_LEASE_PATH = Path("/tmp/openpilot-pandad-direct-lease")
DIRECT_PANDA_LEASE_READY_PATH = Path("/tmp/openpilot-pandad-direct-ready")
TSS3_ORACLE_HANDOFF_EXIT_CODE = 42
TSS3_ORACLE_LEASE_WAIT_SECONDS = 1.0


def _active_direct_panda_lease() -> str | None:
  try:
    lease = DIRECT_PANDA_LEASE_PATH.read_text(encoding="utf-8").strip()
    pid_text, token = lease.split(" ", 1)
    if not token:
      raise ValueError("empty direct-Panda lease token")
    os.kill(int(pid_text), 0)
    return lease
  except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
    DIRECT_PANDA_LEASE_PATH.unlink(missing_ok=True)
    DIRECT_PANDA_LEASE_READY_PATH.unlink(missing_ok=True)
    return None


def _publish_direct_panda_lease_ready(lease: str) -> None:
  tmp = DIRECT_PANDA_LEASE_READY_PATH.with_name(f".{DIRECT_PANDA_LEASE_READY_PATH.name}.{os.getpid()}")
  tmp.write_text(lease + "\n", encoding="utf-8")
  os.replace(tmp, DIRECT_PANDA_LEASE_READY_PATH)


def _wait_for_direct_panda_lease(timeout: float) -> str | None:
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    lease = _active_direct_panda_lease()
    if lease is not None:
      return lease
    time.sleep(0.005)
  return _active_direct_panda_lease()


def get_expected_signature(panda: Panda) -> bytes:
  try:
    fn = os.path.join(FW_PATH, panda.get_mcu_type().config.app_fn)
    return Panda.get_signature_from_firmware(fn)
  except Exception:
    cloudlog.exception("Error computing expected signature")
    return b""

def flash_panda(panda_serial: str) -> Panda:
  try:
    panda = Panda(panda_serial)
  except PandaProtocolMismatch:
    cloudlog.warning("detected protocol mismatch, reflashing panda")
    HARDWARE.recover_internal_panda()
    raise

  fw_signature = get_expected_signature(panda)
  internal_panda = panda.is_internal()

  panda_version = "bootstub" if panda.bootstub else panda.get_version()
  panda_signature = b"" if panda.bootstub else panda.get_signature()
  cloudlog.warning(f"Panda {panda_serial} connected, version: {panda_version}, signature {panda_signature.hex()[:16]}, expected {fw_signature.hex()[:16]}")

  if panda.bootstub or panda_signature != fw_signature:
    cloudlog.info("Panda firmware out of date, update required")
    panda.flash()
    cloudlog.info("Done flashing")

  if panda.bootstub:
    bootstub_version = panda.get_version()
    cloudlog.info(f"Flashed firmware not booting, flashing development bootloader. {bootstub_version=}, {internal_panda=}")
    if internal_panda:
      HARDWARE.recover_internal_panda()
    panda.recover(reset=(not internal_panda))
    cloudlog.info("Done flashing bootstub")

  if panda.bootstub:
    cloudlog.info("Panda still not booting, exiting")
    raise AssertionError

  panda_signature = panda.get_signature()
  if panda_signature != fw_signature:
    cloudlog.info("Version mismatch after flashing, exiting")
    raise AssertionError

  return panda


def main() -> None:
  process = None
  do_exit = False
  direct_lease_requested = False
  recovery_requested = False

  # signal pandad to close the relay and exit
  def signal_handler(signum, frame):
    cloudlog.info(f"Caught signal {signum}, exiting")
    nonlocal do_exit
    do_exit = True
    if process is not None:
      process.send_signal(signal.SIGINT)

  def direct_lease_signal_handler(signum, frame):
    nonlocal direct_lease_requested
    lease = _active_direct_panda_lease()
    if lease is None:
      cloudlog.warning("Ignoring direct-Panda lease signal without a live lease")
      return
    direct_lease_requested = True
    cloudlog.info(f"Direct-Panda lease requested: {lease}")
    if process is not None and process.poll() is None:
      process.send_signal(signal.SIGINT)

  def recovery_signal_handler(signum, frame):
    nonlocal recovery_requested
    recovery_requested = True
    cloudlog.warning("Passive Panda health watchdog requested a communication-stack recovery")
    if process is not None and process.poll() is None:
      process.send_signal(signal.SIGINT)

  def hold_direct_panda_lease(lease: str) -> None:
    cloudlog.info(f"Direct-Panda lease ready: {lease}")
    _publish_direct_panda_lease_ready(lease)
    try:
      while not do_exit and _active_direct_panda_lease() == lease:
        time.sleep(0.05)
    finally:
      try:
        if DIRECT_PANDA_LEASE_READY_PATH.read_text(encoding="utf-8").strip() == lease:
          DIRECT_PANDA_LEASE_READY_PATH.unlink(missing_ok=True)
      except FileNotFoundError:
        pass
    cloudlog.info(f"Direct-Panda lease released: {lease}")

  signal.signal(signal.SIGINT, signal_handler)
  signal.signal(signal.SIGTERM, signal_handler)
  signal.signal(DIRECT_PANDA_LEASE_SIGNAL, direct_lease_signal_handler)
  signal.signal(PANDA_RECOVERY_SIGNAL, recovery_signal_handler)

  count = 0
  first_run = True
  params = Params()
  no_internal_panda_count = 0

  while not do_exit:
    try:
      lease = _active_direct_panda_lease()
      if direct_lease_requested or lease is not None:
        direct_lease_requested = False
        if lease is not None:
          hold_direct_panda_lease(lease)
        continue

      count += 1
      cloudlog.event("pandad.flash_and_connect", count=count)
      params.remove("PandaSignatures")

      # Handle missing internal panda
      if no_internal_panda_count > 0:
        if no_internal_panda_count == 3:
          cloudlog.info("No pandas found, putting internal panda into DFU")
          HARDWARE.recover_internal_panda()
        else:
          cloudlog.info("No pandas found, resetting internal panda")
          HARDWARE.reset_internal_panda()
        time.sleep(3)  # wait to come back up

      # Flash all Pandas in DFU mode
      dfu_serials = PandaDFU.list()
      if len(dfu_serials) > 0:
        for serial in dfu_serials:
          cloudlog.info(f"Panda in DFU mode found, flashing recovery {serial}")
          PandaDFU(serial).recover()
        time.sleep(1)

      panda_serials = Panda.list()
      if len(panda_serials) == 0:
        no_internal_panda_count += 1
        continue

      cloudlog.info(f"{len(panda_serials)} panda(s) found, connecting - {panda_serials}")

      # Flash pandas
      pandas: list[Panda] = []
      for serial in panda_serials:
        pandas.append(flash_panda(serial))

      # Ensure internal panda is present if expected
      internal_pandas = [panda for panda in pandas if panda.is_internal()]
      if HARDWARE.has_internal_panda() and len(internal_pandas) == 0:
        cloudlog.error("Internal panda is missing, trying again")
        no_internal_panda_count += 1
        continue
      no_internal_panda_count = 0

      # sort pandas to have deterministic order
      # * the internal one is always first
      # * then sort by hardware type
      # * as a last resort, sort by serial number
      pandas.sort(key=lambda x: (not x.is_internal(), x.get_type(), x.get_usb_serial()))
      panda_serials = [p.get_usb_serial() for p in pandas]

      # log panda fw versions
      params.put("PandaSignatures", b','.join(p.get_signature() for p in pandas))

      for panda in pandas:
        # check health for lost heartbeat
        health = panda.health()
        if health["heartbeat_lost"]:
          params.put_bool("PandaHeartbeatLost", True)
          cloudlog.event("heartbeat lost", deviceState=health, serial=panda.get_usb_serial())
        if health["som_reset_triggered"]:
          params.put_bool("PandaSomResetTriggered", True)
          cloudlog.event("panda.som_reset_triggered", health=health, serial=panda.get_usb_serial())

        if first_run:
          # reset panda to ensure we're in a good state
          cloudlog.info(f"Resetting panda {panda.get_usb_serial()}")
          panda.reset(reconnect=True)

      for p in pandas:
        p.close()
    # TODO: wrap all panda exceptions in a base panda exception
    except (usb1.USBErrorNoDevice, usb1.USBErrorPipe):
      # a panda was disconnected while setting everything up. let's try again
      cloudlog.exception("Panda USB exception while setting up")
      continue
    except PandaProtocolMismatch:
      cloudlog.exception("pandad.protocol_mismatch")
      continue
    except Exception:
      cloudlog.exception("pandad.uncaught_exception")
      continue

    if recovery_requested:
      # a request that arrived during setup: set up again, with the panda reset
      recovery_requested = False
      first_run = True
      continue

    first_run = False

    # run pandad with all connected serials as arguments
    os.environ['MANAGER_DAEMON'] = 'pandad'
    process = subprocess.Popen(["./pandad", *panda_serials], cwd=os.path.join(BASEDIR, "selfdrive/pandad"))
    returncode = process.wait()
    process = None
    if do_exit:
      break

    if recovery_requested:
      recovery_requested = False
      # reset the panda on the next pass (the startup path), without rebooting AGNOS
      first_run = True
      continue

    lease = _active_direct_panda_lease()
    if returncode == TSS3_ORACLE_HANDOFF_EXIT_CODE and lease is None:
      # Native pandad publishes its marker just before the auto daemon creates
      # the lease. Bridge that bounded race without resetting Panda.
      lease = _wait_for_direct_panda_lease(TSS3_ORACLE_LEASE_WAIT_SECONDS)
    if direct_lease_requested or lease is not None:
      direct_lease_requested = False
      if lease is not None:
        hold_direct_panda_lease(lease)
      continue
    if returncode == TSS3_ORACLE_HANDOFF_EXIT_CODE:
      cloudlog.error("TSS3 oracle catcher exited for handoff, but no cooperative Panda lease arrived")


if __name__ == "__main__":
  main()
