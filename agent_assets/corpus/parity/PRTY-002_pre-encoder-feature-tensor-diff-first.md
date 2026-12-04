+++
id = "PRTY-002"
title = "Compare pre-encoder feature tensors (E, V, E_idx) before downstream activations"
severity = "info"
applies_when = "has_parity = true"
source_check = "check_parity_preencoder_feature_diff"
tags = ["parity", "features", "tensors", "debugging"]
see_also = ["PRTY-001", "PRTY-003"]
+++

When debugging or verifying parity between a reimplementation and a reference model, compare the
**pre-encoder input and feature tensors** (`E`, `V`, `E_idx` — edge features, node features,
neighbor indices, and coordinate/chain/residue masks) as **Step 0** before comparing downstream
encoder/decoder activations, logits, or sampling KL/JSD.

Downstream activation divergences and sampling discrepancies conflate input-graph construction
differences (chain breaks, residue offsets, missing-atom masks, ligand context, neighbor-list
tie-breaking) with model-layer differences. Comparing `(E, V, E_idx)` first isolates featurization
and graph-construction bugs immediately.

**What to do.**

1. Add a Step 0 pre-encoder tensor diff check asserting numeric agreement on `(E, V, E_idx)` (and
   masks/coordinates) on identical inputs before running downstream activation or sampling checks.
2. Record that Step 0 feature-diff check in the sidecar's `verification`, `notes`, `[invariants]`,
   or `[[assumptions]]` so reviewers and `bth lint` can verify it was not skipped.

**Provenance.** Praxia lesson `#805`.
