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

## Showing that the port ran its own code

A comparison is worth nothing if the "port" side runs the reference. Record every call in the script that `bth run` starts:

```python
from bathos.parity.compared_call import compared_call

with compared_call(side="ours") as cc:
    ours = cc.call(port_fn, x)
with compared_call(side="reference") as cr:   # for a sealed dump: when it is written, see below
    ref = cr.call(reference_fn, x)
write_cell_evidence(..., compared_calls=[*cc.records, *cr.records])
```

`cc.call` notes which functions ran, the repository commit or installed package each came from, and the sha256 of their files. Grading compares that with the declared reference and with what the reference's call ran. No witness is needed.

- **The port's call ran the reference's own code:** the cell fails with `own_path_not_shown`, for every kind of reference, and the result names the function and file. An unmodified copy fails too, wherever it lies, if it is shown to be the reference: the port's call enters it (in an installed package that is not the reference's this alone does not count); or it has the content of the file that the reference's recorded call entered, of the declared `entrypoint`'s file or of the declared `executable_sha256`; or the port's call ran all of the reference's code that a fully measured call of it ran. Call the port's own function, and import the reference at the top of the script, not inside the port.
- **An equal file that is not shown to be the reference** is named under "cannot establish" and does not fail. It may be a small library that both sides carry, or an inner part of the reference. For a library, let the port use its installed package: that is listed as other code. A part of the reference must not run in the port.
- **It could not be told:** the result, report and history say `That the port ran its own code in cell ...` under "cannot establish", with the reason. This passes with the line, for every kind of reference, and the line says what to do. Common reasons are work in another thread or process, a function that is in no commit, and a reference that is in no commit.
- **Pass the port's own function to `cc.call`.** It must be defined in the port's repository, or in an installed package that names the port's repository, and in a module that the script imports. With a function defined in the run script itself the cell does not pass (`code_key_absent`), because the evidence then identifies the script and not the port's package. A library's function that calls the port is "not shown": wrap it in a function of such a module.
- **Other code beside the port's:** the result says `That no code of the reference ran in the port's call of cell ...` under "cannot establish" and lists the packages, foreign repositories and code compiled from text (`exec`) that ran in the port's call. This never fails a cell. Libraries that ran in the same version on the reference's side are left out. Under a sealed dump that is written without `compared_calls` every library is listed.
- **Commit both sides.** Code is recognised by its commit, or by package name and version. If the port shares a repository with the reference, list the port's files in `[implementation].paths`: a file outside them is not taken for the port's, at any commit. There the result says nothing under "cannot establish" only if `paths` holds every repository file that the port's call ran, each recorded call of the reference was measured in full and ran a file outside `paths`, and no file ran on both sides or has the declared `executable_sha256`. So do not list the reference's folder in `paths`, call the reference directly and not through a wrapper of the port, and move a helper that both sides use to an installed package, or accept its line. `identity.repo` may be a URL, an `ssh` address or the absolute path of a local checkout.
- **Keep the port's code out of the reference's call.** Code of the port's repository that ran in both calls is named under "cannot establish". Only the file with the function that you pass to `cc.call` is left out, so put the wrapper in a file of its own.
- **When you write a sealed dump,** record the reference's call and pass it on: `write_sealed_dump(..., compared_calls=cr.records)`, with `cr` from `compared_call(side="reference")` as above. Use a named function of the reference, not a lambda. The dump then records which files and functions are the reference's. Without `compared_calls` the dump still lists the reference's files that the process had loaded from `upstream_commit` or `upstream_repo`. Loaded files do not show what ran as the reference: a copy of one fails only if the port's call enters it, and is named otherwise. So the result says under "cannot establish" that a copy could not be checked for, and names what was compared. The line is absent only when every recorded call was measured in full and ran files of `upstream_commit` or `upstream_repo`, and every stored array that a cell compares was returned by one of those calls. Call the reference directly, in the process and thread that write the dump: a wrapper that starts it in another process does not count. If the reference is an installed package, its metadata must name the declared repository or commit; otherwise run it from a checkout.
- **Store what the recorded calls returned.** Record the call of every function and every case, and store those outputs unchanged:

  ```python
  with compared_call(side="reference") as cr:
      cases = {name: {"x": x, "scores": cr.call(reference_fn, x)} for name, x in inputs.items()}
  write_sealed_dump(..., cases=cases, compared_calls=cr.records)
  ```

  Arrays inside a returned tuple, list, mapping or dataclass count one by one, and so do CPU tensors stored with `.numpy()` and numbers in a tuple, mapping or dataclass outside a list. A list of numbers counts as one array, not its single numbers or rows. One call keeps 1024 arrays at most. If you cast, stack, slice, or move an output from a GPU before you store it, it is no longer what the call returned. Then put the call and that step in one named function of a module or of the script, and record that function. Name the compared arrays in the cell's `reference_members`, so that a stored input is not taken for an output. An array that is empty, all zeros, all ones or all NaN counts only if the same function also made another stored array, so add a case with another answer. Run the reference from a clean checkout of the declared commit: another commit or uncommitted changes give a line. A dump written by 0.24.1rc2 or older does not hold what the calls returned. Its record and claims stay valid with a line that says so. Do not replace the dump of a record that has results: claims refuse the record then. For a record without the line, write a new dump and declare it in a new record, with its own `record_id`, judgements, cells, control, grade, registration and claim.
- **The port's call read the sealed dump:** `compared_call` records the sha256 and path of the data files that the port's call opens. A file of the dump that holds only reference values fails the cell with `own_path_not_shown`. A file that also holds inputs makes it `inconclusive` with `dump_read_unclear`, as copying cannot be told from reading an input. The result names the file. So pass the inputs to the port as arguments, or store them in a file of their own, which is never an issue.
- **What this does not see:**
  - A copy of the reference that was edited, even by one character, or one of its functions pasted into another file, when it lies in the port's own repository. Nothing in the grade says so; every report has one sentence on what is compared. Check the port's source for this yourself. In a package or another repository it is listed by name.
  - A copy of the reference under a sealed dump that does not record the reference's code well enough: written by an older version, without a recorded call, with one that ran no file of the declared upstream, or without the call that returned a compared array. The result says so. Declaring a file's `executable_sha256` in the reference's `identity` has that one file checked, and the line stays.
  - Part of a reference that shares the port's repository: under a sealed dump the cell fails when everything that the reference's call ran also ran in the port's. If both calls enter the same function and the port's ran more besides, the cell passes with a line, because one function may start either side. A single function of it may be a shared helper, so it is named and does not fail.
  - A copy of a function of the reference whose call was not recorded, when each compared array equals an array, number or text that a recorded call returned.
  - A copy of compiled code when one side is known only as a built file: the result says so. For Cython, build both in place in checkouts that track the source. For another language it stays unknown.
  - Whether an installed reference is the declared commit, when it names the repository but no commit. Install it from the declared commit, or run it from a checkout.
  - Whether an equal file is a library that both sides carry or an inner part of the reference: it is named, not failed.
  - A copy, when the recorded call of a live reference did not run the reference's code itself. A function of the reference's repository that starts it in another process or thread gives a line. A function that only returns saved values is not noticed. (In a shared repository it gives a line if a declared `entrypoint` lies in another module.) Record a direct call of the reference.
  - Values that the script read from the dump before the call, or a copy of them saved in another form.
  - Files opened by compiled code itself, for example by `safetensors` or `h5py`.
  - What compiled code calls by itself, and work in other threads or processes. The latter is listed under "cannot establish".
  - With `parity-run`, everything but the file that it starts.

  Load the reference's values after the port's call, and never hand them to it.
- **Weights:** with `[implementation.weights]` declared, pass `weights_path=<the file the port loaded>` to `write_cell_evidence`. Or load the file inside the recorded call with a reader written in Python (`torch.load`, `numpy.load`, `open`), in a function of a module that the script imports, not of the run script itself. Without either, the result says `That the port ran with the declared weights in cell ...` under "cannot establish". If the evidence shows another file content than declared, the cell fails with `declared_weights_not_used`.
- A `g24_dispatch` witness that you write yourself counts as your statement, and the result says so. It never outweighs what was measured.
- `[parity] control = true` marks a record that compares the reference with itself on purpose. It shows that the comparison works, not that a port matches, so no claim can rest on it.

## A live reference

Besides its `identity` (`commit`, `repo`; also `entrypoint` and `executable_sha256` for `reference_implementation`), the evidence needs two things or the cell stays inconclusive:

1. **The reference's environment:** `bth parity capture-ref-env --python <its python> --cwd <its checkout> --record <record> --json` prints `ref_env_blob_sha256`. Pass it as `write_cell_evidence(ref_env_blob_sha256=...)`.
2. **The reference's checkout:** pass `witnesses={"reference_checkout": {"commit": "<git rev-parse HEAD there>", "dirty": <true if git status shows changes>}}`. Read both values at run time.

`parity-run` needs neither step from you.

## Input shapes

A `production_shape` cell passes only when its input sizes lie inside the bounds of the registry's axes. Without them it fails with `tier_shortfall`, and the result says what is missing.

- **In a script:** `write_cell_evidence(input_shapes={"items": x.shape[0], "classes": x.shape[1]})`, with the registry's own names, taken from the arrays the call really got.
- **With `parity-run`:** `bth parity ingest` measures the shapes from the inputs in the bundle. Name the axes in the port's adapter: `[io.input_dims]` with `items = "x.0"` (axis 0 of input `x`). Without names, axes are matched by length when only one match is possible, and the result says so.

## Negative controls

Each use names a defect that must make **that** use fail. A defect that changes only one output cannot control a use on another, and `validate` does not notice. The defect must be in the code path the port really runs, and the person or agent who runs it must not be the one who chose the metric.
