+++
id = "PRTY-003"
title = "Verify assembled sequence deliverables over the full construct boundary, not interior alone"
severity = "warning"
applies_when = "sidecar_kind in ('experiment', 'validation')"
source_check = "check_parity_full_boundary_deliverable"
tags = ["parity", "cloning", "boundary", "deliverable", "validation"]
see_also = ["PRTY-001", "PRTY-002", "DSGN-001"]
+++

Sequence design and cloning pipelines often validate only the designed interior window while
assembling physical constructs by appending fixed flanking codons, linkers, primer junctions, or
Golden Gate overhangs outside the scored slice.

Verifying the interior window alone leaves frameshifts, premature stop codons, unintended internal
restriction sites (`BsaI` / `BsmBI` / `BbsI`), wrong overhang ligation junctions, and boundary
offset bugs undetected until wet-lab synthesis or cloning fails.

**What to do.**

1. Verify the **assembled full-construct deliverable** over its complete boundary domain — fixed
   flanking codons, linkers, Golden Gate overhangs, and the designed interior together — rather
   than checking the interior design window alone.
2. Bind full-boundary verification in `[invariants]`, `[outcomes]`, `verification`, or
   `[[assumptions]]` (e.g. `full_construct_verified = true`, reading-frame / restriction-site /
   junction checks across the full assembled sequence).

**Provenance.** Praxia lesson `#778`.
