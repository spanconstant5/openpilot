"""Route-learning: 2-layer AV-friendly road scoring.

Layer 1 — OSM priors from a local offline seeder (``osm_seed.py``).
Layer 2 — on-car driven observations (``aggregator`` + ``queue``).
Merge  — evidence-weighted blend with count-dependent decay (``merge``).
"""
from .aggregator import Aggregator, Observation
from .merge import (BlendedFactor, PriorEvidence, VisitEvidence, blend,
                    canonical_segment_key_osm, canonical_segment_key_pmtiles)
from .bundle_queue import BundleQueue, BundleWriter, QueuedBundle
from .schema import (AlertCategory, BundleHeader, DisengageSource, FactorPrior,
                     ManeuverType, OSM_SOURCEABLE_FACTORS, RouteMode,
                     SCHEMA_NAME, SCHEMA_VERSION, SchemaError, SegmentId,
                     SegmentVisit, TimeBucket, WayPrior,
                     content_sha256, derive_device_id,
                     encode_header_line, encode_prior_line, encode_record_line)

__all__ = [
  "Aggregator", "Observation", "BundleQueue", "BundleWriter", "QueuedBundle",
  "AlertCategory", "BundleHeader", "DisengageSource", "FactorPrior",
  "ManeuverType", "OSM_SOURCEABLE_FACTORS", "RouteMode", "SCHEMA_NAME",
  "SCHEMA_VERSION", "SchemaError", "SegmentId", "SegmentVisit", "TimeBucket",
  "WayPrior", "content_sha256", "derive_device_id", "encode_header_line",
  "encode_prior_line", "encode_record_line",
  "BlendedFactor", "PriorEvidence", "VisitEvidence", "blend",
  "canonical_segment_key_osm", "canonical_segment_key_pmtiles",
]
