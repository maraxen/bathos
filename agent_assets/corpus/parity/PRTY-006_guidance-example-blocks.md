+++
id = "PRTY-006"
title = "Label every parity use-to-metric pairing explicitly as an Example"
severity = "error"
applies_when = "has_parity = true"
source_check = "check_parity_guidance_example_blocks"
tags = ["parity", "guidance", "metrics", "example-block"]
see_also = ["PRTY-004", "PRTY-005"]
+++

Each parity `[[use]]` requires a recorded judgement (`step = "choose_metric"`) rather than a
lookup table or prescriptive default. Under Spec 261123 §3.6 (WP34), use-to-metric pairings
may appear in parity guidance documents (`using-bathos`, `parity-report`,
`bathos-literature-parity`, and their `references/*.md` files) **only** inside blocks
explicitly labelled `"Example"`.

**What to do.**

1. **Label every illustrative pairing as an Example:** Wrap concrete use-to-metric tables,
   bullet mappings, prose pairings, or `[[use]]` snippets inside an explicit Example heading
   (`### Example: ...`), a single contiguous `> **Example**` blockquote, an HTML
   `<!-- example:start -->` ... `<!-- example:end -->` region, or a fenced block tagged
   `example`.
2. **Keep metric definitions independent:** Outside `"Example"` blocks, define metrics,
   closed parity kinds, and G23 negative-control rules independently without prescribing
   unlabelled use-to-metric mappings.
3. **Run the deterministic lint:** Verify guidance files with `bth parity lint-guidance` (or
   `bth lint`) before committing.
