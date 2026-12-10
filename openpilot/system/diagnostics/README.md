# Persistent archive and extended harness diagnostics

## Optional Panda communication recovery

**Panda Communication Auto-Recovery (Experimental)** is a separate, default-off
Developer toggle. It samples existing Panda/CAN health at 1 Hz and never sends a
CAN probe. After three consecutive unhealthy samples, it waits for openpilot to
be disengaged and car/GPS speed to confirm the vehicle is stopped, then asks the
managed `pandad` wrapper to run its normal reset/recover path. It does not reboot
AGNOS or re-engage controls. Recovery attempts are intentionally not limited by
an ignition cycle because hybrid sleep/wake detection is unreliable; a 60-second
retry cooldown prevents a tight reset loop. Every attempt is emitted to the normal
logs for later correlation. Persistent failures still require physical harness
repair or replacement.

Enable **Persistent diagnostic archive** in **Settings → Developer**. While it
is enabled, `diagnosticd` retains the existing loggerd artifacts (including
rlogs, qlogs, and camera files) plus system logs under `/data/diagnostics`.
It also creates `/data/diagnostics/harness/harness_trace.jsonl`, a compact,
derived trace that openpilot does not normally produce.

The harness trace records CAN0/CAN2 message inventories and rates, Toyota TSS3
camera-versus-chassis marker evidence, exact payload mirroring, bus silence and
recovery, every received/transmitted `0x081`, `0x08A`, `0x777`, `0x7A1`, and
`0x7A9` frame, decoded `0x08A` lateral request IDs, and Panda harness/safety/CAN
health changes. It is receive-only: it does not open the Panda, transmit CAN,
or operate the relay. Trace files rotate at 32 MiB with eight retained files.

The archive uses hard links when the source and archive share a filesystem, so
the retained rlogs are not a second physical copy. It falls back to copying
only across filesystems. Archiving pauses before free space falls below 8 GiB
or 10 percent. Existing retained captures are never automatically deleted.

On a phone connected to the same local network, open:

    http://<comma-ip>:8089

The read-only page exposes `/data/diagnostics` and Start's
`/data/signer-start` reports. The server runs only while the toggle is enabled
and rejects non-private client addresses. Logs and video may contain sensitive
data; disable the toggle when access is not needed.

Useful on-device commands:

    python3 -m openpilot.system.diagnostics.diagnosticd --status
    python3 -m openpilot.system.diagnostics.diagnosticd --once
