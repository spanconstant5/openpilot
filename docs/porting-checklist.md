# Porting checklist

Do the reading steps first. They need no signing and send nothing to the car.

1. **Confirm it is TSS3.** Run `tools/scan_log.py` on a log.
2. **Find your networks.** Look for `0x030` (main), 64-byte `0x180` (radar) and `0x3F6` (blind spot). Don't copy bus numbers from another car: they change with the harness.
3. **Check your hardware can receive CAN FD.** The radar network uses frames of up to 64 bytes.
4. **Record a baseline drive with everything stock.** Include cruise on and off, lane assist on and off, each cruise button, each gear, doors, belts and both turn signals.
5. **Decode with the DBC** and compare each signal with what you did.
6. **Check hybrid against gas.** The gear message and the cruise buttons differ.
7. **Measure the steering ratio.** Don't copy it from the TSS2 version of the car. The Corolla's TSS2 value is 13.9, while the 2025 Corolla Hybrid measured about 15.3.
8. **Collect firmware versions for the fingerprint.** On the 2025 Corolla Hybrid these ECUs answer: engine `0x700`, EPS `0x7A1`, brakes `0x7B0`, camera `0x792`, radar `0x750` sub-address `0x0F`. On TSS2 the camera is usually at `0x750` sub-address `0x6D`.
9. **Only then consider control.** That needs valid signatures, a harness that can stop the camera's own `0x08A`, panda safety rules for the new message, and a way to pass emergency braking through.

## Dead ends

- **Writing to `0x160`.** Its acceleration field follows what the car does, so it looks like the command. On a 2025 Corolla Hybrid, replacing it did not control the car: when our value and the camera's differed, the car mostly followed the camera. The real command is `0x08A`.
- **Judging control by correlation.** Compare moments where your request and the stock request disagree, and check `0x081`.
- **Sending `0x08A` alongside the camera.** Two senders conflict. The camera's copy has to be blocked first.
- **Using TSS2 steering messages.** `0x2E4`, `0x191` and `0x131` are not on this car.

## Still unknown

- The `UNKNOWN` fields in `0x08A`
- `0x24D` button layout on the gas Corolla
- Radar network messages `0x186` to `0x18C`, `0x200`, `0x201`, `0x230` and `0x1A0`
- How far the Corolla findings carry over to other TSS3 cars

Corrections and logs from other TSS3 cars are welcome.
