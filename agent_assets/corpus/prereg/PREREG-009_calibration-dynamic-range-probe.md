+++
id = "PREREG-009"
title = "Run a calibration dynamic-range probe before confirmatory stages when calibration is uncertain"
severity = "warning"
applies_when = "has_uncertain_calibration = true"
source_check = "check_calibration_sources"
tags = ["prereg", "calibration", "dynamic-range", "probe"]
see_also = ["PREREG-006", "PREREG-001"]
+++

Before treating a newly built metric, score, or assay as a confirmatory decision gate, run an
explicit exploratory calibration probe (`stage_name = "calibration"` with `[calibrate]`) to
establish its baseline floor vs positive-control ceiling, polarity, working dynamic range,
saturation onset, and SNR/separation curve across rungs.

- Exploratory and calibrating runs are never blocked by `dynamic_range_mode = "uncertain"` or
  unestablished calibration, so probes can run freely first to characterize the measurement.
- Confirmatory stages (`validation`, `ablation`, `production`, `confirmatory`, `power`),
  `[benchmark]`, `[validation]`, and calibration-annotated legacy sidecars fail closed whenever
  `[calibration_gate]` or `[result_schema_meta.<col>].calibration_uncertain = true` lacks a
  valid, non-expired, non-hidden establishing probe run covering the target metric and convention.

**What to do.** Run a `stage_name = "calibration"` script declaring `baseline_floor_field`,
`positive_ceiling_field`, and/or `sweep_points_field`, inspect it with `bth calibration-summary
<run_id>`, and link the resulting run ID in `[calibration_gate].probe_run`.
