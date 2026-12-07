+++
id = "PRTY-005"
title = "Declare upstream port provenance and clean-room boundaries explicitly"
severity = "warning"
applies_when = "has_port_provenance = true OR has_parity = true"
source_check = "check_port_provenance"
tags = ["parity", "provenance", "clean-room", "port"]
see_also = ["PRTY-003", "PRTY-004"]
+++

Parity proves agreement in behaviour, **never** independence of implementation. Whenever a module
or experiment script ports, adapts, vendors, or re-implements upstream code, its upstream origin,
relationship (`vendored`, `ported`, `derived`, `inspired`, or `clean_room`), pinned `revision`,
and SPDX `licence` (UK spelling; or `waiver_reason`) must be explicitly declared and kept
consistent across code and records.

**What to do.**

1. **In Python modules:** declare `__provenance__` (either `xtrax.provenance.Provenance(...)`
   or a literal `dict`) and list every ported module in the repository's `*.parity.bth.toml`
   `[provenance]` block.
2. **In run sidecars (`<stem>.bth.toml`):** declare top-level `[port_provenance]` (never inside
   `[provenance]`, which holds runtime capture settings) with `upstream`, `relationship`,
   `revision`, `licence` (optional `licence_sha256`, `read_upstream_source`), or `waiver_reason`.
3. **For `clean_room` ports:** keep verifier-only fields (`verifier_sessions`, `live_reference`,
   `[[component]].reference_seam`) in the separate SHA-256-referenced verifier-only TOML, keep
   `spec_sha256` append-only across superseded declarations, never set `read_upstream_source = true`,
   and never cite upstream file paths or line numbers inside clean-room source code.
