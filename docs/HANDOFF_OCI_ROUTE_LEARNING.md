# Handoff: OCI route-learning uploader

Date: 2026-12-10
Branch: `spanconstant5/openpilot:nav`
Baseline commit: `a90c6b6026` (`navigation: add explainable AV-friendly route modes`)

## Goal

Build a small, privacy-conscious learning loop for one comma/car. During normal
drives it should produce compact AV-route evidence, queue it locally, and upload
it to the user's OCI runtime. The user can periodically ask an agent to download
new bundles and recalibrate the explainable route scorer.

This is **not** a full-log or video uploader and should not initially train an
opaque model.

## Existing navigation work

- `openpilot/selfdrive/navigation/av_route.py`: Fastest/Blended/Chill scoring,
  confidence, missing-evidence handling, and `SupplementalEvidenceProvider` seam.
- `openpilot/selfdrive/navigation/navd.py`: selects candidates and writes the
  selected/candidate JSON report to `NavRouteScore`; also emits
  `navd.route_selected` to `cloudlog`.
- `docs/AV_FRIENDLY_NAVIGATION.md`: score definition, weights, current inputs,
  pilot geography, and validation policy.
- `openpilot/system/loggerd/uploader.py`: useful queue/network behavior reference,
  but do not modify the stock comma uploader or send learning data to comma.

The branch has passed the VM navigation suite (61 tests), a real local HTTP
PMTiles/navigation pipeline test, lint, params generation, and a `navd` boot
smoke test.

## Scope for v1

1. Add `route_learningd`, preferably under
   `openpilot/selfdrive/navigation/route_learning/`, as a separate managed process.
2. Subscribe only to services needed to derive compact observations. Start with:
   `carState`, `controlsState`, `onroadEvents`, `modelV2`, `navInstruction`,
   `navRoute`, `liveLocationKalman`, and `carControl` where available.
3. Read `NavRouteScore` and associate events with a directional OSM segment.
   Reuse the existing Protomaps map-matching facilities; do not add a second map
   provider.
4. Aggregate locally instead of copying rlogs. Suggested per-segment fields:
   schema/scorer version, software commit, pseudonymous device ID, OSM way/segment
   ID, direction, coarse time bucket, sample count, route mode, planned score and
   confidence, lane-line/model-confidence summaries, takeover/disengagement counts,
   alert categories, steering saturation, route deviation, unusually low-speed
   behavior, and observed maneuver type.
5. Never include video, raw camera frames, audio, VIN, exact destination, or an
   entire timestamped GPS trace. Exact location may exist briefly for map matching;
   persist the matched directional segment instead.
6. Write atomic, compressed `.jsonl.zst` bundles to a dedicated queue such as
   `/data/media/0/route_learning/queue`. Use a small hard quota (start at 250 MiB),
   oldest-first deletion after successful upload, and retain failed items.
7. Upload only when offroad and on unmetered Wi-Fi. Provide a persistent toggle,
   default **off**, plus status/last-success text. Backoff with jitter and resume
   safely after reboot or lost connectivity.

## OCI contract

Keep the server intentionally small:

- `POST /v1/bundles` with a zstd body, schema version, content SHA-256, bundle ID,
  and software commit headers.
- Per-device revocable token stored in Params; TLS required. Do not embed OCI
  credentials or an Object Storage pre-authenticated URL in the repository.
- OCI endpoint verifies size, hash, schema, and replay ID, then stores the original
  object in a private Object Storage bucket partitioned by schema/date/device.
- Return success only after durable storage. Server should support idempotent
  retries by bundle ID.
- Add lifecycle expiration for raw bundles after aggregation; keep only the small
  directional segment table long-term.

Prefer a minimal OCI API Gateway + Function/Container Instance + private Object
Storage bucket. Direct presigned upload is also acceptable if short-lived URLs are
issued by an authenticated endpoint.

## Retraining/recalibration tool

Add a host-side script, not an on-car trainer. It should:

1. Fetch only unseen OCI objects and verify hash/schema.
2. Aggregate by directional road segment with recency decay.
3. Distinguish explicit cancel/brake/driver input from system-critical handoffs.
4. Require minimum samples and emit confidence; never infer missing evidence as
   good.
5. Fit or tune interpretable weights first, compare against the checked-in baseline,
   and output a reviewable report showing route-choice changes and regressions.
6. Produce a versioned score artifact/commit only after tests pass. Do not let the
   comma consume an automatically trained artifact without review.

## Tests and acceptance

- Unit tests for aggregation, privacy-field allowlist, atomic queue writes, quota,
  retries/idempotency, metered/onroad blocking, and corrupt bundle rejection.
- Local fake OCI HTTP server integration test covering upload, retry, hash failure,
  and reboot recovery.
- Replay/synthetic drive test proving a cancel or brake is not automatically labeled
  as a navigation failure.
- Verify no camera/video data or exact destination/GPS trace appears in a bundle.
- VM build/process smoke test before comma deployment.
- First comma test should be offroad, then one short known route, with the uploader
  toggle easy to disable.

## Non-goals / cautions

- Do not upload all qlogs/rlogs; they are larger, less private, and unnecessary for
  this loop.
- Do not modify steering, signer, Panda safety, AGNOS, or Toyota oracle code.
- Do not make routing depend on OCI availability.
- Do not call the result “trained” or “stable” without a held-out route comparison;
  retain Fastest and the original score database as fallbacks.

## Suggested delivery split

1. On-car aggregator + local queue and tests.
2. OCI receiver/storage deployment template and fake-server integration test.
3. Off-car aggregation/recalibration/report tool.
4. UI toggle/status, VM validation, then cautious comma pilot.
