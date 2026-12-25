# Declaring the comparison for a port

`parity-report` has the full command sequence. This page covers what trips people up when the thing being compared is a new port.

## Draft early, anchor later

1. **Stage 4, before the port exists:** `bth parity scaffold <record> --out <file>`, fill in uses, metrics, tolerances and inputs, record the judgements, check with `bth parity validate --draft <file>`, and commit it. The commit shows that the criteria came first.
2. **Stage 6, once a plain version of the port is committed:** build the registry from the port, complete the ids, commit, and run `bth parity declare`. Do this before any run that compares the two. A clean-room port declares earlier: see [clean-room-order.md](clean-room-order.md).

Declaring checks the form of ids and hashes, not whether they are real. **Never fill in an invented one.** If a value does not exist yet, stay in draft.

**Check the commit on the report.** The report names the commit the evidence ran on. It is the port's own commit only when, for every counted run, `bth run` saw the port imported from the tracked files of one editable checkout: install the port editable and give the package the name in `[implementation].name`. Running the port's scripts from its own checkout is fine. The commit is not confirmed when the import resolves to a nested worktree, a git-ignored build folder or an ignored file, such as a compiled extension built in place or a generated `_version.py`. With a parity store, `bth run` records the files the run loaded and they must match that commit; without one only what `import` would find is checked, and the badge says `implementation commit confirmed without a loaded-files record`. When unconfirmed the badge says `run-script checkout`: the commit is that of the repository holding the run script, and nothing confirms it is the port's. The result's `evidence_runs[].implementation_checkout.reason` says why. Running `declare` again on an unchanged file keeps the commit stored the first time.

`bth parity dialogue` walks a person through confirming a declaration at a terminal. Ask the user to run it; never supply their confirmation.

## Scaffold defaults to change

| Field | Default | For most ports |
|---|---|---|
| `data_tier`, `badge_min_tier` | `toy` | What the claim needs, usually `production_shape` |
| `[parity].instrumentation` | `instrumented` | `black_box` when you only see inputs and outputs. Components inside a black box are not graded separately |
| `[[cell_plan]].pairing` | `fixture` | Keep for sealed fixtures; `live` when both sides run together |
| `[[reference]].kind` | `sealed_dump` | Keep for sealed fixtures; `reference_implementation` for a live reference |
| `[environment].frameworks` | ours `jax`, reference `torch` | What each side really uses |
| `licence` (both sides) | `MIT` | The real licence; ask if it is unknown |
| `[[tolerance]].basis` | `owner_stated` | A measured or published basis for a paper claim |

## Uses and outputs

- Give each output you care about its own `[[use]]`, because a use has one parity kind. A boolean or integer output can only be `bitwise` or `behavioural`.
- With a live `parity-run`, the simplest arrangement is one output array per run: give both adapters an option that selects the output, and one cell per output.
- `output_type` takes `logits`, `probabilities`, `scores`, `samples`, `rankings`, `structures`, `energies`, or `other:<your own name>`. Do not mislabel an output to fit the list.
- Use the registry's own knob names (a `ref`, or a target it is mapped to; see `bth registry show`) as the keys of `knob_setting`. A shorter name does not count as covered.
- Exceptions such as "pairs within rounding of the cutoff may differ" are part of the criteria. Write the exact rule before the port exists, make sure some inputs fall inside it, and count how many do.

## Negative controls

Each use names a defect that must make **that** use fail. A defect that changes only one output cannot control a use on another, and `validate` does not notice. The defect must be in the code path the port really runs, and the person or agent who runs it must not be the one who chose the metric.
