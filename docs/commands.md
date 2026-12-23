# The TSS3 command message

## `0x08A` CONTROL_REQUEST

Sent by the forward camera, 32 bytes at 40 Hz. One message carries steering, gas/brake, emergency braking and cruise state.

| Signal | Meaning |
|---|---|
| `LATERAL_REQUEST_PINION_ANGLE` | Requested steering angle. One count is 1024/17870 of a degree, about 0.0573° |
| `LATERAL_REQUEST_ID` | Which feature is steering, see below. 0 is none |
| `LATERAL_ASSIST_GAIN` | How firmly to steer, 0 to 1. The stock camera sent 1.0 or 0, and not simply by whether lane assist was on. The port sends 1.0 while steering and 0.5 otherwise |
| `LONGITUDINAL_REQUEST_ACCEL_UPPER` / `_LOWER` | Requested acceleration in 0.001 m/s² steps |
| `LONGITUDINAL_REQUEST_ID_UPPER` | Which feature wants gas or brake. 11 with cruise engaged, 0 when idle |
| `LONGITUDINAL_ALLOCATION_METHOD_UPPER` | 0 engine only, 1 and 2 engine and brake, 3 brake only |
| `CRUISE_OPERATING_LATCH` | Cruise is engaged |
| `SET_SPEED` | In km/h |
| `PCS_BRAKE_REQUEST` | Emergency braking |
| `DELAYED_HOLD_STATE` | Holding at a stop |
| `REQUEST_SEQUENCE` | Goes up by 1 each frame, 0 to 63, then wraps |
| `MSG_CNT_LOWER`, `RESET_FLAG`, `AUTHENTICATOR` | The signature, in the last 4 bytes |

Steering feature IDs: 1 emergency steering, 4 lane departure, 10 hands-off lane tracing, 11 lane tracing, 18 and 19 driving assist, 25 autopark, 27 remote parking.

There is no steering torque command in this message.

`LONGITUDINAL_REQUEST_ID_UPPER` 17 with brake-only allocation also appeared briefly while cruise was off. Its meaning is unknown.

## `0x081` CONTROL_RESULT

The car's answer, 32 bytes at 33 Hz. Use this to check whether a command was accepted.

| Signal | Meaning |
|---|---|
| `LATERAL_RESULT_ID` | The steering feature being obeyed. It should match your request; 0 means none |
| `LONGITUDINAL_RESULT_ID` | The same for gas/brake. 63 when idle |
| `REQUEST_LOSS` | No valid `0x08A` is arriving |

**Look at this message before you believe a steering test.** The car moving the way you asked is not proof, because the stock system usually wants the same thing.

## Signing (SecOC)

- The last 4 bytes of `0x08A` hold two message-counter bits, two reset-counter bits and a 28-bit signature.
- `0x00F` is the sync message, 10 times a second. It carries the trip counter and reset counter that go into each signature.
- The reset counter steps about every 300 ms. A frame signed before a step and sent after it is out of date and can be refused, so send signed frames promptly.
- Changing any byte breaks the signature.

SecOC on TSS2 cars works in a similar way but signs 4 bytes of data. Here it covers 28.

## Timing and limits

From the port's code and comments, not measured separately:

- About 90 ms without a valid `0x08A` sets `REQUEST_LOSS`.
- If that lasts about 1 second, the car latches a cruise fault until it is restarted.
- The EPS limits lane-tracing requests to ±1745 counts, which is 100° at the steering wheel. That rules out tight low-speed turns.
- The EPS allows a change of 78 counts (4.5°) per sequence step. The port stays at half of that.

## Emergency braking

The stock system's emergency braking uses this same message. Anything that replaces `0x08A` must let the camera's own emergency braking frames through, or it will disable that feature.
