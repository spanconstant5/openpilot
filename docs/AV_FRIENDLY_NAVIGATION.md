# AV-friendly navigation pilot

This branch adds three route styles to Navigate on openpilot:

- **Fastest** keeps the stock minimum-ETA choice.
- **Blended** may spend a small, bounded amount of ETA on an easier route.
- **Chill** may spend more of that bounded budget to remain on highways and main roads.

The initial evaluation area is Cook County and the Illinois collar counties
(DuPage, Kane, Lake, McHenry and Will), Milwaukee/Racine/Kenosha Counties in
Wisconsin, and Midland County, Michigan. The scoring code is not geofenced;
outside these areas it still fails safely to the fastest provider route, but
its tuning has not yet been validated there.

## What “AV friendly” means

The selector reports a 0–100 score and an evidence confidence. Unknown inputs
reduce confidence instead of being assumed good. The factor weights are:

| Factor | Weight | Desired evidence |
| --- | ---: | --- |
| Road layout | 22% | Limited-access/divided roads, road class, lanes, curvature and shoulder |
| Lane markings | 20% | Persistent lane-line confidence by road segment, day/night and weather |
| Traffic control | 15% | Prefer predictable signals over frequent stop signs or uncontrolled crossings |
| Maneuver simplicity | 12% | Fewer turns, especially unprotected left turns and U-turns |
| Lane-change simplicity | 10% | Fewer close merges, forks, exits and multi-lane positioning events |
| Historical reliability | 15% | Low intervention, disengagement, steer saturation and critical-alert rates |
| Dynamic conditions | 6% | Construction, closures, unusual geometry, weather and current traffic behavior |

Today, road layout comes from the OSM/Protomaps basemap already used by
`mapsd`; maneuver and lane-change complexity come from the route provider.
The other factors remain explicitly missing until there is real evidence.

## Selection rules

Mapbox remains the route generator. Blended and Chill request alternatives,
then rank only alternatives inside a strict ETA envelope. Blended currently
allows at most 12% extra time (capped at five minutes); Chill allows at most
25% (capped at fifteen minutes). The first and last neighborhood portions are
not penalized, allowing the route to reach the nearest sensible artery and the
actual destination.

If alternative routing, map tiles, or scoring fail, `navd` selects a valid
route using ETA and maneuver evidence. Fastest does not initialize the map
scorer and retains the stock request path.

## Evidence roadmap

The next data collector should aggregate by short, direction-aware road
segments rather than storing raw video:

1. Lane-line probability/standard deviation and model path uncertainty.
2. Driver brake/steering takeovers, cancel presses and disengagement reason.
3. Steering saturation, control lag and recurring CAN/signer/harness alerts.
4. Stop-sign, signal, construction and lane-count metadata from OSM or a
   licensed provider.
5. Time-of-day traffic complexity and weather, with decay so old incidents do
   not permanently poison a road.

Only observations with sufficient sample count should affect routing. Every
selected route logs its factor breakdown, missing factors and confidence so a
bad choice can be explained and retuned. The latest selected route and all
eligible candidates are also stored as JSON in the `NavRouteScore` parameter
for diagnostic collection without requiring raw video.
