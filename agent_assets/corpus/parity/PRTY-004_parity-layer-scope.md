+++
id = "PRTY-004"
title = "Scope parity claims to the architectural layer actually tested"
severity = "warning"
applies_when = "has_parity = true"
source_check = "check_parity_layer_scope"
tags = ["parity", "scope", "layer", "claims"]
see_also = ["PRTY-001", "PRTY-003"]
+++

A parity number is only as wide as the layer it called. When a parity sidecar sets
`[parity].layer_under_test` to a narrow unit (`"kernel"`, `"module"`, or `"model"`), claiming or
concluding equivalence across broader CLI, runner, pipeline, or campaign behavior is invalid.

Wrapper code, CLI option plumbing, argument translation, pre/post-processing, and stage wiring
outside the tested kernel or module frequently introduce bugs or semantic mismatches that unit-layer
parity checks never exercise.

**What to do.**

1. Set `[parity].layer_under_test` honestly (`"kernel"`, `"module"`, `"model"`, `"pipeline"`,
   `"api"`, or `"cli"`) in non-record parity sidecars.
2. Keep sidecar hypotheses, outcomes, and claim `code_paths` / `[confounds.reference_parity]` scoped
   to that layer unless an end-to-end `"cli"` or `"pipeline"` parity run also verifies the wrapper
   boundary.
