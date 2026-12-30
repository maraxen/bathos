---
name: porting-with-parity
description: Staged process for porting or reimplementing code with evidence that it matches - agree the goal with the user, analyse the reference, read the target's docs, set up golden fixtures and benchmarks, then write the port.
when_to_use: 'Use before writing any port, reimplementation or accelerated version of existing code. Not for network ports or backporting patches. Triggers: port to JAX, port to Rust, rewrite in Rust, convert from NumPy or PyTorch, reimplement, GPU or TPU version, accelerate, speed up a reference implementation, golden fixtures, fair benchmark.'
---
# porting-with-parity

The order matters more than any single step: **agree the goal, understand the reference, fix the evidence and the benchmark, and only then write the port.** Fixtures and thresholds chosen after the port exists tend to fit the port.

Keep one committed file per port, `PORT_PLAN.md`, copied from [references/port-plan-template.md](references/port-plan-template.md). Each stage fills in its section, so a reviewer can follow the decisions without the chat history.

| Stage | You may move on when |
|---|---|
| 1. Goal and task | The user's own reply is quoted in the plan; with no reply, stop |
| 2. Reference analysis | Variants, invariants, components and hardware are listed |
| 3. Target and docs review | Each relied-on behaviour has a source or a probe |
| 4. Golden evidence | Fixtures are sealed, or the live harness repeats itself; metrics and tolerances are committed with reasons |
| 5. Benchmark plan | The sidecar and the fairness case, for and against, are committed, and the reference has been timed |
| 6. Port and compare | Declared before the first comparison; components pass in order, then the whole |
| 7. Report | Agreement, speed and limits are reported together |

**Every stage ends with an adversarial check.** Give a fresh subagent only that stage's artifacts, without your reasoning, and ask it to break them: the plan, the reference analysis, the fixtures, the benchmark, the code. Record each objection and its answer in the plan. The reviewer rates severity, and only the reviewer or the user closes a serious objection. Commit the plan before starting the next stage.

**Two things must be committed earlier than their stage suggests:**

- tolerances, before any stage 3 probe that computes what the port will compute (or postpone the probe);
- the benchmark sidecar, before any timing of the reference, including profiling in stages 2 to 4.

## 1. Agree the goal and the task with the user

Ask; do not infer. Batch the questions, and offer a recommended answer where you have one.

- **What is it for?** Speed, a new device, gradients, maintenance, a paper claim. This decides what "matches" must mean.
- **What must match, and how closely?** Bit for bit, within a tolerance, in distribution, or in the conclusion drawn from it.
- **What is in scope?** Which entry points, options, input sizes and data types. Name what is left out.
- **Is there a reference implementation?** Which version, does it run here, and does its licence allow this use?
- **Must the port be written without reading the reference** (a clean-room port)? Decide this before anyone opens it.
- **Which device will really be used,** and is it available now?
- **What counts as success, and what would make us stop?** Include the speed-up that would be worth having.

Write the answers in the plan and mark anything the user did not answer as unconfirmed. If a later finding changes an answer, go back to the user instead of adjusting it yourself.

## 2. Analyse the reference before touching it

If there is no reference implementation, use the paper's equations, published values and cases with known answers, and follow **bathos-literature-parity**. Stages 4 and 6 then use those known cases and that skill's verdict in place of fixtures and a declaration.

- **Pin it:** commit, environment, build flags, hardware.
- **Hardware:** record which architectures and devices the reference's authors recommend or support, and where they say so. Results can differ between machines even with the same code.
- **Map the code surface:** entry points, options, defaults, hidden state, random number use, and file or network access. `bth registry extract` helps (argparse by default; functions, dataclasses and config keys you name in `--config`), but check by hand for other options, environment variables and hidden state.
- **Variants:** every setting that changes the result (options, precision, input class, device, version). Each is covered, or excluded with a reason.
- **Invariants:** what must hold whatever the implementation: symmetries, conserved quantities, limits, shapes, ordering, determinism. These catch errors that both versions share.
- **Components:** split the computation at points where you can capture a value on both sides. For each one, state whether it is **probed on its own** or **only covered as part of a larger comparison**, and why. Something covered only end to end can hide errors that cancel out.

**Clean-room port:** the implementer must not read the reference, its analysis or reviews of either. Keep those in a verifier-only file outside the implementer's checkout, and pass on only a specification, inputs and outputs. The order changes, and none of the setup can be added later. Follow [references/clean-room-order.md](references/clean-room-order.md). Before the implementer starts:

- generate the **deny policy**, declare its hash, and **latch** the implementer session;
- **you or a person opens the sessions**, never the implementer;
- the implementer is a **top-level session**, not a subagent.

While it works, every commit carries a `Session-Id:` **trailer**. Afterwards, **seal** every session and run the audit. Its labels show that violations were looked for in the records it was given and none were found, not that the author was independent. The deny log is not tamper-evident.

Do not fix bugs you find in the reference. Record them, and ask the user whether the port should reproduce or correct each one.

## 3. Read the documentation for the target

Do this before designing the port. What you remember may be out of date. Load [references/target-docs-and-numerical-shortcuts.md](references/target-docs-and-numerical-shortcuts.md).

- Read the current official docs for the **accelerator**, the **language or compiler**, and each **package** the port will rely on, at the versions you will use.
- Record each fact you rely on with its link, version and date. If the docs are silent or unclear, run a small probe and record that instead.
- Look for an existing, maintained implementation of each expensive component before writing your own.
- Evaluate numerical shortcuts only against measured need. The reference file says how.

## 4. Get the golden evidence first

**Prefer golden fixtures:** run the pinned reference, save its inputs and outputs, and seal them (`sealed_dump.v1`; see **parity-report**). Make them on hardware the reference supports, from a clean commit, and store the commit, environment and machine with them. Record the reference's call for every function and case, and store exactly what those calls returned: [references/declaring-a-port.md](references/declaring-a-port.md). Where a tolerance will rest on a measured floor, capture float32 and float64 reference results on identical inputs.

**If the outputs are too large to keep, use an on-the-fly harness** (`parity-run`): run the reference and the port on the same inputs and compare as they go. Keep full output arrays for every case you intend to grade. For the rest, keep the input recipe, seeds, checksums and summaries, and report them as not graded. Choose this because of a measured size, not a guess.

In either case:

- Cover ordinary, boundary and awkward inputs for every variant from stage 2, at realistic sizes. Check that **each tolerance or exception is really exercised** by some input.
- **Run the reference against itself first,** repeatedly and on each machine you will use. A tolerance tighter than its own variation will fail for reasons unrelated to the port. Handle randomness with a declared strategy, not a wider tolerance.
- **Include at least one case whose answer is known independently,** such as an analytic result, a hand calculation or a published value. An error that affects every reference run the same way passes every comparison of the reference with itself.
- **Test the script that makes the fixtures:** a partial, duplicated or smoke-test run, or a resume that mixes in stale results, must not be able to pass as a complete set.
- Capture values for each component probed on its own, not only the final output.
- Plant a deliberate defect in a copy of the reference and confirm that the harness catches it. This tests the harness only; it is not the negative control of stage 6.
- Choose metrics and tolerances **before** the port produces any numbers, and record each as a judgement (`choose_metric`, `set_tolerance`; see **parity-report**). For a paper claim, base tolerances on a measured float32/float64 floor or a published precision; an owner-stated tolerance is not accepted at the submission bar. Do not invent the user's rulings.
- Do not report timings from fixture runs.

Then **draft the declaration and commit it,** so the criteria predate the port. Load [references/declaring-a-port.md](references/declaring-a-port.md) first; the scaffold's defaults do not suit most ports. The declaration itself is anchored in stage 6.

## 5. Plan the benchmark and argue about its fairness

Commit a sidecar (`.bth.toml`) with the metric, the baseline and the success criterion **before any timed run, including the reference's**; see **using-bathos**. Time the reference without value capture. Load [references/fair-benchmarking.md](references/fair-benchmarking.md).

Write **both** arguments in the plan:

- **Why this comparison is fair.**
- **Why it might not be,** and what each point could do to the result.

State which components are timed separately and which only as part of the whole.

## 6. Write the port and compare as you go

- Start with a plain version that is easy to check. Commit it, then **anchor the declaration** (`bth parity declare`) before any run that compares the two. Make no comparison with the reference before declaring, even an informal one. If one happened, list it in `prior_runs`; the record is then graded as retrospective.
- After declaring, compare **component by component, in the order the data flows.** At the first difference, stop there; later differences are usually its consequences.
- Record each counted call of the port with `compared_call(side="ours")`: a cell fails when that call ran the reference's own code. A `production_shape` cell also needs `input_shapes`, and a live reference its environment and checkout: see [references/declaring-a-port.md](references/declaring-a-port.md).
- Optimise afterwards, one change at a time, with the comparison rerun after each. Then move the record to the final commit ([references/declaring-a-port.md](references/declaring-a-port.md)).
- Never widen a tolerance, drop an input or change a metric to make a comparison pass. If one was wrong, use `bth parity amend` with a recorded judgement; after results, the change shows on the badge until cleared.
- **Negative control:** before grading, have someone other than whoever chose the metric plant a defect in the port's executed path, and confirm that the same pipeline fails it without crashing. Each use needs a defect that can make **that** use fail (`bth parity nc record`; G23 in **parity-report**).
  - A control counts only if it cites a completed run of this project and carries the `compared_call` records that produced the arrays it stores. Run the defective port as `with compared_call(side="ours") as cc: cc.call(port_fn, x)` (from `bathos.parity.compared_call`) and pass `cc.records`, a JSON array, as `--compared-calls`.
  - Sealed reference: the control's reference arrays must always equal the dump's members (`bathos.parity.sealed_dump.load_sealed_dump_arrays`); no reference call is needed, and recording one does not lift this. A derived reference needs the whole member plus a slice spec, or its own sealed dump. Any other reference: record its call.
  - Call records are written by the caller; they do not prove that the code ran.
  - `bth parity grade` and the report name each control that did not count and why.
- Run the comparison on the device and precision that will really be used, as well as on the convenient ones.
- For a port to JAX, use **jax-port** (jaxlint plugin) for the code itself, and **xtrax-activation-parity** (xtrax plugin) to find the first diverging tensor, if they are installed. The declared tolerances override jax-port's presets; keep the pinned reference, and skip its vendoring step in a clean-room port.

**If the target device is not available,** do not substitute another device's result. Run on what you have, label every number with that device, write `NOT TESTED: <device>` in sections 6 and 7, and leave any goal stated for the missing device open. List the exact commands to run once it is available.

## 7. Report agreement, speed and limits together

Follow **parity-report** to ingest, grade, verify and audit. Report:

- what matched, under which conditions, and what was not tested;
- the hardware of both sides, and whether the reference supports it;
- speed with its conditions, next to the agreement measured for **that same configuration**. A fast setting must not borrow the evidence of a slow one;
- the open fairness objections, the numerical shortcuts used and the known reference bugs.

Finish with the independent review in **parity-report** (step 8) before anyone cites the result.

## When to shorten this

A small, exploratory port can answer each stage in a line or two, if the user agrees. No stage and no adversarial check is skipped, though one reviewer may cover several small stages. Never shorten work that will support a claim or a paper.
