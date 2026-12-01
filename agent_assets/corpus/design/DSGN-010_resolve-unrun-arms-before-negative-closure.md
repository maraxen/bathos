+++
id = "DSGN-010"
title = "Resolve built-but-unrun arms and stale open campaigns before closing an avenue negative"
severity = "warning"
applies_when = "has_sidecar = true AND run_count = 0"
source_check = "check_direction_checks"
tags = ["design", "direction", "campaigns"]
see_also = ["DSGN-009", "PREREG-001"]
+++

Concluding a campaign or research avenue negative while built experiment arms have zero
outcome-bearing runs — or while stale open sibling campaigns remain unresolved — produces
premature negative conclusions and repeated avenue reopening.

**What to do.** Execute every built arm in the avenue (or mark obsolete arms `[status] stale = true`
/ archive them) and conclude or archive stale open sibling campaigns before closing an avenue
negative.
