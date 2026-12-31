# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Rules that can change an earlier verdict
- An output of the port with another shape than the reference's now fails its cell. Before, a project's own metric that broadcasts or flattens, the built-in correlations, `mean`-based distributional comparisons and decision functions could pass it.
- A cell of several runs whose outputs differ from the reference only in number type can pass now, as a cell of one run could. Before, it was INCONCLUSIVE.

### Added
- **`shape_exceptions` in a `[[use]]`** names an output that may have another shape than the reference's, with a reason: `shape_exceptions = [{ output = "scores", reason = "..." }]`. The cell then passes if its metric does, and the result says so under "cannot establish". Adding one to a declared record is an amendment. Uses that compare element by element refuse it.

### Changed
- **An output with another shape than the reference's fails the cell** (`shape_mismatch`), and the result names both shapes. In a comparison of distributions the number of samples may differ.
- **An output with another number type is named under "cannot establish"** when its cell passes, for example float32 in the port and float64 in the reference.
- **A sealed dump that names another upstream commit than the declaration is named under "cannot establish"**, with both commits. Before, the headline showed the declared commit and nothing said that the dump differs. A tag is not compared. When you make a new record for a new dump, set `upstream_commit` in the reference's `identity` to that of the dump, beside `dump_sha256` and `producer_run_id`.
- Every report says what the check for copied code covers: whole, unmodified files of the reference. A pasted function or an edited copy in the port's own repository is not recognised.

### Fixed
- With `multiplicity = "holm"`, a cell that holds a stored mask still counts in the family when a failed precision qualification makes the grader compute the levels again. Before, it was left out and the other cells were tested at a looser level.
- A recorded output with a zero in a shape of two or more dimensions, such as `(0, 12)`, no longer makes `bth parity grade` stop with a traceback or `write_cell_evidence` refuse the output.

## [0.24.1rc3] - 2026-12-30

### Upgrading from 0.24.1rc2 or earlier
- **Grade every parity record again**, in the order given under 0.24.1rc2: `--verify` and claims accept only results of the running version. No verdict changes for want of proof, but a result can gain or lose lines under "cannot establish". One verdict can change: a cell whose recorded calls use compiled functions such as NumPy's random generators, once it is run again, is measured in full, so a copy of the reference that had passed with a line can now fail.
- **A record whose sealed dump was written by 0.24.1rc2 or earlier stays valid, and so do its claims, once it is graded and registered again.** Do not replace its dump: that amends the record, and a claim refuses an amended record. Such a dump, also one written with `compared_calls=`, does not hold what the recorded calls returned, so the record now says under "cannot establish" that a copy of the reference could not be checked for. The copy checks that it had still work.
- **To get a record without that line, make a new record.** Leave the old one as it is.
  1. Write a new dump with this version. A record of a call that you kept as a file can be used again if the call returned one NumPy array of numbers, or a mapping of such arrays if the dump holds all of them under the same names and the record compares all of them. Record every other call again, such as one that returned a tuple, a list, a plain number, text or a tensor.
  2. Copy the declaration to a new file with another `record_id`. Set `dump_sha256` and `producer_run_id` to those of the new dump. Add new judgements whose `subject` names the new record, and use their ids. In the sidecar of each cell script, set `record` and `declaration` under `[parity]` to the new ones. Commit, and run `bth parity declare`.
  3. Run the cells and the negative control for the new record, then `bth parity grade`, `bth parity report build` and `bth parity register`. Nothing of the old record needs to be superseded.
  4. For a claim, create a new campaign (`bth campaign create`), register a new claim file in it with an empty `parity_record` (`bth claim register`), and run `bth campaign attest-parity <campaign> --parity-record <record_id>@<first 12 digits of the declaration's sha256>`. `attest-parity` refuses a claim that already names a record.
- **Run cells again whose line says `it ran numpy.random...`**, and replace the old runs with `bth parity supersede`. If the reference's call has that line, a new dump is needed, so make a new record as above. What ran is noted when the call is recorded, so a regrade alone does not remove it.
- **If your catalog was switched to the run log, run `bth verify`.** Earlier versions, 0.24.0 included, wrote the runs of `bth parity grade`, `bth parity audit`, `bth registry extract`, `drift` and `prove`, and of the `@bth.experiment` decorator, as old-style files there. `bth verify` then exits 1 with `legacy_write_after_cutover`, and `bth show` does not find those runs. `bth migrate --import-legacy` copies them into the run log and deletes nothing (`--dry-run` shows what it would do). A second import adds nothing.
- **If you recorded a negative control after you graded a result, grade that result again** and register it. `bth parity grade <declaration> --verify` says so and prints the commands.

- **Before you run cells again, commit your work and note the old run ids.** `bth parity supersede` needs the old and the new id of each run. Give `parity-run` a new `--out` folder for each run.

### Rules that can change an earlier verdict
- A bad negative control that was recorded after the grade now counts: the result can go from PASSES to INCONCLUSIVE.
- For an amended record, or a control whose run started earlier than another's, a different control can count than before, in both directions.
- Controls whose order cannot be shown hold the result: INCONCLUSIVE until you record a new control.
- A copy of the reference that uses compiled functions of a package can fail, once its cell is run again.

### Changed
- **A negative control recorded after the grade ends the support of the result**, like a newer cells run. Before, a newer control that did not fail, that cited a failed run or whose call raised went unnoticed. Now `grade --verify`, `parity register`, `report build`, `report verify`, `parity export`, `campaign attest-parity` and `claim validate` refuse the older result, name the use, the new control's run and the run it was graded with, and say what to do: register the newer version beside it if that was graded with the new control, or else grade, report and register again. If other versions exist, the printed commands write the next one, so that a claim can tell which is newest. `campaign conclude` stores `confounded` instead of `success` and gives the same reason. A good newer control is refused too until you grade again. Not refused: the same control recorded again, a control that the declaration does not name, one of a use whose cells do not rest on it, and one that belongs to a later amendment of the declaration. Recording an older run's control again does not help, unless the time stamps are wrong (see the next entry): the control whose run started last counts, so the older result stays refused, and a new grade takes the newer control and says so. Record the control from a new finished run. For an imported result, a control recorded in the importing store has this effect too; import the bundle into another store to check it as it was exported. `grade --verify` of a chained record does not look at the controls of its base: it stays VERIFIED when the base has a newer bad control, and `campaign attest-parity` refuses it.
- **Each version of an amended record is judged by its own controls.** They share one folder, and the control recorded last counted for every version, so a good control of an amendment hid a bad one of the declaration before it. Now the grade and `--verify` choose for each control, and for each named control of a use by itself: of the controls of the declaration they grade, the one whose run started last counts, or without one the newest of the declarations before it. If only a later declaration has a control, a grade uses that one, as before. A control belongs to the declaration that its run names, or else to the last one declared before the run started. A control whose run is no longer in the catalog cannot be placed. It counts if it was recorded last, or if the declaration has no other control and a later declaration's was recorded last; the use then has no control that holds, and the grade names the run and says to record a new control. In every other case it is passed over, also when it was the newer one and did not fail. If the clock was set so that the control recorded last cannot be ordered against a declaration, and its run does not name a later one, that control counts; and if two controls of the declaration cannot be ordered against each other, the later stamp counts; in both cases the result is held and says which runs (`order_unknown`). It is also held if the control recorded last is one of the declaration but its run is stamped earlier than another, and no shared boot clock orders the two, as for runs of two machines. Only the control recorded last is checked so, because the order of recording is not stored: recording another control on top of it ends that check, and then the later stamp counts.
- If the controls of one use come from different runs, the result says which control is from which run (`grade_inputs.nc_run_ids_by_control`).
- **A bundle says which negative controls count** (`negative_controls` in its manifest), so a record whose later amendment has its own control can be imported. A bundle without that is imported as before; if its import is refused for a control of a later declaration, export it again with this version.
- `bth parity history` ends with one line that says that the list does not check the stored evidence, and names the command that does (`evidence_note` in `--json` and the MCP tool).

### Fixed
- **Recorded calls that did not return the stored arrays no longer vouch for a sealed dump (G24).** Nothing compared the arrays in a dump with what the recorded calls of the reference returned. Records of one function beside the stored output of another gave a silent pass, also when the port was a byte-for-byte copy of that other function. Now each stored array that a cell compares must be one that a recorded call returned. If not, the result says so under "cannot establish", names the arrays (three, and a count) and says what to do. The cell still passes. Every array needs its own match, so an equal mask does not cover the scores beside it. An array that is empty, all zeros, all ones or all NaN (-0.0 is zero, and any NaN counts) counts only if the same function also made another stored array; an input that it returned unchanged is none. Still silent: the port is a copy of a function whose call was not recorded, and each array that the record compares equals an array, number or text that a recorded call returned. A single number, such as a count, can do so by chance.
- A record of the reference's call now holds the digest of each array in the output (`output_arrays`), inside tuples, lists, mappings and dataclasses, and `write_sealed_dump` keeps them in the dump's manifest. An array that the script changed after the call, such as a cast, a stack or a slice, is not one that the call returned, and gets the line. Record one named function that calls the reference and returns the arrays as they are stored. A list of numbers counts as one array. Its single numbers and rows do not count, but arrays and text in a list do, as do numbers that are members of a tuple, mapping or dataclass outside a list.
- A dump that is written in another process than its calls no longer makes the port and the reference look like one repository when a function of the port's script or of a wrapper module called the reference.
- **Code of the port's repository that ran in the reference's recorded call and in the port's is named under "cannot establish"**, also when the dump is written in the process of the call, and for a live reference. Before, that was silent. The file of the function that the recorded call enters is left out, except for another function of it that ran on both sides.
- **A recorded call that ran the reference at another commit than the declared one, or with uncommitted changes, is named under "cannot establish"** with both commits. Copies of the declared code were not looked for then. Uncommitted changes are known for calls that this version records. For an installed package that names the declared repository but no commit, nothing is said.
- **Compiled code is compared by its source and by its built file.** A record holds the sha256 of both when both are known, so a compiled copy in the port's repository is found if the reference's package ships its source. If the reference's or the port's compiled code is known only as a built file and the two files differ, a line names the functions, because two builds of one source differ.
- An installed reference that names the declared repository is recognised also when the dump is written in another process than the call.
- **NumPy's random functions are traced to NumPy.** Compiled functions such as `numpy.random.default_rng` name their source by a relative path, which was looked up in the current directory, so an honest record said `it ran numpy.random..., from no repository or installed package`. They now count as the package of their module's file. As with any other package, a port that runs NumPy functions where the reference's recorded call ran none still gets the line that NumPy also ran, with nothing to do. An extension that was built in place counts as the repository's if git tracks its source there.
- `bth parity ingest` no longer keeps a bundle's own statement of which code ran for a program whose output digest is not that of the stored arrays.
- `bth parity register` says when no claim takes a chained record yet because its base is not in the store, and how to import it. It still exits 0.
- **A headline printed without its "cannot establish" lines now says that there are some.** `bth parity report build`, `report verify`, `register`, `import`, `regrade` and `grade --verify`, their `--json` and MCP results (`not_established`; for `grade --verify` only the text) and the viz pages of all records and of a record's history add a short note, for example `1 thing not established (not shown that the port ran its own code), see ...`. Lines that `parity-run` writes into every record do not count, nor does the line that a built-in metric compares averages only, nor one that ends in "Nothing to do unless some of it is a copy of the reference." `bth parity register` also prints the count of cells after its headline, as `grade` does.
- **A claim that is refused for a lost or altered input no longer advises to grade again,** because `register` refuses the new result for the same input. Only restoring the input helps, and the message says how. The advice stays where a new grade does help.
- The refusal of a pinned metric that lies in a folder of evidence or code names that folder, and the file on the run's command line that made it count. Any file named there does, also a declaration.
- **Every run that bathos records itself goes to the run log once the catalog was switched to it**, so `bth verify` passes and `show`, `ls`, `find`, `sql`, `sync --machine` and bundles have the run. The run of an extract or drift check is logged in the project you call it from, never in the checkout that it reads. In a repository without a `.bth.toml` it goes to the log for runs without a project. A run that no log can take is an error.
- `bth verify` names the command that brings old-style records into the run log.
- `bth repair --from-warm` no longer writes old-style files in log mode.
- The runs of `parity grade`, `parity audit` and the `registry` commands store the commit, branch and uncommitted state of their repository. They read it before they write their own files, so a clean repository is stored as clean. Before, a grade or audit run always said `failed:not_a_repo`.
- **`bth parity register` names the grade run that wrote the result.** It took the newest grade of the same declaration, which could come from another worktree. A grade run now records the sha256 of its result, and `register` looks for that one. For a run of an older version the path of the result decides. If neither shows which run it was, none is stored; `--grade-run-id` names one.
- A grade whose run no log can take says that the result file was already written, where, and what to do. A regrade says that it wrote no new version.
- A new control recorded over one from before snapshots were kept is no longer reported as a damaged file. If the files do not show which of the two happened, the message says both.

## [0.24.1rc2] - 2026-12-28

### Upgrading from 0.24.1rc1 or 0.24.0
- **Declare refusals in `rejects_with`.** A refusal that no list names now counts as a crash. Do this first: evidence is tied to the declaration's content, so runs made before an edit no longer count.
- For `parity-run`, install the runner from this version's tag (0.1.1).
- **Grade every parity record again.** Do it for each record in this order, with `--decl-path <declaration>` on the commands that take `--record`:
  1. Run the counted cells again, because evidence recorded before this version does not hold which code ran, so a result can only say that this is not shown. Run the script that records a cell with `bth run`, or `parity-run run` and then `bth parity ingest <out>/bundle`. Run every cell that the old run has evidence for. Skip this step and the next if "not shown" is acceptable and no cell asks for a new run.
  2. Supersede every old run by the new one: `bth parity supersede --record <id> --decl-path <declaration> --from-run <old run> --to-run <new run> --reason <why>` (without `--from-run` and `--to-run` it lists the runs). Without this step the old evidence still counts beside the new, and the cell stays as it was or turns inconclusive.
  3. `bth parity regrade --record <id> --decl-path <declaration>`. When it lists changes, read them and repeat it with `--accept-changes --reason <why>`. It builds the report too.
  4. `bth parity register <declaration> --result-path <the result that regrade names>`, then `bth claim validate`. Run `bth campaign attest-parity` first only if the claim does not name the record yet (it refuses a claim that already does). If they say that the file versions do not show which result is newest (the older result was written elsewhere with `--out`), repeat steps 3 and 4 at least 60 seconds later.
- **Claims need the cited runs.** `campaign attest-parity`, `claim validate` and `campaign conclude` replay the result, so give them the catalog that holds its runs (`--catalog-dir`, or `catalog_dir` in `.bth.toml`).
- **Register the result that a claim cites.** A claim now needs a result registered in this store: `bth parity register <declaration>`. After an import, register the record here too, and import the bundle of each record that it is chained to, with its runs. Import the whole chain before you register any of it. If you import such a bundle with `--out-dir`, register that record too: the registration tells the store where the files are.

### Changed
- **A claim rests only on the registered result.** `campaign attest-parity`, `claim validate`, `campaign conclude`, `sprint-audit` and their MCP tools compare the sha256 of the cited result with its registration in the ledger. A result that was never registered, or a file that was graded again or edited since, is refused with the command that registers it. `grade --verify`, `parity history` and `parity readiness` say when a file is not the registered result.
- **A claim on a chained record needs bases that verify.** The replay goes down the whole chain, and the refusal names the base and what to do. A base that was imported with `--out-dir` counts once it is registered here.
- **A control record supports no claim.** A record with `[parity] control = true` compares the reference with itself. The claim commands refuse it, and `parity grade`, `parity regrade`, `parity register`, the report and `parity history` say so.
- `campaign attest-parity`, `claim validate` and `campaign conclude` print what the cited result does not show: its "cannot establish" lines, weaker gate stages, and inputs named by digest only.
- **What is merely not shown no longer fails a cell, for any kind of reference.** A live `reference_implementation` recorded in a script failed with `own_path_not_shown` when the evidence could not show whose code ran. It now passes with a line under "cannot establish", like the other kinds. Shown use of the reference still fails, as does a `g24_dispatch` witness of your own that is malformed or says that the port did not run. The line names the next step for its own reason.
- **Results say when it is not shown that the port ran its own code.** The result, report and `parity history` list it under "cannot establish", with the cells and the reason. This is always so for `parity-run`, which starts the port as a separate program. It does not change the verdict.
- Results graded by 0.24.1rc1 must be graded again: `--verify` and claims accept only results of the running version. Evidence recorded before this version does not hold where its code came from, so a regrade can only list it under "cannot establish", also when the call did run the reference: to have it checked, run the cell again and supersede the old run, in the order under "Upgrading". The exception is a recorded call of exactly the declared `entrypoint` with the declared `executable_sha256`: it fails now, and an older result is refused with the advice to regrade.
- `parity-run` 0.1.1 records the file and commit of the program it started.
- **Results say when it is not shown which weights the port used.** With `[implementation.weights]` declared, a cell whose evidence does not show the port's weights is listed under "cannot establish". Load the file inside the recorded call, or pass the new `weights_path=` to `write_cell_evidence`. The verdict does not change.

### Fixed
- **A result from which a key was deleted is refused.** `grade --verify` read some missing keys as the mark of an older version, so a result edited to hide weaker gates, a lost input or a "cannot establish" line verified. One table now names the keys that each grader version always writes. The headline of a result or report that lacks one says so and asks for a regrade.
- `parity regrade` prints the command that registers the new result.
- For a record imported with `--out-dir`, `campaign attest-parity` asks for `bth parity register` instead of a grade.
- When a replay gives other bytes than the stored result, `grade --verify` now says what to do next.
- When the stored result left out a superseded run and the catalog in use does not hold that supersession, `grade --verify` and `register` say so and what to do, instead of naming fields that differ. `bth parity supersede` marks such a run in its listing and warns.
- `grade --verify` refuses an input listed as not held when an earlier or registered result of the record says that the store held it.
- `parity report build <declaration>` says that it needs the result file, and names it.
- **A local reference is compared too.** `identity.repo` may be a local path, a `file://` URL or an `ssh` address whose host has no dot.
- **`[implementation].paths` decides what is the port's when both sides share a repository**, also at a later commit than the reference's. A vendored reference that is called as the port is named, and fails if its content is known (a recorded call of the reference, or a declared `executable_sha256`). In such a repository a result says nothing under "cannot establish" only if the two sides are shown to be kept apart: `paths` is declared and holds every repository file that the port's call ran, each recorded call of the reference was measured in full and ran a file outside `paths`, and no file ran on both sides or has the declared `executable_sha256`. Otherwise a line names what is missing and what to do. A shared helper gets such a line and does not fail.
- **A sealed dump records the reference's code, so a copy of it can fail without `executable_sha256` (G24).** `write_sealed_dump` stores the sha256 of the reference's files that the process has loaded, in the dump's manifest. An unmodified copy of the reference's code in the port's call is found by its content, see below. Also pass the recorded call of the reference as the new `compared_calls=`: loaded files do not tell which code ran as the reference. Unless every recorded call was measured in full and ran files of the declared upstream, the result says under "cannot establish" that a copy could not be checked for, why, what was compared, and how to have it checked. That holds for every dump without `compared_calls=`, for a recorded wrapper that starts the reference in another process, and also when `executable_sha256` is declared, which covers one file.
- **`code_key_absent` is explained:** a function defined in the run script itself does not identify the port's package. The advice on weights says so too.
- **A copy of the reference no longer passes as the port (G24).** `compared_call` now records the sha256 of the files whose functions ran, on both sides. The cell fails with `own_path_not_shown` when the port's call ran a file with the content of the file that the reference's recorded call entered, of the declared `entrypoint`'s file or of the declared `executable_sha256`, or ran all of the reference's code that a fully measured call of it ran, wherever the copy lies. It fails too when the port's call enters a copy of any file of the reference, except one in an installed package that is not the reference's. Any other equal file, such as a small library that both sides carry, is named under "cannot establish" and does not fail; from an installed package it is listed as other code. For a repository that both sides share, see `[implementation].paths` above. `parity-run` compares the file that it starts for each side.
- **"Shown to be the port's" must now be earned.** The function that the recorded call enters must be from the port's repository, or from a package that names it. Before, code from any third package or repository counted as the port's, and the answer could depend on the `origin` of a checkout. When both sides declare one repository, a package that names it is not taken for the port.
- **Other code that ran in the port's call is listed by name** under "cannot establish": packages and repositories that are neither the port's nor ran on the reference's side, and code compiled from text with `exec`. This does not change the verdict.
- **More ways to read the sealed dump or other weights are noticed:** files in `site-packages`, files opened with `a+b` or `O_CREAT`, files that the call changes after it reads them, and data files called `.pth`, `.py`, `.pyc` or `.so`. Only what Python itself opens, to import or show source, is left out.
- **Weights declared by a bare file name are compared** with a file of that name that the port's call read.
- `bth parity audit` no longer asks a `--per-input` negative control for arrays that it does not write. The audit now compares each control's file with its recorded snapshot by sha256, so an edited, missing or empty control is reported for both kinds.
- `bth campaign`, `bth claim` and their MCP tools no longer fail with "Table with name campaigns does not exist" on a `bathos.db` that only parity had written; the database is compacted first.
- `bth parity register` prints the headline of what it registered (also in `--json` and the MCP tool), and says when a result gives no claim support. It still exits 0.
- `bth parity grade` prints one `NOT PASSED` line, with the flags, for each cell that did not pass, and says when a supersession edge does not count and why. `bth parity supersede` warns when it records such an edge and no longer lists the run as superseded.
- `parity-run` prints its hash of the parsed declaration as `canonical_declaration_sha256`, so that it is not compared with the file hash of `bth parity declare`.
- An invalid `output_type` error lists the valid values.
- **`bth verify` in log mode no longer fails for want of `bathos.db`.** The switch renames it to `bathos.db.frozen`, so the warm tier now says in one line that it does not apply, and passes. A `bathos.db` that is there is still checked. The empty-table warning no longer advises `bth compact` in log mode.
- **`bth outputs summary` reads the log index** instead of answering "not yet compacted" with no rows in log mode.
- **`bth ls --limit` could leave out newer runs.** `ls`, `find` and the other run listings are now newest first, by the instant and not the written text, with ties broken by run id. A campaign's approval packet no longer misses premises of runs older than the last 200.
- **A machine-sync segment that was rewritten longer and then restored reads as received again** instead of "received only in part" for good. The receipt keeps the rejected size and time (`rejected_rewrite`). A receipt that 0.24.1rc1 already marked this way is not repaired.
- **A sound parity report no longer stops verifying after a later audit.** `report verify`, `export` and `import` replay a report with the audit it pins (`audit.audit_sha256`), not with the store's current one, so `parity regrade` in a store that already holds an audit gives a report that verifies. Reports built by 0.24.0 or 0.24.1rc1 verify again if the pinned audit is still in the store. A pinned audit that is missing or was edited is refused by name. `export` carries the pinned audit. `report verify` prints a `note:` (`audit_note` in `--json`) when the store's current audit is another one and is not ok; the check still passes.
- **`report build` keeps result versions apart.** Without `--out`, `X.v2.parity.result.json` now gives `X.v2.parity.report.json`, not `X.parity.report.json`. A file that is the report of another result, another record, or no report at all is not overwritten. When a result was graded again in place, its report is still rebuilt, and a `note:` line says that the earlier one was replaced.
- **A regrade refused for report changes no longer rewrites** `<store>/bundles/<record>.parity.bundle.json`.
- **Without `rejects_with`, a stored refusal is a crash.** A per-input status `rejected` that the script wrote was believed when the use declared no `rejects_with` list (or an empty one), so the cell could pass. It now counts as `crashed`, whoever wrote it, and the reason names the exception and says how to declare it (before any result is recorded). With a list declared nothing changes.
- **A refusal by both sides is named** (`PASSES (1 input refused by both)`), on every surface that shows the headline. A use in which no counted cell compared an output is no longer passed by refusals: its refusal-only cells are `inconclusive`. A cell of refusals beside a comparing cell of the same use still passes.
- **A lost or altered input is refused.** A result records which of the inputs its evidence names the parity store held (`grade_inputs.inputs_held`, `inputs_not_held`). `grade --verify` and `register` refuse when a held input is missing, or any named input's stored bytes are altered, and say which file to restore. Inputs withheld from an import may be missing. A fresh `grade` does not fail: it prints a note, and keeps an input held that an earlier result of the record held. `regrade` and `report`, which verify the result they build on, refuse. An input that was never stored (named by digest only) is noted by `grade`, `register` and the report. A result graded before this records nothing and is not checked for lost inputs.
- **A gate folder near the declaration no longer decides how a result is verified.** `--verify`, `register` and `import` use the gate stages stored in the result (an explicit `--mode-state-dir` still overrides). A fresh grade that reads stages from a folder other than the shipped one prints that folder, and a result graded with any gate weaker than shipped says so in its headline (`weaker gate stages than shipped: ...`).
- **A recorded "port" call that ran the reference's own code no longer passes (G24).** `compared_call` now records which functions ran and which repository commit or installed package they came from. When the port's call ran code of the declared reference, directly or through a wrapper, partial or method, the cell fails with `own_path_not_shown` for every kind of reference, and the result names the function and file. Records with `[parity] control = true` compare the reference with itself on purpose and do not fail.
- **A port that answers with the sealed dump's own values no longer passes.** `compared_call` records the sha256 and path of the data files that the port's call opens. If the call read a file of the dump that holds only reference values, the cell fails with `own_path_not_shown`. If that file also holds other arrays, such as inputs, copying cannot be told from reading an input: the cell is `inconclusive` with `dump_read_unclear`. The result names the file. Pass the inputs to the port, or store them in a file of their own, which is no issue. Files read before the call are not seen.
- **A port that ran with other weights than declared no longer passes.** When the evidence shows the declared weights file with another content, or reports another sha256, the cell fails with `declared_weights_not_used`.
- **Declaring `numpy` as a framework no longer makes every `parity-run` cell inconclusive.** `parity-run` 0.1.1 records that a `python_callable` loaded it. The state of `jax` and `torch`, and what a `cli`, `http` or `wasm` program loads, is still not recorded: `parity-run` now warns at the start, and the result gives the reason and the way out.
- **`parity-run` looks for the reference adapter's module and files beside that adapter**, not in the port adapter's folder. It still finds a target that is only in the port adapter's folder.
- **An honest live `reference_implementation` record no longer needs a hand-written witness.** What `compared_call` measured is enough. A `g24_dispatch` witness that the user wrote still counts, but the result says that it was declared and not measured.
- **`parity-run` records can pass at `production_shape`.** `bth parity ingest` measures `input_shapes` from the bundled inputs, also for bundles of `parity-run` 0.1.0. `[io.input_dims]` in the adapter manifest names the axes. Without it they are matched by length when only one match is possible, and the result says so. A `tier_shortfall` now comes with its reason and what to do.
- **`parity ingest` no longer writes a witness that nobody measured.** Such witnesses in evidence ingested earlier are read as not measured.
- **A claim is supported only by a parity result that still verifies.** `campaign attest-parity`, `claim validate`, `campaign conclude`, `sprint-audit` and their MCP tools now replay the cited result as `bth parity grade --verify` does, each time they run. Before, they read the stored result only, so a claim stayed supported after the result file was edited from FAILS to PASSES, after a cited run was lost, after a manifest, the weights or stored arrays changed, or when newer evidence was not graded yet. A result that cannot be replayed on this machine (cited runs missing here, another bathos version, or graded in another store that cannot be replayed here) is no support either; the message says what to do. The replay needs the catalog with the cited runs: give `--catalog-dir`, or set it in the project's `.bth.toml`. Each record is replayed once per command, which adds a few seconds and reads the weights file again.
- `bth parity grade --verify` says "graded before run X was added: grade again" when evidence was added after the grade. Before, it named an unrelated field (`code_keys`). When a run the result cites is not in the catalog used, it names the run and says how to reach it, not to grade again without it.
- `campaign conclude` and `sprint-audit` print why a parity record does not support the claim.
- **An edited negative control or ingest receipt is refused.** A result now records the sha256 of the control files and `parity-run` receipts its grade used (`grade_inputs.evidence_files_sha256`). `grade --verify`, `report verify`, `register`, `export`, `import`, `audit` and the claim commands check both stored copies of each control and name the file that changed. Before, the same edit to both copies (for example the actor's name or the code that ran) was accepted and exported. A result without this record (0.24.1rc1) is not refused for that alone: an `unrepeatable:` line (`not_checked` in JSON) says what was not checked. Grade the record again to have it checked from then on.
- **`parity readiness` replays the result** as `grade --verify` does, so C2 now names, for example, edited weights. It says so when the replay could not run.
- **`parity regrade` compares with the registered result** unless the newest report beside the declaration is that result's own. Before, it printed `diff=no previous report` and accepted a changed verdict without a reason. It names what it compared with (`compared_with` in JSON), or why it could not compare.
- `parity import` no longer refuses a correct record in which a lost run was superseded. When `--verify` finds several causes it names the one to put right first: a changed import, added evidence, a lost run.
- **`bth bundle import` needs a log-mode catalog, a new one included.** Before you import the cited runs, run `bth migrate --to-log` and then `bth migrate --to-log --accept-residual <the sha it prints>` (add `--no-scheduler` to both on a machine without SLURM; set `BTH_CATALOG_DIR` for a catalog that is not the default). This switches the catalog for every project that uses it. The refusal now says this.
- **Correction to "Upgrading from 0.24.0":** `parity history` shows the grade of 0.24.0 after a regrade only if the old report is still in its default place, beside the declaration. If you wrote the report elsewhere, history shows only the new version. The old report file itself is not changed.
- `parity history` and `report show` no longer advise a regrade when a later result version was clearly graded later: they say to build its report and register it.
- A report and `parity grade` say why the implementation commit is `undetermined`. A report lists the flags of each cell that did not pass, and its "Reasons" line under staleness is named "Staleness reasons".
- `parity register`, `export` and `where-registered` print which bathos graded the result.
- `bth sprint-audit` no longer skips a project whose `bathos.db` only parity had written.
- A negative control recorded again with `--per-input` removes the active array file of the control before it, when a snapshot keeps the same arrays.
- `bth parity supersede` accepts a run made by `parity-run` whose receipt is in the store, on both ends; only a later run replaces an earlier one, and the result and report list the superseded runs. `parity grade` (also `--verify`), `register`, `history` and the claim commands add one line when a result has superseded runs: how many, which, the reason when the catalog holds it, and the cell that read fail while it counted one when a stored result shows that. The line is derived where it is printed; verdicts, headlines and stored results are unchanged. Before, it refused such a run as not found, so a cell ingested by an older bathos could not be replaced.
- Where a result or report asks for a cell to be run again and it already has evidence, `parity grade` and the report now give the whole order: run, supersede, regrade, register.
- `bth parity register` and `readiness` on a store or catalog that cannot be written say which place it is and what to do, in place of a bare "Permission denied".
- `bth parity history` gives one advice for a registered row whose store has another result: register it.
- `bth parity register` no longer reports an environment difference when the same store is only named another way (flag, `BTH_PARITY_STORE`, config).
- The `bathos-campaigns` skill no longer names a `bth lineage --format` option that does not exist.

## [0.24.1rc1] - 2026-12-27

### Upgrading from 0.24.0
- **Grade every parity record again.** `--verify`, `report verify` and `report build` refuse results graded by 0.24.0, because 0.24.1 counts and records more. Use `bth parity regrade`; the old grade stays in the history, and each one names the bathos that made it.
- **Some passes will change, on purpose.** A recorded call that raised fails its cell. A control must cite a finished run. A stored mask makes its cell inconclusive. A cell that cites a run which cannot be found is inconclusive.
- **Ingest standalone-runner bundles again.** In 0.24.0 a second ingest for the same record replaced the first, so a result could read `PASSES 1/1` where the truth was `FAILS 1/2`.
- **Register each result as soon as it is graded.** A failing result that was never registered and is then overwritten leaves no trace.
- **Several records from one machine:** import them all first and then register them. After a parity import, grading or verifying a local copy also needs the cited runs (`bth bundle`).
- **Upgrade every machine that shares a store or a run log.** Older versions cannot read the new bundles. Do not run `bth sync --machine` on a `~/.bth` that an older bathos still reads.

### Added
- **Every parity record says which bathos graded it (debt 4362):** `parity grade`, reports, `report show`, `parity history`, `parity import` and the viz pages show `graded by bathos X`, with the commit and uncommitted changes for an editable or git install. Where a report was built by another version than the grade, both are named. Results of 0.24.0 and earlier show their recorded grader version. Reports from a standalone runner also show `run by parity-run X`. New optional fields: `grader_build` in results and reports, `report_built_by` and `run_by` in reports, the grader version in registration ledger entries, and `graded_by_bathos` and `exported_by_bathos` in export manifests. A chained record's report also names who graded its base, and `regrade --json` has `graded_by`. Nothing stored is rewritten. `--verify` refuses a registered result whose grader fields were edited.
- **Per-machine log sync:** `bth sync --machine <name>` pulls every project's run log from one machine, with no project or remote set up (the run log must be on: `bth migrate --to-log`), and indexes it. A receipt records each log file received, so `bth sync --status` can report files that are missing, cut short, rewritten or have events missing inside them, and a sync that did not finish, without the network. Both then exit 1, also when files are received but not indexed yet. An event lost at the very end of a file is not detected yet. After the first machine sync, `bth verify` from an older version on the same catalog reports the new log files as `log_watermark_shrunk` and it refuses to rebuild the index: upgrade it; nothing is lost.
- **`iterating-deterministic-signals` skill:** a method for improving a rule, filter or scoring function in pre-registered cycles (held-out cases, controls, stop rules, exit dossier), with an invented worked example.
- **`porting-with-parity` skill:** a staged process for ports and reimplementations: agree the goal with the user, analyse the reference, read the target's docs, seal golden fixtures or build an on-the-fly harness, argue the benchmark's fairness, then port and compare, with an adversarial check at each stage. Includes a port-plan template, guidance on numerical shortcuts and the clean-room command order.
- **Parity explorer pages in `bathos[viz]` (`#4253`, Sprint 210 `b2`):** `bth view` serves read-only `/parity` (record list with state labels, a banner above 1000 rows), `/parity/records/<id>` (report embedded in a sandboxed frame, version selection with `record_sha256` and `report_version`, superseded and tier-chain state, and bundle members as status and reason only), `/parity/records/<id>/history`, `/parity/records/<id>/diff/<a>..<b>` (`version_a`/`version_b`), and `/runs/<run_id>` for loaded runs. Every read goes through `bathos.viz.parity_data`; no route serves store member bytes. New `bth view --parity-store DIR` option. `GET /` is unchanged unless the new `parity_link` argument is set, which `bth view` sets. A relative `--parity-store` resolves against the current directory. A store directory that does not exist is an error naming the path and the setting that supplied it, not an empty list. Every parity page shows the resolved store path. The record page lists the report's evidence runs and links only those `bth view` loaded. The history page counts declarations and lists report versions with their cell verdicts and diff links. A record beyond the 1000-row listing cap is served from the full index. Unreadable report files show their reasons on the record page. Identical copies of one report count as one candidate; two different reports at the same record, declaration and version are both marked CONFLICT and none is called LATEST. A report is called LATEST only when it is the newest readable version of the newest declaration in a readable ledger that lists every declaration of the record, its T0-T2 hashes match (this finds accidental edits, not a report whose hashes were recomputed), and the result it grades beats every other local result of that declaration on both file version and grading time (`grade_inputs.as_of`, by more than 60 s, because a clock can step). Otherwise the report shows OUT OF DATE, also when a local result cannot be read or has no usable grading time, so a regrade within a minute of the grade shows OUT OF DATE until it is regraded again. `parity report show` prints the same note; runs flagged after the report was built are not considered. The list and record pages show the report's result and cell verdicts, and a report graded against another parity store path says so; an older declaration shows OLDER DECLARATION, and a report that fails the hash check, including one written by a bathos version that formats badges differently, shows NOT VERIFIED (never green), and says "older badge format" when only the badge wording of an older version differs. An imported report beside a local report or result for the same declaration is listed as IMPORTED, NOT USED, and an imported report is labelled as imported. Evidence runs list their outcome, validity state and uncommitted changes as recorded in the report, and are marked CHECK unless every recorded field is known to be good (outcome `pass` or none). Text that cannot be encoded as UTF-8 is replaced with `?`. A report nested thousands of levels deep still gives a server error on its record page (known, not fixed).
- **Imported records in parity history:** `parity history` lists imported records, so a bare id may become ambiguous; use `<record_id>@<sha12>`. An imported report is marked `[imported report]` (`report_source`) and is not used when there is a local report or result for that declaration, found in the store, beside a declared or registered path, or beside the declaration named in `[parity.records.<id>]`. A local report that is only elsewhere on disk is not seen. Paths recorded by the exporter in ledger, declaration and registration files are not followed: each import lists the files it added in `<store>/import_provenance/`, which `parity sync` sends before the ledger. `history` and `history diff` mark a report that fails the badge check (`[NOT VERIFIED]`, `[OLDER BADGE FORMAT]`) or does not grade the newest local result (`[OUT OF DATE]`), in `report_check`, `report_stale` and `report_note`. `parity import --out-dir` writes a `<file>.imported` marker beside each record file it creates, and refuses to overwrite a differing file that no import wrote. Stores filled by an import from an earlier build have no provenance list. After a local re-declaration of an imported record the store may still hold only the exporter's path; name the declaration in `[parity.records.<id>]` or register it. A badge rebuilt from a result is marked as such and is checked for newer results in the same way, and `report_note` says when a row does not show the newest local report. Each version lists the `withheld` members of an imported report with their reasons.
- **`bth doctor --clock`:** samples the wall clock against the boot clock for 10 s and reports a step (see `docs/clock-steps.md`). Off by default because of the wait.

### Changed
- **A negative control must cite a finished run and carry recorded calls (G23, debt 4440).** A control counts only when it cites a completed, unarchived catalog run of this project (`--nc-run-id` too, if it differs) and carries `compared_call` records that produced the arrays it stores. Under a sealed reference its reference arrays must always equal the dump's members, paired by name one cell at a time, also when a reference call is recorded; a derived reference needs the whole member plus a slice spec, or its own sealed dump. Its port arrays must differ from the reference and from the port arrays that passed: a per-cell control is compared with its cell, one that names no cell with every passing cell of the use. A raised call that `rejects_with` does not list, and `--per-input` outside behavioural or per-input uses, do not count. A control that swaps two outputs counts as a broken port. `bth parity grade` and the report say why a control did not count.
- **Run stamp on recorded calls.** A call made under `bth run` stores `bth_run_id`. A stamp naming another run is refused; a call without one still counts, and the report marks the control "not tied to a run". Call records are written by the caller; they do not prove that the code ran.
- **Results graded before this** still pass `--verify`, `report verify`, `register`, `export` and `import` under the same grader version when nothing above or below changes their cells. When a control no longer counts, record it again from a new finished run and regrade. An old result whose control did not count and now does (for example one that recorded only the port's call under a sealed reference), and an old result with a raised call beside a returned one, no longer reproduce: `--verify` says which rule changed, and you regrade. A recorded control is never rewritten. As before, a different grader version does not reproduce an older result's bytes.
- **A recorded call that raised now fails its cell.** Before, a raise beside a returned call was ignored and the cell could pass. A raise that is not an agreed rejection (listed in `rejects_with` on both sides, or stated per input) fails the cell; the result, report and `bth parity grade` name the exception and the input, and per-input cells count refusals as refusals. A pre-registered `policy_difference` discrepancy may cover a deliberate refusal as a declared deviation. With `rejects_with` declared, only listed exceptions and exit codes are rejections. **Regrade** records whose evidence holds a raised call.
- **Which actors count as different (debt 4441).** When one agent has a `dispatch_id` and the other has none, they are now the same if their `session_id` matches, and are not shown to differ if a session is missing. New `.bth.toml` key `[parity] same_agent_rule`: `session` (default), `require_dispatch_id`, or `dispatch_only` (the previous behaviour). A misplaced or misspelt `same_agent_rule` key is warned about by `bth parity grade`. The rule is recorded in the result and shown in the report; `--verify` refuses a result whose rule differs from the project's. Amend, registry review and lint record no rule, so they never apply a looser project setting; they use the default instead. The private helper `_nc_failed_gating_metric` now returns False for a sealed-reference control without a reference call unless `sealed_reference=` is passed.
- **`bth blast-radius assess --commit` / `--commit-range` can now answer `unknown`** (and so can the MCP tool). A run used to be `unaffected` whenever no changed file appeared in its command, arguments, sidecar, manifest or metadata, although it might import that file; and a run that named the file from a branch that neither predates nor contains the fix was `unaffected` too. Both are now `unknown`, unless every changed file the run does not name has a documentation or image suffix and the files it does name are unaffected, or it was run clean from a commit that contains the fix. bathos still does not trace imports. `unknown` runs are listed with the changed files and a warning, and are **not recorded**: verdicts, gates and parity cells do not change. `--save-unknown` (MCP: `save_unknown=true`) records them: each then reads as `unverifiable`, gates require `--ack-unverifiable`, and passing parity cells turn inconclusive. A recorded `unknown` or `unverifiable` match does not weaken a stronger flag, on a run or a campaign, and clearing that flag brings it back; clear again to clear it (`still_unknown`, `still_unverifiable`). The notice counts the records written. Runs of another project whose commit is not in the repository are never recorded. Shadow triggers record no `unknown` marks. bathos 0.24.0 and earlier ignore `unknown` ledger records.
- **Finding runs with unpushed code are refused by default (`#4272`):** `bth run`, `bth submit` and `bth run --bth-on-remote` refuse a finding whose code is not on a pushed branch; advisory runs warn and run. A refused `bth run` prints one short JSON object on stdout and pasteable git commands on stderr. A finding is a run in a `validation`, `ablation`, `production`, smoke or unknown stage, in a campaign, with a parity record or deciding check, or from a finding directory. **This can break a workflow that ran before:** unpushed finding runs, and finding scripts outside git, now exit 1. Override once with `--bth-allow-unpushed-reason` (MCP `allow_unpushed_reason`), or set `[run.pushed] policy` to `warn` or `off`. Expect new stderr lines: advisory runs (such as stage-less sidecars and benchmarks) warn on unpushed code, and a project with no pushed branch prints a `no_remote` note, silenced by `[run.pushed] no_remote = "off"`. `bth show` and `bth campaign add` report runs that were not verified as pushed, and the limits of a pass. Working on the default branch, each edited run is published to a new `bth-run-<sha>` branch; pushing new code can refuse jobs still queued on the cluster.
- **A failed run is not claim evidence (owner decision):** a run whose status is `failed`, `crashed`, `killed` or `abandoned`, or whose recorded exit code is not 0, is not counted, whatever its outcome label says. This includes runs stored before this change, and a post-mortem `verdict_override` that relabels such a run `pass`. `attest-parity` and `claim validate` refuse it, the parity confound check reports it as uncontrolled, the Union Gate does not count it (`conclude` prints why and `claim_coverage_<id>.json` lists it under `not_counted_runs`), `requires_pass_stem` is not satisfied by it, and the closing check matches it only when it carries a non-pass label and no override. The override stays on the record. A script that exits non-zero to report a partial result under a custom label is now refused too: exit 0 when the measurement worked.
- **E-values of failed runs are capped at 1:** a failed run's e-value is capped at 1 (it can count against a hypothesis, never for it), and a stored or imported e-value above 1 is read as 1 by campaign review, the sequential stopping rule, the HTML report and the log-mode fold.
- **Claims and campaigns refuse a parity record with required cells that never ran (owner decision 2026-12-22):** `attest-parity`, `claim validate`, the confound check, `conclude` (confirmation and sequential campaigns become `confounded`) and readiness C10 refuse it, using the coverage `not_run` count, or the cells when a result has no count. A `decision_scope` does not exempt a missing cell. A record chained to such a base record, or to a base result that cannot be resolved, is refused too. Stored grades, badges and hashes are unchanged.
- **The report names the commit that was measured (debt 4325):** results, reports, badges, history and readiness C8 take the implementation revision from the counted evidence runs (`grade_inputs.implementation_revision`). A differing declared commit is shown as `declared at <rev>`; differing or missing commits show as `mixed` or `undetermined`, with a risk flag, and C8 is unmet when the commit is unknown (except `black_box`). `bth run` now records which files the script's interpreter would import for each editable package, and the script's and working folder's repositories. The commit is taken as the implementation's own only when, for every counted run, the package is imported from tracked files of one checkout (the port's own checkout included); with a parity store, the files the run loaded must match that commit, so a `sys.path` change inside the script is seen. Without that record only the import lookup is checked and T1 carries `implementation commit confirmed without a loaded-files record`. Otherwise (wheel install, nested worktree, ignored build folder or compiled extension, another package name, a copy shadowing it, runs recorded by older versions) T0 and T1 say `run-script checkout` and carry a risk flag, even when the commit equals the declared one. A port whose compiled extension is built in place and git-ignored is therefore not confirmed. `parity-run` commits are marked as stated by the adapter.
- **Verify needs a regrade for older results:** `bth parity grade --verify` refuses a result without `grade_inputs.implementation_revision`. Older bathos cannot verify or import the new reports, so upgrade every host.
- **A result never reads as a bare `PASSES` while something is missing (debt 4330).** When a required cell has no verdict because it never ran (a harness that caught an exception and wrote nothing included), the badge, report, history, claim messages and `bth parity grade` say `PASSES (PARTIAL: N not run)`. When a passing per-input use tolerated refusals by the port, they say `PASSES (2 inputs refused by the port)`; the same applies to `VALID` and `PASSES EXCEPT DECLARED DEVIATIONS (n)`. Waived and not-covered cells stay on the coverage axis and are not "not run". The stored clause value is unchanged, so old records still verify. A report built by 0.24.0 keeps its stored badge bytes, and `bth parity report show`, `report build`, history, readiness and import print the badge with the new headline; a result graded before this cannot say which side refused, and reads `refused by one side` until regraded. A gap anywhere down a chain of records is named with the record it is in (`1 not run in base <record_id>`). A chained record graded before this did not keep what its base missed: it is read from the base result in the store, and where that cannot be read the headline says `base <record_id> coverage unknown: restore its base result, then regrade`. Only cells the verdict counts enter the headline; exploratory and below-tier cells do not. A bare number means cells; inputs name their unit (see "Reading a parity headline" in the user guide). Inputs of a per-input cell that no run wrote a result for are named too (`PARTIAL: 2 inputs not run`): a threshold could pass the cell without them. A result now stores these counts (`headline_counts`), separately for the result and for its dual display, so `as registered` names the gaps of the registered run even where an amendment dropped those inputs or cells. A dual display graded before this says `coverage unknown: regrade`, and so does an older result that can be read two ways about which cells it counted. A markdown rendering saved beside a report made by 0.24.0 is reported stale by readiness criterion C7; render it again.
- **A partial record no longer satisfies a claim binding or readiness.** A claim bound to it is `uncontrolled`, and criterion C10 is unmet. So is one whose own or base coverage is unknown.
- `[parity] strictness = "inconclusive_allowed"` now warns that it has no effect: an inconclusive cell always keeps its clause from `PASSES`, which is what `inconclusive_blocks` (the default) says.

### Fixed
- **An imported record verifies in the importer's store:** `grade --verify`, `report verify` and `register` replayed an imported result under this folder's project instead of the exporter's, so a `parity-run` record that `parity import` had verified was then refused (`field code_keys was None`). They now use what the import used.
- **An imported record says what was not checked:** `grade --verify`, `report verify`, `report build`, `register`, `parity history` and the viz record page now repeat what `parity import` said when weights were left out of the bundle or members were withheld (`unrepeatable:` lines, `not_checked` in JSON). A failed verify names the withheld members. A weights file present in an import is always hashed. `report verify` accepts a withheld input, as `grade --verify` does. An import refused because this store's ledger has its own entries now says what to do.

- **A stored mask no longer counts as data in built-in metrics.** A `distributional` or `association` cell that stores a mask (`mask`, `masks`, `mask_1`, `x_mask`, `pad.mask`, any case, or the use's `mask_key`) and uses a built-in metric is now `inconclusive`, with the reason, instead of passing or failing on the mask values. Records with stored masks need a regrade, and their results can change. `--verify` of an older result asks for a regrade.
- **A claim is now decided by the newest parity result.** An older passing result, or an older report, no longer keeps a claim valid after a regrade fails. If the newest local result cannot be read or determined, or the store's import list cannot be read, the claim does not validate, and the message says which file to restore or remove, or to regrade. A readable higher version settles an unreadable file, and another record's file never blocks. A date-only `--as-of` is read as midnight UTC. A pass graded in another store does not cover a failing newest result of this store. The result last registered in this store counts too, from the store's own copy, even after its file was overwritten by something else (a later grade of the same file into this store replaces it); `bth parity history`, the explorer and `report show` use the same list. A failing result that was never registered and was overwritten leaves nothing to compare. A result registered with bathos 0.19.0 to 0.22.1 has no stored copy: a result this store graded after that registration stands, and otherwise the claim asks to run `bth parity regrade` and register the new result. An imported result does not outrank a local one. A claim pinned to a declaration (`record@sha`) is judged on the newest result of that declaration, and validation notes when a newer declaration's result does not pass. Some claims that validated before may now be refused.
- **Distributional results say what they do not show.** A new result lists, for each distributional use, that the built-in metric compares averages only and treats every stored value as independent, or that a project's own metric was not checked for this. `bth parity grade` prints these lines. Badges and older results do not change.
- **`bth cleanroom audit` leaves the transcript search not clean or incomplete on missing evidence:** a declared spec that is not passed with `--spec`, a record with no `spec_sha256`, a spec other than the last declared one, no upstream source read from `--upstream-checkout`, an implementer session without a `session open`, seal or transcript, a transcript with no tool call, fewer subagent transcripts than `Agent` calls, overlapping segments, changes to the declared paths after the seal or between segments (unless a person's judgement covers the commits), an `--upstream-checkout` that is not under a path the deny policy denies, a sealed commit that is no longer in the history of HEAD, and a hook denial that no collected transcript contains. `--require-l3` fails in each case.
- **Audit arguments no longer replace recorded values:** base commit, implementation paths and deny policy come from the ledger and declaration. A `--base-commit`, `--impl-path` or `--policy` that differs from them, or that nothing recorded can check, leaves the transcript search not clean or incomplete and is named. The values used are in the audit JSON (`inputs`) and the text output.
- **L2 needs a hook decision for every tool call that ran:** calls are matched to hook decisions by `tool_use_id`, which the hook now logs (argument digest as a second check, and as the fallback for older log entries). Request copies of a message in a transcript are scanned but not counted. Calls rejected before they ran, and failed subagent spawns, are listed and need no decision or subagent transcript. L2 is also withheld when the latched policy is not the declared `deny_policy_sha256`. `bth cleanroom policy evidence` no longer reports L2 after a latch with no hook decision.
- **Open to seal is a position in the deny log, not a time:** `session open` and `seal` record the log's length and hash. A clock jump no longer drops a decision; a log changed before either point is named. Segments opened or sealed by an older bathos get L1 and an incomplete search.
- **A hook decision that no transcript holds leaves the transcript search not clean or incomplete**, not only a denial.
- **`L2-os` is no longer awarded:** `canary verify` tests its own sandbox, not the session's. The command stays.
- **A denied file attached to the conversation leaves the transcript search not clean or incomplete.**
- **Stored audits show their age:** `bth parity audit` gives no current level for an older audit format, or after HEAD, the declared spec, the record's declaration, sessions, judgements or denials, or the uncommitted files under the declared paths have changed.
- **Judgements come only from the store:** the `commit_judgements` and `spec_adjudications` arguments are removed, and a commit attribution must be a person's `issue_clean_room` judgement.
- **The search is written in words:** the audit prints for example `L1; transcript search clean (arguments of 6 of 6 tool calls searched)`, or `not clean` or `incomplete` with the reasons, and says that the search is separate from the L levels. The stored field `l3` and `--require-l3` keep their names.
- **No specification, no level:** a record whose declaration names no `spec_sha256`, or that has no readable declaration, gets `none`, not `L1`. `bth cleanroom policy evidence` does the same, also for a session that was never latched.
- **L1 means one thing:** the record declares a specification. It does not show that the specification existed before the code.
- **Broken transcript lines** are named with their line numbers by the audit and by `session seal`. Complete records on a line are read; a cut record gives no L2 and no clean search.
- The audit lists roles that were never registered, and now asks for a `session open` for a session named only in a commit trailer.
- Older records can still be audited, and get a lower level with the reason where evidence is missing.
- **`bth parity amend`** refuses a `spec_sha256` list that does not keep the declared entries in order.
- **Everything must be accounted for:** a declared implementer session that was never opened, a session with hook decisions under the record that was never opened, a hook decision before a session's last seal (also between segments) that no transcript holds, a tool result without its call, and a subagent transcript that its result names and that was not passed, each give no L2 and no clean search.
- **A shell command that the user ran with `!`** in any collected transcript is searched like a call and takes L2, because no hook sees it.
- **A request copy that compaction numbered again** (`earliercard_`) no longer counts as a second call.
- **The reader names what it does not understand:** it keeps one list of record, content-block and attachment types. Any other type gives no L2 and no clean search, with its count and name.
- **Calls that the API runs itself** are listed and searched. `advisor` gets a notice beside the level; every other one takes L2, and a clean search when its input does not say what it reached.
- **Attached paths inside lists** (instruction files, diagnostics, skills) are read.
- **A session that the hook logged and nobody opened** gives no L2 and no clean search also when its transcript is passed.
- **Named sources and children:** a session or subagent that a transcript names as its source or its child must be collected, or there is no L2 and no clean search.
- **Old Markdown reports:** a stored `.md` of a clean-room record from 0.24.0 reads as stale in readiness, because the level sentence changed. Render it again with `bth parity report render <report.json> --out <report.md>`.
- **Known limits:** nobody has run the hook in a live session yet. A merge commit after the first implementer open gives `UNMAPPED_COMMIT` even if it touched no declared path.
- **Parity report:** for a clean-room record, the rendered provenance section names `bth cleanroom audit` as the source of the level instead of "not computed".
- **Limits:** the deny log is not tamper-evident. The audit shows that violations were looked for in the records it was given, not that the author was independent.
- **Large pulls no longer hang:** `bth sync` and `bth parity sync` read rsync's progress from the stream it is printed on. Before, a transfer of a few thousand files filled an unread pipe and stopped. File counts are now correct, rsync's own error text is reported, and the 120 s limit ends the wait even when the ssh child outlives rsync.
- **Interrupted syncs no longer leave truncated files:** a file cut off by the time limit kept its final name, and later syncs skipped it. It is now discarded and sent again. Files truncated by earlier versions are not repaired: delete the short copy and sync again.
- **Less repeated work when indexing:** events indexed by older versions have their hash saved once instead of recomputed on every import (about 6 s of CPU time each, with 67,000 events).
- **Legacy records imported on two machines** are recognised as the same record instead of quarantined as `eid_conflict`.
- **First pull into a fresh catalog:** `bth sync --pull` creates the local runs directory instead of failing with rsync exit 11.
- **Parity ledgers cannot fork silently:** `bth parity sync` compares the ledger and judgement chains first, and refuses with `parity_ledger_fork`, pushing nothing, when both hosts appended. It also refuses when either copy is unreadable, edited or missing an entry. Entries that exist only on the remote are reported (`remote_ahead`).
- **Declaration blobs are pushed:** `bth parity sync` sends the declarations that ledger entries name, before the entries. A declaration blob missing from the local store makes the sync report `ok: false`.
- **Shared parity stores keep their permissions:** `bth parity sync` no longer copies the sender's folder modes and group into the remote store, which could close a group's store to its other members.
- **Log mode: superseded, voided and archived runs are hidden again** in `ls`, `find` and the MCP list tools (a stale validity cache was accepted). If validity cannot be computed, `ls`/`find` now fail and say so; `--include-superseded` lists everything, unchecked. Resolving validity for a whole catalog also uses less time and memory; the memory saving is lost when a defect registry names `output_metadata`.
- **One verdict per run when two checkouts share a project slug.** In log mode a run is now checked against the defect registry of the checkout it ran in. Before, the lookup for that checkout never matched, so runs were checked against whichever checkout of the project came out first. `ls`, `find` and the MCP list tools say when checkouts hold different registries.
- Log mode: an event that changes no run, ledger or checkout no longer makes the next read rewrite the validity cache.
- Legacy mode: the validity cache is rebuilt when a run row is updated in place. A change to `output_metadata` alone is still not noticed.
- `bth blast-radius assess` now also assesses runs already flagged `affected`. They are hidden, and were skipped, so a second bad commit left no record against them. An anchor already recorded for a run is not written twice. An exemption for one instrument defect (`--anchor-kind dependency_range`) no longer stops a run being assessed. Superseded, void and archived runs are still not assessed, and are now named: `not_assessed_run_ids` and a warning. Clearing a run still clears every `affected` flag on it, including another commit's; `clear` now lists every mark it removes that `--anchor-kind` and `--anchor-value` did not name exactly (`also_cleared`, and on stderr), so a `clear` with no anchor lists them all, each with the command that assesses it again. The notice for saved `unknown` runs prints a `clear` command that names its anchor.
- `--commit` and `--commit-range` store full commit hashes. A branch, tag or short hash was stored as typed, so a later commit under the same name was treated as already recorded. Marks made earlier under a name or short hash are not rewritten.
- A renamed file is matched by its old name too, and file names with non-English letters are matched.
- A superseded run can no longer raise a sequential campaign's e-value (`campaign review` and `sprint-audit`): a superseded pass stops counting, and a superseded fail still counts against it.
- A first assessment of many `affected` runs no longer reads the catalog once per run.
- A wall clock that steps back (seen under WSL2) no longer makes an older blast-radius ledger record win over a newer one for the same run, campaign or claim.
- When a run has several supersessions, the one declared last wins. A chain (A to B to C) is still not followed.
- `bth supersede add` accepts id prefixes (stored as full ids; before, a prefix hid nothing), and its event goes to the owning project's log when that project is present. Supersessions declared with a prefix before the upgrade still hide nothing until they are declared again.
- `bth migrate --to-log` now carries supersessions into the run log. A catalog migrated by 0.24.0 or earlier lost them, and the replaced runs are listed again: `bth doctor` reports how many, and `bth migrate --import-legacy` restores them from `bathos.db.frozen`.
- `bth query blast-status run` and `bth blast-radius clear run` (and their MCP tools) accept a unique id prefix, and refuse an id that matches no run or several. Before, such an id read `clean` or `cleared` while the run stayed flagged.
- `bth show --include-superseded` reports `is_superseded: true` for a run replaced with `supersede add`.
- After upgrading, restart running `bth-mcp` servers: old and new processes rebuild each other's validity cache.
- `bth parity report show/render --include-t3` marks withheld arrays as withheld; array member ids are now the bundle sha256 (before, the canonical digest). This changes existing report output. (#4253)
- **Parity history with unreadable files (`#4295`):** one unreadable report, result, declaration, registration or saved manifest no longer fails `parity history` and `history diff` for other records. Files that may belong to the request are listed in `unreadable_files` with `partial: true`; files of other records are counted in `unreadable_other_records`. Undecodable or deeply nested JSON, a non-string `record_id`, and an unreadable imported directory are reported the same way. A JSON object with no `record_id` key at all (for example a stray `index.json`) is not a record and is skipped, as before, unless it has a report's or result's file name. A bare-id diff is refused when an unreadable file may hold another match; `<record_id>@<sha12>` still works. A partial history exits 0, so check `partial`. An unreadable ledger still fails the call. A declared or registered version with no ledger entry (for example after the ledger directory is deleted) does not fail it: history and history diff print a warning and set `ledger_note`.
- **A bundle installs only what export writes:** `parity import` refuses a bundle with any other store member (for example under `reports/`, `imported/` or `import_provenance/`). A `results/` member is accepted only as the result of a chained base record, and it is listed in `import_provenance/`, so it does not count as this store's own grading.
  - **Stores that imported with 0.24.0** have no such list and can show the exporter's files as their own: import the bundles again into a **new** store. Importing again into the old store does not repair it.
  - **Bundles from separately graded projects** clash on ledger and judgement entry numbers and cannot share a store: use one import store per bundle, or grade all the records in one shared store. A regrade of an already imported declaration is also refused; import it into a new store.
  - **Known limit:** after `parity sync` from an importing store back to the exporter's store, the import list can hide the exporter's own report there (NO REPORT). Do not sync an importing store into the exporter's store.
- **Withheld reasons survive import (`#4296`):** `parity import` saves the validated `portable_manifest.json` beside the imported report, written with the record files it describes; a later import replaces the manifest, and replaces the report only when its file name is the same. The report is verified on a scratch copy first, so a refused bundle, or a process killed during verification, leaves nothing in the store or `--out-dir`. A failure while installing deletes the files written and restores the ones replaced (new content-addressed blobs stay); a process killed while installing can leave part of a verified bundle. Imports into one store wait for each other (`<store>/.import.lock`). Re-importing the same bundle is idempotent, and importing a second declaration of a record into a store that already holds it is still refused by the store. `parity report show` and `parity history` show the saved reasons. A record file may not take the manifest's name. The import result has a new `manifest_path` key. Records imported earlier have no manifest: they still read, but `parity report show --include-t3 --verify` still fails with `TIER_LINK_BROKEN` when members were withheld; re-import the bundle to heal it. `parity history` reads withheld reasons only from the default `imported/<record_id>/` folder; after an import with a custom `--out-dir`, only `parity report show` shows them. `parity report show` and the bundle member table list compared calls as present instead of absent.
- **`bth submit` accepts a quoted multi-step command without `--name`:** the default job name took everything after the last `/` of the command, so a command such as `'bth run -- python scripts/a.py; bash b.sh'` put spaces into the job name line and Slurm refused the job. The default is now the base name of the first word.
- **A stored run is judged by the sidecar it ran with:** if the file has changed, is unreadable or is gone, the frozen copy is used; with none, only the label rules apply and a warning names the run. The changed file is never used. A run that recorded no sidecar sha256 is still read from the file, with the same warning.
- `non_null_rejected` and `not_h0_rejected` forms are not pass-direction.
- The assumption and decision-scope refusals no longer name a `--force-verdict` flag that does not exist.
- **A supporting result is not read as a failure by its name:** a label listed in `[controls] positive_outcome` (not in `negative_outcome`, not reserved) is pass-direction whatever its name, and so are `null_rejected` and `h0_rejected`, also with a prefix, which repairs stored runs. `rejected` and `hypothesis_rejected` stay non-pass, and `fail` is always non-pass. The Union Gate, e-values and the contradicted-citation check use this one rule.
- **More `campaign_confounded` reminders can open**, because more campaigns now conclude `confounded`.
- **A git-ignored compiled library in a port's package folder leaves its commit unconfirmed with a parity store too** (`.so`, `.so.N`, `.pyd`, `.dylib`, `.dll`): a library opened with `ctypes` is not in the loaded-files record.
- **A contradicted clause names the run**, its outcome and any `verdict_override`, and says what to do. `bth parity grade` says why a commit is unconfirmed. `bth compact` says when it rewrites stored e-values.
- **A finished run whose outcome is `fail` no longer covers a Union Gate clause**, with or without `is_residual`; it contradicts the claim. The gate now uses the same pass-direction rule as the evidence checks, so `rejected`, `*_failed`, `*_invalid` and `[controls] negative_outcome` labels count the same way. Concluding an earlier campaign again can give a different answer.
- **Exit code of a `completed` run:** the Union Gate, a premise's `sensitivity_check` and the protocol-parity baseline now refuse a run that records `completed` with a non-zero exit code.
- **A run that stored no cell evidence no longer decides the measured commit:** a reference-only run named for a cell could make the implementation revision read `mixed`.
- **A failed run does not set a campaign's stopping threshold.**
- **`bth cite` shows the run's status and exit code, a post-mortem `verdict_override`, and says when the run is failed and so not evidence.**
- **A refused `bth parity grade --verify` gives the commands that regrade** (changed grader version or missing fields) and no longer says bytes were regenerated when none were.
- **A slow `git` while grading an amended record** refuses the grade and names the command; the limit is 60 s, was 5 s.
- **`bth run` passthrough campaign mistake (`#4299`):** `--campaign` and case, underscore or hyphen variants of a real `bth run` option are still passed to the script, but `bth run`, the MCP `run` tool and `bth submit` now warn and name the real option. A `--` on the command line silences the warning, and a failure inside the check does not stop the run.
- **Crashed runs keep no passing outcome:** a run that exits non-zero with a pass-direction label (`pass`, or a custom name that is not a fail, marginal, rejected, residual or negative-control label) is stored as `error`, with the exit code and label in `outcome_error_reason`. Older runs are not rewritten, so a query on such a label no longer finds new crashed runs. The `outcome_failed` and `adversarial_check_fired` reminders are keyed as before.
- **Refused remote outputs and run-log launch failure:** both now store the run as failed with outcome `error` and no tentative `pass`. If the run log cannot be written at all, the run stays `running`.
- **Non-residual fail counted as pass in evidence (debt #4342):** e-values, the contradicted-citation check and an exploratory run's tentative label use the pass-direction rule. Existing campaigns change numbers: legacy storage rewrites them at the next `bth compact` or `conclude`; log mode when the campaign next gets a run or on `bth compact --rebuild-index`. `is_failure_outcome` and the reminders keyed on it are unchanged. The `citation_contradicted` reminder follows the pass-direction rule, so it can now open for a citation on a non-residual `fail` run where it did not before. A failed, crashed or overridden run never opens it.
- **Drift baseline scoped to one project:** another project's script with the same relative path no longer blocks a run. After a project rename or another `--project-slug`, `bth run` warns (`sidecar_drift.not_enforced`) and does not block.
- **Grade line and declare note:** `bth parity grade` states `partial (N not run)`. `bth parity declare` on an unchanged file prints the stored commit and says the current one was not recorded; the parity-report skill now shows a `bth parity amend` command that runs.
- **Order of a run and its declaration when the wall clock steps (debt 4439):** a parity-bound `bth run` now records the ledger position it read at launch. G03, the registered-declaration choice and `bth parity audit` use it before timestamps. The amendment, discrepancy, negative-control, confirmation-run and supersession checks of the grader use the same order. A run or ledger entry whose writer saw the clock step, with no ledger position to decide and stamps within the step plus 60 s, is `order unknown`: confirmatory cells cannot pass, and the result and report give the reason. Records without these facts are compared by timestamps as before. Bundle ingest, standalone bundle anchors, approval expiry, campaign and observation ordering, and the drift-check (G08) and proving-record (G09) freshness cut at `as_of` still read timestamps only. A step that starts and returns between two clock samples is not seen.
  - A run that read another copy or an earlier form of the ledger (synced copy, moved or re-created store, renamed host) is `order unknown` when the timestamps alone would put it after an entry it did not see.
  - A run of unknown order is not used and no other run takes its place. An evidence run against the first declaration or the current negative control is run again; everything else stays blocked for that record, and a new record version ends it (`docs/clock-steps.md`).
  - A clock step seen anywhere while a run was recorded counts against its start stamp. `bth run` warns. A run entirely inside one wrong reading is not detected.
  - Results record the store key, the runs compared and the notes made (`grade_inputs.order_check`), so `--verify` and a portable import replay them.
  - `bth parity grade` prints each reason on stderr, the HTML report lists them, and readiness C3 is not met while one stands.

### Evidence made elsewhere
- **Parity bundles carry `parity-run` evidence (debt 4391).** `parity export` now includes the ingest receipts and the blobs they name; before, the import failed with the evidence run unknown. A bundle with receipts is `portable_record.v1.1`, which 0.24.0 refuses before writing anything. Export refuses when a cited evidence run is in neither the catalog nor a receipt. `parity sync` pulls receipts, and refuses one that differs from the local copy.
- **A second ingest no longer replaces the first run's receipt (debt 4419).** Each run has its own `standalone_runs/<record_id>/<run_id>.json`, and is ordered against its own bundle's anchor. The single file of an older store is still read and never rewritten. Ingesting the same bundle again changes nothing; the same run id with other content is refused. `ingest` also refuses a `per_input` cell, whose per-input table a `parity-run` bundle does not carry.
- **A bundle with a per-input table imports (debt 4492).** Export left out the blobs that cell evidence and the declaration name (input bundles and the corpus list), so the import failed with "regenerated bytes differ".
- **`bundle export --include-outputs` no longer drops outputs silently (debt 4363).** A run that is not compacted yet now exports its outputs, and an output folder is exported file by file. Any output that cannot be included (missing, a symlink, an unreadable file or folder, an empty folder, outside the worktree, a name with a backslash or not UTF-8) is named and nothing is written, unless you pass `--allow-missing-outputs`. A bundle with folder files or omissions is bundle version 2, which older versions refuse. `bundle import` reports `omitted_outputs`.
- **A file changed after the run is not shipped as that run's output.** New runs in a legacy catalog record each declared file's SHA-256 as the run ends (under `run_end` in `output_metadata`, kept through `bth compact`), and that hash alone decides. For files inside a declared folder, new runs list each file's name, size and modification time as they end (up to 10,000 files per folder; no content is read): a listed file that is unchanged travels, a listed file that changed or is gone refuses the export, and a file that appeared later is named in `omitted_outputs` as "appeared after the run", does not travel and does not refuse. So runs sharing one output folder each export the files they ended with, which includes files of earlier runs there. For older runs and larger folders a file is left out as "changed after the run" when its modification time is more than 60 s after the run ended, when it was modified after the run ended and a later run declared the same path, or when it differs from a hash recorded for it; `--allow-missing-outputs` exports every other file and leaves out only those, and in a log-mode catalog the message also names `bth outputs adopt`. This cannot see every change, and it can refuse a file that was only copied without its modification time. Files hashed at export are marked `hashed_at: export` in the manifest and listed as `outputs_hashed_at_export`; they are no longer labelled `run_end`.
- **A run killed while its outputs are being hashed is still recorded as finished**, with its outcome and without hashes. The finished run is now stored first and the hashes are added afterwards, in both catalog modes. Such a run with declared `[outputs]` roots has no hashes of them, which `bundle export --include-outputs` names as "never hashed".
- **A failed run that never wrote a declared output no longer blocks export.** It is listed in `omitted_outputs` as "not written by the run", as is a file there that is older than the failed run.
- **`sync --pull` goes on past a run that cannot be pulled.** The others are imported, the result is `ok: false` with `failed` naming each run and why, and the command exits non-zero. With `--with-outputs` it now fails on omitted outputs; it takes `--allow-missing-outputs` (the remote needs a bathos that knows it).
- **Importing the same run again works** after its files changed or the source catalog was compacted: the run is `already_present` and the first import is kept.
- **`bundle export` refuses a bundle that import would refuse** (more than 50,000 files, a manifest over 4 MiB, events over 64 MiB, and so on), and `--extract-outputs` handles long file names.
- **A lost run is no longer left out of a grade.** A cell with evidence whose run is in neither the catalog nor a readable receipt is `inconclusive` (a `fail` stays a `fail`), with the run named and `bth parity grade` printing `RUN NOT FOUND`. It used to read as not covered (or not run), so a failing cell could drop out of a passing result. This also holds for a catalog run that is missing, and for grading without the catalog. Likewise, a cell that one ingest lists as not exposed is no longer `not_covered` when the store holds evidence for it, whichever run it came from. **If you ingested with 0.24.0, ingest every bundle of each record again**: 0.24.0 kept only the last receipt.
- **A lost run that cannot be had again can be superseded**: `bth parity supersede --record <id> --from-run <lost> --to-run <run> --reason <why>`. The replacement must be a run that can be found, with evidence for the same cell; an id that no evidence names is refused. The run then counts like any superseded run, the grade and the report also say "run not found", and the record can be exported. The replacement must have started after the lost run's evidence was stored, so an earlier passing run cannot hide a later failing one: run the cell again. Where that order cannot be known, the replacement does not count. A record with a run that cannot be found never reads `prospective`, because nobody can show when that run took place; a new record version (new `record_id`) clears this.

## [0.24.0] - 2026-12-21

### Added
- **Adversarial Red-Team Harness (`#4152`, `#276`):** Added `src/bathos/parity/redteam.py` and `tests/test_parity_redteam_4152.py` covering hook, clean-room, ledger, mutation, and MCP probes with isolated environment contexts.
- **Stage 3 Gate Ladder, Readiness & Negative-Control CLI (`#4153`, `#275`):** Implemented gate-ladder mode-state progression, readiness checks, and NC CLI validation/error handling.
- **Stepback Lifecycle Seams & Dual-Oracle Pilot (`#263`):** Added FR-12..FR-15 stepback lifecycle seams, wrapper parity, anti-gaming checks, and dual-oracle pilot support.
- **Precision & Input-Class Partitioning (`#4130`, `#4133`, `#265`, `#266`):** Added precision partitioning, `bfloat16`/complex dtype handling, `G10`–`G12`/`G25`/`G26` verification, per-input class partitioning, and `G21`/badge/discrepancy surfacing.
- **Parity Configuration, Regrade, Selectors & Attribution (`#4120`–`#4128`, `#4156`–`#4157`, `#4081`, `#257`, `#260`, `#262`):** Added `[parity.records]` config, regrade, supersede helper, amended badge, selectors, `expect_cells` NC, predicted discrepancies, attribution, register ledger pointer, amend warning, and refusal probe.
- **Declared Parity Metrics & `cisternal-core 0.1.1` (`#4109`, `#258`):** Added sandboxed Load/Call declared parity metrics and aligned with `cisternal-core 0.1.1`.
- **Clean-Room Policy, Trace Audit & Spec Scan (`WP24`, `WP25`, `WP29b`, `#250`, `#254`):** Added OS-level read-deny clean-room policy, canary, marker, deny log, trace audit, spec scan, and link verification.
- **WebAssembly Adapter, Modular Guidance Docs & `.bth/` Taxonomy (`WP33`, `WP34`, `#4146`, `#4134`, `#4023`, `#249`, `#251`, `#252`, `#255`, `#261`, `#264`):** Added WebAssembly adapter, `wasm_exports` extractor, foreign env capture, modular guidance docs, standalone `parity-report` skill, example-block lint, unified `.bth/` path-role taxonomy + `bth doctor` + pristine cited runs, fractional margin-burn ratchets, maintenance preflight allowlist + anti-dilution diagnostics, and `cisternal 0.1.16` alignment with schema deduplication and graduation eligibility (`#4062`).
- **Skills & Subagent Review Protocol (`#4142`, `#4176`, `#4237`, `#273`):** Documented subagent review protocol and aligned skill & MCP documentation (also received `idea-127` in `#269`).

### Fixed
- **Wave 1 Parity, Grader & Runner Hardening (`#4224`–`#4227`, `#4240`, `#4241`, `#4203`, `#272`):** Fixed grader pooling, `G14` RNG, E3 categorical, `decision_function`, and runner hardening.
- **Stage 5 Badge Grouping, T0–T3 Manifest & Waiver Traceability (`#4153`, `#271`):** Upgraded `render_t1`/`split_t1_groups`, "what this run can and cannot establish", and T2 traceability sections/IDs.
- **Log-Mode Cool Scans & Stepback Triggers (`#4251`, `#4246`, `#274`):** Skipped legacy cool scans in log mode across direction/epistemic/stepback paths and hardened stepback triggers.
- **Storage, Campaigns, Prereg, Invariants & Hooks Hardening (`#4178`–`#4180`, `#4202`, `#4204`, `#4222`, `#4223`, `#4232`–`#4236`, `#267`, `#268`, `#270`):** Wired fast-path clean-room hook, auto-latch, preflight hardening, MCP skew detection, fail-closed provenance/sidecar/coverage, integrity/anchor hardening, and surfaced query/TOML errors.
- **Legacy Bundle Import, Divergence Slices, Audit History & s202 Pack (`#4136`, `#4144`, `#4113`, `#4119`, `#4122`, `#4123`, `#4097`, `#3973`, `#3974`, `#3952`, `#3953`, `#7207`, `#253`, `#256`, `#259`):** Failed closed on legacy bundle import and single-component divergence slices; added `AuditUsageError`, content-addressed audit history, declaration `parity_store`, run-time `G25`, and resolved the s202 parity/CLI debt pack.

## [0.23.1] - 2026-12-15

### Added
- **Standalone Zero-NumPy Parity Runner & Bundle Ingest (`WP32`, `#247`):**
  - Added workspace distribution `packages/bathos-parity-runner` (`parity-run` CLI) with core depending strictly on the Python standard library + `cisternal-core` (zero `numpy`, `bathos`, `jax`, or `torch`) and optional `[compare]` extra pulling `cisternal-core[numpy]` for explicitly labelled local previews.
  - Added stdlib schema-layer validation (parity-checked against `bathos.parity.schema`), canonical `.npy`/`.npz` & `str.utf8` (`StringArray`) digest support, preemption-safe per-cell execution with `outputs.npz` + loose `.npy` `--resume` verification, bundle own-anchor, `cli`/`python_callable`/`http` adapters, `cli_help` extractor, black-box degradation & "what this run can and cannot establish" reporting, owner-confirmed `permitted_use_basis` enforcement, packed adapter manifests + per-unit `inputs.json`, and `judgements.jsonl`.
  - Added `bth parity ingest` (`bathos.parity.ingest`), recomputing raw container array digests, verifying packed manifests and `compared_calls.output_sha256`, importing `judgements.jsonl` into the WP14 ledger, refusing schema-layer disagreement, labelling `self-attested ordering` when unanchored, hydrating standalone runs in `audit_parity_record`, and registering `ParityIngestError`/`ParitySchemaDisagreementError` error codes in `bathos.errors`.
- **`bathos.invariants` Fold-In (`WP26`, `#244`):**
  - Added `bathos.invariants` on the WP02 ledger (`admissibility`, `guard`, `plugins`, `verdict`, `reachability`, `provenance`, `reconstructability`, `categorical`, `duplication`, `seams`, `config` with `RedsoxConfig` alias, `matrix`, and `findings`) with zero `jax`/`torch`/`xtrax` dependencies.
- **Parity Store Sync (`#3951`, `#7255`, `#246`):**
  - Added `bth parity sync <remote>` (`bathos.parity.sync`) to push/pull parity stores cleanly across hosts.

### Fixed
- **Supersession-Aware Parity Audit, Pre-Run Store Check & RNG Discovery Starvation (`#4106`, `#245`):**
  - Aligned `bth parity audit` (`record_audit.py`) and T3 bundle manifests (`report.py`) with `grader._qualifying_superseded_runs_for_cell` so qualifying superseded runs do not cause false breaks.
  - Added pre/post-run parity store mismatch warnings in `bathos.runner` (`_check_pre_run_parity_store_mismatch` tolerating `ParityStoreConfigError` and `OSError`, backed by `BTH_EVIDENCE_STORES_PATH` recording in `evidence.py:write_cell_evidence`).
  - Updated `bathos.parity.rng` generator discovery (`_unwrap_roots` + `_SKIPPED_GLOBAL_KEYS`) to prioritize direct closures/bound objects and skip module import dunders (`__loader__`, `__spec__`, `__builtins__`, etc.) so large pytest shards do not starve `_MAX_DISCOVERY_NODES`.
- **In-Repo Parity Store Guard, Telemetry Isolation & Selective Export Compatibility (`#3951`, `#4088`, `#4084`, `#7255`, `#246`):**
  - Refused unsafe/in-repo parity store locations by default (`ParityStoreError` unless explicitly opted in), honored `BTH_LOG_DIR` telemetry isolation while skipping `events.*.jsonl` during runlog compaction, and restored Python 3.6 compatibility in `_REMOTE_SELECTIVE_EXPORT_PY`.

## [0.23.0] - 2026-12-14

### Added
- **Stack-Agnostic `ProbeRecord` Ingest & `torch_env` Plugin Adapter (`WP28`, `WP13`, `#3995`, `#242`):**
  - Added `bathos.probe_ingest` (`bathos.probe_stack` entry-point seam) to discover and fail-closed validate `<BTH_OUTPUT_DIR>/probe_records/*.probe.json` artifacts against `cisternal_core.probe.PROBE_RECORD_JSON_SCHEMA` and `ProbeRecord.from_dict` (requiring non-empty known `device_kind` when `stage >= 2`, checking `bathos_run_id`/`bathos_campaign_id` linkage, and raising `ProbeIngestError`), with zero imports of `xtrax`, `jax`, or `torch`.
  - Added `bathos.adapters.torch_env` entry points registered under `bathos.env_capture` (`capture_env`, static metadata-only capture without importing `torch` or initializing CUDA) and `bathos.compared_call_env` (`capture_compared_call_env`).
- **Claim `parity_record` Binding & Parity History / Schema Registry (`WP51`, `WP47`, `#241`):**
  - Added `WP51` `<record_id>@<sha12>` `parity_record` binding on parity confounds in `bathos.claim` and campaign/claim validation, tying claims to graded parity record clauses (`PASSES`, `PASSES EXCEPT DECLARED DEVIATIONS`, `VALID`, `VALID EXCEPT DECLARED DEVIATIONS`).
  - Added `bathos.parity.history` (`query_parity_history`, `diff_parity_history`), `bth parity history` / `bth parity history diff` CLI commands, `parity_history` MCP tool, `ParityHistoryError`, and `WP47` schema-upgrade reader hooks (`get_record_upgrader`, `get_schema_upgrader`) refusing unknown newer major versions.

### Changed
- **Parity Store `cisternal_core.pack` Migration & Unconditional Metrics Backend (`WP54`, `#240`):**
  - Migrated `bathos.parity.store` unit bundles onto `cisternal_core.pack` (`members.tar.zst` + `members.idx.json` + `unit.json`) with dual-layout Ring 0–4 reading and strict checksum/digest verification (`ParityBundleIntegrityError`).
  - Made `cisternal-core[numpy]>=0.1.0` a required runtime dependency and delegated all `bathos.parity.metrics` bitwise, elementwise, and statistical comparison math unconditionally to `cisternal_core.compare` (removing `_stats_fallback.py`, adding `ComparisonProtocolError`).
- **MCP `project_root` Resolution & CWD-Independence Hardening (`#7234`, `#239`):**
  - Hardened `bathos.mcp` tools and `cli_common` (`require_project_slug`, `soft_project_slug`) to resolve workspace roots explicitly without relying on process CWD, adding `MissingConfigError` and `AmbiguousWorkspaceRootError` plus MCP `FileUrl` root checks.

## [0.22.1] - 2026-12-14

### Added
- **External-Repo Parity Mode-State Flag (`#237`):**
  - Exposed `--mode-state-dir` on `bth parity grade`, `bth parity report build`, and `bth parity report verify`, and resolved repo/packaged `.praxia/mode_state` (`parity.*.toml`) across external repositories.

### Changed
- `bth claim register` now refuses a claim that asserts independence (spec D11); before, such a claim registered and was refused only at validate, attest or conclude. `validate_claim` also emits the refusal on the ambiguous-prefix, not-compacted and bad-`comparison_kind` branches, the refusal is the first error when others exist, and `bth campaign conclude` prints it in every mode.
- Confound labels in claim-validation messages now appear only inside a `claim_text="..."` field (message wording changed); string values `"false"`, `"no"`, `"0"` and `""` no longer count as asserting independence.

### Fixed
- **PF4 Never-Loaded `torch` Isolation (`#237`):**
  - Isolated the live `torch` never-loaded `PF4` evaluator in `bathos.parity.gate_evaluators.pf4` from pre-imported `sys.modules["torch"]` so earlier in-process imports cannot mask the declared-but-unloaded runtime check.
- Clean-room `seal`: a dispatch-records file with no entry for the dispatch no longer shadows the one that has it; the transcript is read once; the record stores `snapshot_shas_pruned`; a git timeout is refused as `git_timeout`; non-UTF-8 branch names no longer crash `open`; the `GIT_*` scrub keeps `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM`, `GIT_CONFIG_NOSYSTEM`, `GIT_EXEC_PATH` and `GIT_DISCOVERY_ACROSS_FILESYSTEM`.

## [0.22.0] - 2026-12-11

### Added
- **S5 Sidecar Outcome Lints & Corpus Rule Cards (`#3989`, `#232`):**
  - DuckDB 3-valued-logic (3VL) derived-negation lint (`PREREG-012`) detecting unsafe negations over nullable outcome expressions.
  - Fail-closed NULL dry-run lint (`PREREG-013`) probing outcome expressions with NULL witnesses (including list/dict witness probes) to catch silent NULL pass-through.
  - Plan-literal sidecar lint (`PREREG-014`) validating plan literals and column arithmetic in outcome predicates.
  - Added corpus rule cards `PREREG-012_outcome-derived-negation.md`, `PREREG-013_outcome-fail-closed-nulls.md`, and `PREREG-014_outcome-plan-literals.md` plus comprehensive test coverage (`tests/test_s5_sidecar_lint.py`).
- **Clean-room evidence, first slice (spec `261209_clean-room-evidence-completion`, CR-1 and part of CR-8, `#230`):**
  - `bth cleanroom session open` and `bth cleanroom session seal` (MCP: `cleanroom_session_open`, `cleanroom_session_seal`) record each clean-room session in the parity ledger (kind `cleanroom_session`) with computed git values (`impl_tree_sha256`, refs snapshot, commits) and stored `collector_evidence` that ties a session to its dispatch records and transcript.
  - `[implementation] paths` on parity records (`G01_IMPL_PATHS`); `bth parity declare` reports `sessions_registered` and `sessions_bound`.
  - Five clean-room gate names in `GATE_FAMILIES["PF6"]` and `load_cleanroom_gate_stages` (a gate with no mode-state file reads as `shadow`).
  - `cleanroom_record_id` on `[port_provenance]` entries, carried into run metadata.

### Changed
- **A claim that asserts independence is now refused at every gate stage** (`no_assessment`, or `legacy_claim_unassessed` for a claim already registered) until a clean-room assessment backs it. No assessment command exists yet, so no such claim can be registered or validated in this release. This includes a confound that sets `independent` or `clean_room` without a `reference_parity` block, which was previously not checked.
- A claim that cites a run labelled `clean_room` without asserting independence gets the finding `cleanroom_label_not_claimed` (not a refusal).

## [0.21.0] - 2026-12-10

### Added
- **Parity Evidence Standard — Ring 3 Waves 1–3 (`#221`, `#222`, `#223`, `#224`, `#226`):**
  - **Ring 3 Wave 1 (`#221`) & Audit Remediation (`#223`):** `WP06`/`WP09a`/`WP12b`/`WP15`/`WP18`/`WP20`/`WP21a`/`WP29a`/`WP49c`/`WP52` (`UnitPackReader` delegation seam to `cisternal_core.pack`, `cisternal_core.compare` metrics delegation, D6, `#3893`) plus retrospective Ring 3 Wave 1 audit fixes.
  - **Ring 3 Wave 2 (`#222`):** `WP05c`/`WP07`/`WP09b`/`WP16`/`WP21b`/`WP27`/`WP04` registration and `probe_bridge` delegation to `cisternal_core.probe`.
  - **Ring 3 Wave 3 (`#224`, `#226`):** `WP45` pin/staleness engine + `WP05b` (`G13`–`G18`, `G24`, `--reexecute`), `WP55` (`G26` amendments), and `WP30b` report diff & shared stages.
- **Ring 4 Wave 1 (`#227`):** Ring 3 fishfood fixes, `StringArray` sealed dumps, `WP48` evidence-tier CI lanes, and `WP50` readiness checks.
- **PF1–PF5 Shadow → Advisory Promotions (`WP35c`–`g`, `#229`):** Promoted 30 parity gates across `PF1`–`PF5` from `shadow` to `advisory` with positive/negative fixtures and corpus integration.
- **Rust Parity Hardening (`T3.2`, `#228`):** Executable `code_key` G06 binding, opt-in multi-run `per_input` refusal buckets (`in_scope_refused`/`refusal_code_mismatch`), `runtime_witness` reserved-block protection & recursive secret scrubbing, static `pool_critical`/`plugins.status` completeness checks, and Rust `@provenance` lexer.

### Changed
- **Packaging & Lint Baseline (`#225`, `#7143`):** Declared `"cisternal-core>=0.1.0"` as a direct runtime dependency in `pyproject.toml`; enabled Ruff `S110` across the lint baseline (`#1533`).

### Fixed
- **Stage Enforcement & Catalog Discipline (`#229`):** Fixed `registry/review.py` so alias review strictness defaults to `True` only when `stage == "enforce"` (not `advisory`), and replaced direct `duckdb.connect()` calls in `parity/gate_evaluators/pf2.py` with AC-18-compliant `connect_catalog_db` / `connect_read`.

## [0.20.0] - 2026-12-07

### Added
- **Parity Evidence Standard — Ring 2 & Port Provenance (`#6949`–`#6952`, `#6954`–`#6958`, `#2314`, `#2322`; PR `#218`, `#219`):**
  - **`WP03b` & `WP10a`/`WP10b`/`WP11` (Registry & Alias Review):** Content-addressed knob registry (`bathos.registry`), AST + `aminx_adapter` + `manual` extractors, upstream drift checks, fail-closed `run_proving_tests()`, `load_alias_map()` vs strict `lint_alias_map()`, `bth registry review` / `review-check` with `same_actor()` separation & PF5 `parity.alias_review` shadow mode, unlocked `[reference_set]`/`[[component]]`/`[rng]`/`[[check]]`/`[provenance]`/`[[shared_stage]]`, `resolve_authoritative_reference()`, and 4-way `check_schema_version()`.
  - **`WP59` & `WP58` (Typed Parsing Evidence & Portable Bundles):** Stdlib-only `npy_stdlib.py`, `corpus.py`, `per_input` / dual-member `.npz` / `input_shapes` in `evidence.py`, `str.utf8` metrics, `Run.input_digests`, and deterministic PAX `.tar` portable archive export/import (`portable.py`) with `withheld` support and replay grading.
  - **`WP22` & `#2322` (`[port_provenance]` & Non-Record Parity Scope):** Clean-room D3 verifier-only TOML SHA-256 link + append-only `spec_sha256` check (`declare.py`), zero-import AST `__provenance__` scanner (`parity/provenance.py`), `PRTY-004` & `PRTY-005` rule cards, `[port_provenance]` sidecar/linter/claim gates, non-record `[parity]` scope validation (`LAYERS_UNDER_TEST`, `comparison_kind`, `oracle`), and regenerated skill/`plugin/` bundles.
  - **`WP05e` & `WP44` (Grader Checks `G08`/`G09`/`G19`/`G21` & Discrepancies):** `grader_registry.py` (`G08` drift age & deterministic replay, `G09` non-excluded upstream denominator, `G19` fail-closed `production_shape` bounds + `input_shapes`), `axes.py` waiver deduplication, `registry unverified` T1 qualifier, `discrepancy.py` (`*.discrepancies.bth.toml`), first-class `G21` (`[reference_set]` authority gate, `code_defect`, `policy_difference`, §3.17.6 late predicate, black-box gap check, `published_values` transcription check), `select_authoritative_source`/`resolve_discrepancy` judgements (`up_to=judgement_mark`), `deviations:` T0/T1 split badges, `chained_record` lineage & floor, `in_house_only`, and `bth parity checklist import` (`ACTIVE_G_CODES` 13 active / 11 pending checks).

### Fixed
- **Errors & Sidecar Provenance Registry:** Registered Ring 2 domain exceptions in `EXCEPTION_TO_CODE` (`src/bathos/errors.py`) and restored `env_capture`, `probe_timeout_s`, and `shim_hash_budget_s` in `PROVENANCE_KEYS` (`src/bathos/sidecar.py`).

## [0.19.1] - 2026-12-06

### Added
- **Parity Evidence Standard — Ring 1 Completion (`WP05a`, `#6840`, Ring 1 `#6826`):** stdlib-only reference witness checks ([`src/bathos/parity/ref_witness.py`](src/bathos/parity/ref_witness.py)) verifying wheel SHA-256/`RECORD` entries, executable SHA-256, and checkout HEAD/dirty status; full G06 & G07 activation in `RING1_ACTIVE_G_CODES` (`PARTIALLY_APPLIED == {}`, 9 active / 15 pending checks); `upstream_live` release form; `chained_record` base-result resolution, cycle rejection at `declare`, and 5-axis floor inheritance; `in_house` flag and badge tokens; and pooled static pool-critical environment + `git_sha` unanimity.

### Fixed
- **Hygiene & Packaging Verification (`#3858`, `#3100`, `#2818`):** Verified `uv.lock` synchronization (`#3858`), `bth stepback list` (`#3100`), and repository git attribution (`#2818`).

## [0.19.0] - 2026-12-03

### Added
- **Parity Evidence Standard (`WP01`–`WP56`, Ring 0/1, Rev 11; `#6827`–`#6839`, `#6924`–`#6928`):** `sealed_dump.v1` stdlib writer & quantization contract, `cell_evidence.v1`, `bathos[torch]` optional extra, `WP12a` default-on env capture + hash-chained append-only parity ledger (`WP02`/`WP14`), `WP19` run-start declaration anchoring & `WP56` file-hash code keys, `WP12c` `compared_call` records + PyTorch `default_dtype`/GPU determinism/TF32/`XLA_FLAGS` (`G07`) & `G11` floor checks, `pending_conversion` weights + strict placeholder refusal + pre-results `amend`, `T0`–`T3` disclosure badges & replay verify, `bathos_commit` + capability stamps + cluster version-skew gate (`#6928`), and `parity_audit` / ledger backfill (`#6832`, `#3693`, `#3695`–`#3700`).
- **Regime-Scoped Parity Attestation & Corpus Rules (`#3831`, `#3832`):** `[parity.regime]` sidecar schema persisted across `compact.py` and `runlog/fold_runs.py`; canonical regime subsumption enforced across `attest_parity` (F4), `parity_confound_check` (F2), `validate_claim`, `conclude_campaign`, `sprint_audit` Signal 13, `claim_validate` MCP, and `authoring/`; shipped `PRTY-001`..`PRTY-003` parity rule cards backed 1:1 by `check_parity_*` linter checks, `has_parity` corpus context, C2 parity rubric templates, and multi-file `bth gate` cross-path equivalence docs.
- **Non-Code Blast Radius Ranges & Predicates (`#3833`):** PEP 440 specifier ranges (`<`, `<=`, `>`, `>=`, `!=`, `~=`, `===`, wildcard `==`) on `--instrument`, upfront DuckDB AST-validated `--where` regime predicates (including nested `parity_regime` keys and boolean argv flags), and full 7-anchor CLI/MCP alignment (`sidecar`, `input_artifact`, `instrument`, `where`, `clear --anchor-kind/--anchor-value`).
- **Cross-Host Run Sync & Verifiable Bundles (`#169`, `#170`):** `bathos.bundle.v1` sync, durable import receipts, equivocation checks, selective pull, Option E output binding, reader localization, and `bth run --bth-on-remote` push-back.
- **Epistemic, Closing & Preregistration Rigor (`#3096`, `#3097`, `#2677`, `#3350`–`#3354`, `#3633`, `#3711`, `#6870`–`#6872`):** `[epistemic]` outcomes & escalation packets (`#3097`), `[scope]` premises & lineage inheritance (`#3711`), closure register & branch-aware records (`#3350`/`#3351`), structured verdict scope/strength & failure taxonomy (`#3352`/`#3354`), headroom gate & avenue circling (`#3353`), human-only T2-32 campaign approval (`#3633`), measure provenance / calibration probes / estimand gates (`#3096`/`#2677`/`idea-004`), scoped `[outputs]` globs & `[outcomes]` NULL binding (`#6870`/`#3619`/`#6872`), and normalized empty `min_runs=0` closing (`#6871`).

### Changed
- **CI & Env Probe (`#175`, `#3701`, `#4379`):** 6-shard CI test workflow with tested-tree deduplication, dependency provenance probe folded into `envcap_probe.py`, and repo bundle self-contained MCP packaging.

### Fixed
- **Runlog, Schema, Catalog & Parity Hardening (`#176`–`#204`):** fail-closed `index.db` rebuild (`#3372`), `output_copy.recorded` refolding (`#3371`), worktree lock relocation (`#3376`), interpreter filtering (`#3050`), mixed Arrow string-list/timestamp normalization (`#3738`/`#3709`), `Popen` `KeyboardInterrupt` guard & `index.db` ownership (`#3789`/`#3793`), SLURM skip-ingest & `stepback` / `run --out` fixes, and resolved parity regrade debts (`#3790`–`#3795`).

## [0.18.0] - 2026-11-24

### Added
- **Rigor gates, `[hypothesis]` & continuous e-values (`#3094`, `#3095`, `#3099`, `#3098`):** unit-of-independence and source/batch confound lint gates, `correction_sweep.py` multiplicity correction sweeps, `[hypothesis]` sidecar block, continuous e-value accumulation in `fold_campaigns.py`, and `E_n` sequential evidence chart in `viz/`.
- **Campaign formulation, extended citations & handoff reconciliation (`#3315`, `#2345`, `#1179`):** campaign formulation checks, extended `cite.py` reference validation, and `handoff_reconciliation.py`.
- **Ledger, non-code blast-radius & output-tier packing (`#1474`, `#2686`, `#3495`, `idea-003`, `#2789`):** shared log-aware `ledger.py`, non-code anchors and frozen sidecar snapshots in `blast_radius.py`, output-tier retention policies, interim swappable `UnitPackReader` in `output_tiers/unit_pack_reader.py`, and `using-bathos` / `bathos-cluster` skill updates.
- **Catalog ops & campaign edges (`#3508`, `#2238`, `#2213`, `#2079`):** `campaign_edges.py` graph queries/MCP tools, `runlog/project_id.py`, compaction `flock` serialization, and `reap.py` / `repair.py` / `verify.py` hardening.

### Changed
- **Full `ty` error-strength ratchet (`#4122`):** cleared all remaining `ty` diagnostics and removed `[tool.ty]` warning demotions so `ty check src/` runs at full error strength (0 diagnostics).

### Fixed
- **Test guard, postmortem, linter & pre-registration hardening (`#3323`, `#2820`, `#3061`, `#2916`, `#6645`, `#2224`, `#2220`, `#2218`):** `real_home_guard` home-write attribution, postmortem scaffold/value-flag fixes, configurable `[lint.naming]`, `validate.py` / `query.py` / `rich_fmt.py` / `claim.py` / `runner.py` fixes, and `prereg.py` script-stem / hashpin enforcement.
- **4-prong adversarial audit remediation:** resolved confirmed P0/P1 findings across `viz/` (XSS escaping & SVG `inf`/`NaN` handling), `linter`/`correction_sweep`/`claim`/`cite`/`handoff_reconciliation`, `fold_campaigns`/`campaign_edges`/`mcp`/`reap`/`repair`/`prereg`, `ledger`/`blast_radius`/`compact`/`output_tiers`, and log-mode test isolation.

### Held / Open
- `#2322`, `#2314`, `#2677`, `#3096`, and `#3097` remain explicitly held/open.

## [0.17.0] - 2026-11-24

### Added
- **Scientific validity gates (`#2202`, `#2662`, `#2200`, `#2199`; spec `260707`):** `[invariants]` hard-fail block (`InvariantSpec`, `evaluate_invariants`), confirmatory `[sanity]`, `claim.assumptions` conclusion gate, prose data-quality claim guard, declared-vs-analyzed factor/arm coverage checks, `decision_scope` vs `regime`, and `check_single_cell_gate` wired into `lint_project`.
- **Exploratory Mode Contract S3–S5 (spec `261015`):** `observations.py` & `appraisal.py` ledgers + `runlog/fold_observations.py` + idempotent `index.py` views + `bth observe`/`bth appraise` CLI & MCP tools, `[holdout]` (`HoldoutSpec`, rank/C8/C9/C10 checks), `--from-observation` linkage, S5 `run:<id>:<field>` calibration source + SESOI-vs-MDE lint, 7 registered domain error codes (`Observation*`/`Appraisal*`), and 5 new corpus rule cards (`PREREG-006`, `DSGN-006`..`008`, `STAT-006`).
- **`get_run` UUID prefix lookup & `using-bathos` skill hardening (`#3333`, `#2346`, `#2323`, `#2177`):** unambiguous prefix lookup in `query.py` plus literature-review, code/port parity, PyTorch device-placement, and nested-struct guidance in `using-bathos` (`tests/test_using_bathos_skill.py`).

### Changed
- **Catalog verification & sprint-audit scaling (`#3052`, `#1182`):** O(1) `connect_read` + batched event lookup and stat-keyed legacy cache in `verify.py`; log-mode `sprint_audit` query against `index.db` `submits` table; `compact_submit_provenance` helper in `catalog.py`.

### Fixed
- **MCP `project_root`, `bth run --sidecar` & portable sidecar resolution (`#3582`, `#2243`, `#2225`):** `project_root` & `missing_path` diagnostics in `mcp.py`, `--sidecar` forwarding in `cluster.py`/`runner.py`, portable relative `sidecar_path` with `resolve_sidecar_for_run` in `claim.py`, and `run_tool` `cwd` forwarding fix.

## [0.16.0] - 2026-11-23

### Added
- **Stoichiometry stage-graph, reagent amortization & strict citation verification (`#6687`, `#6688`):** stage-graph dependency ordering, reagent amortization, and `verify_citations --strict-coords` coordinate/quote checks.
- **Skills & skill smoke tests (`#4379`):** `bathos-progress-report` advisor progress report skill (registered in manifest and plugin bundle) plus literature-parity skill smoke tests (`tests/test_lit_parity_skill.py`) and progress-report skill smoke tests (`tests/test_progress_report_skill.py`).
- **Postmortem-override decision-doc flagging (`#3494`):** detect and flag decision docs in `doc_store` that cite runs/verdicts later overridden by a postmortem.

### Fixed
- **Blast-radius status & read fallback (`#3563`, AC-18):** prevent false `'clean'` blast status on `'unverifiable'` rows, log-mode gaps, or DB errors, and route mixed-config RW fallback through `connect_read`.
- **Stepback triggers (`#3236`):** suppress false `entropy_collapse` triggers on `observed`/exploratory windows and require progress in campaign staleness rule 3.
- **Unresolved outcome & result JSON validation (`#3326`, `#3327`):** surface `outcome=unknown`/`error` instead of silent exit-0 in `runner.py` and validate emitted result JSON against `result_schema`/conditions in `validate.py`.
- **C2 catalog, sidecar & repair/ingest hardening (`#3051`, `#3118`, `#2819`):** reconcile orphan `campaign_runs` rows and register campaign rows before `compact`, freeze campaign member sidecars at registration, harden `runlog/ingest.py` lock handling, and implement `backup_warm` in `repair.py`.

## [0.15.0] - 2026-11-13

### Added
- **Bearings v1, multi-scale goal awareness (observe-only; spec `261104`, PR #161):**
  - **Slice 1 — charter:** project charters with human-only confirmation (`bth charter confirm`) and a purpose-ledger pivot.
  - **Slice 2 — blind packet and reading record:** a deterministic blind packet with content-based exclusion and a byte budget (AC-4, AC-4b); a reading record, mapper comparison and fold into the bearings tables (AC-5, AC-5b typed purpose graph); CLI and MCP surface.
  - **AC-9 labels:** a sidecar `[charter] purpose` label written at work time and stripped from packets; an answer key, metrics and degenerate mappers built from purpose labels; charter ids treated as whole-token leak needles after unicode folding, with a last-byte leak check (`PacketLeakError`).
  - **Slice 3 — shadow mode on cisternal 0.1.7:** `bth run` emits at-work `shadow.label` records. A shadow log defaults to `<catalog_dir>/shadow`, and its location is resolved from: an explicit argument, then `BTH_SHADOW_LOG_DIR` (`none` disables), then `.bth.toml`, then `pyproject.toml`, then the XDG config. `bth sync` carries `shadow/`. Shadow-check derives verdicts and gates them via `cisternal shadow check`: a Wilson lower bound, false-silent read only from 8 present items (`MIN_PRESENT`), at most 2 firm slugs per sidecar, disjoint packet windows, and labels counted only after the first charter confirmation.

### Changed
- **Dependency:** the cisternal floor is raised to `>=0.1.7` (`cisternal.shadow`).

### Fixed
- **CI:** main is green again (15 tests, 2 ruff findings, 16 ty errors; PR #165).
- **Bearings shadow review rounds (261111–261113):** the agreement gate gets a negative class; AC-9 validity checks run inside derive; the shadow version is picked per project; the work-tree guard fails closed. A padded sidecar's purposes are capped in the answer key. Tied earliest labels must all qualify. An unreadable or unparseable charter-confirmation row raises `ShadowConfigError` instead of silently dropping labels.

## [0.14.0] - 2026-11-11

### Added
- **Result Validity, Supersession & Archive (`261106`, PR #164):**
  - **Phase 1 — Read-Time Result Validity:** Instrument defect and estimand-change registries (`.bth/instruments/*.toml` and user-global `~/.config/bathos/instruments/*.toml` gated by `[instruments] use_user_registry = true`), PEP 440 + git ancestry version resolution (`version_resolver.py`), predicate evaluation against run metadata/sidecars, DuckDB validity cache (`validity_cache.db`), and default hiding of voided/superseded runs across query and readback surfaces (`--include-invalid` to inspect).
  - **Phase 2 — Findings & Supersession:** `.bth/findings/*.toml` lifecycle (`bth finding create/list/show/settle/supersede/reopen`), 5-tier evidence classification, settling gates, estimand compatibility checks, slug-to-UUID supersession resolution, and `bth-session-start-hook` cache generation (`.bth/cache/session_start.md`).
  - **Phase 3 — Archive Sweep, Doc Store & Telemetry Rotation:** `bth archive-sweep` (`--dry-run` proposal generation under `.bth/archive_proposals/` and `--apply` atomic batch stubbing with `bathos-archive` git notes and `.bth/ARCHIVE_INDEX.md`), doc store archival (`.tar.zst` bundles + frontmatter manifests), and `bth telemetry-rotate`.

### Fixed
- **Archive sweep & validity false-positive remediation (`aafca79e`, `c2beef64`, `fbba35f8`):**
  - Scope user-global instrument registries (`aminx.toml`) to projects/scripts that actually depend on or import the package; prevent unknown git SHAs in `is_git_ancestor` from acting as open-ended defect ranges; support multi-branch fix commits in `GIT` defect ranges.
  - Protect scripts cited by 8-char run ID prefixes, campaign IDs, `.bth/claims/`, `.bth/findings/`, `.praxia/verdicts/`, `c1_invariant_gates.toml`, `Justfile`, `tests/`, and sibling imports from `archive_sweep`.
  - Emit `raise RuntimeError(...)` in archived `.py` stubs so invoking a stubbed script fails loudly with exit code 1 instead of silently exiting 0; pair `.bth.toml` sidecars with scripts on Criterion 3 (`unreferenced_age`).
  - Force-stage `.bth/ARCHIVE_INDEX.md` and proposal files (`git add -f --`) when `.bth/*` is gitignored, filter `.bth/ARCHIVE_INDEX.md` by `project_slug`, pass `cwd=project_root` to `append_archived_item_record`, and disable git hooks inside `_run_git`.
- **`bth migrate --import-legacy` honours `--dry-run` and `--project` (#6527, PR #162).**

## [0.13.3] - 2026-11-03

### Changed
- `UnaffiliatedProjectError` now maps to its own error code, `runlog_unaffiliated_project`, with a hint about running under the project's `.bth.toml` or setting `BTH_WORKSPACE_ROOT`. It previously reused `runlog_project_id_missing`, whose `bth init --assign-id` hint did not fix an unbound checkout (praxia debt #3210).
- `bth run` in log mode now warns on stderr when the resolved project's `.bth.toml` has no `[project] id` (and no `BTH_PROJECT_ID` under SLURM), since the run is recorded with `project_id` null. The run still proceeds (praxia debt #3211).

## [0.13.2] - 2026-11-03

### Fixed
- **A SLURM job without an exported `BTH_PROJECT_ID` records the resolved `.bth.toml` id (praxia debt #3202).** `resolve_write_project_id` returned `None` for every event under `SLURM_JOB_ID` unless `bth submit` had exported `BTH_PROJECT_ID`, even when the run was bound to its project log. An exported id still wins; an unaffiliated root stays `None`; otherwise the writer reads `[project] id` from the resolved main root's `.bth.toml`.

## [0.13.1] - 2026-11-03

### Fixed
- **A non-git checkout now binds to its project (praxia debt #3201).** `resolve_workspace` used the recorded `[project] root` as `fs_root` when no `BTH_WORKSPACE_ROOT` or git toplevel applied. On a host where that path does not exist (an Engaging worktree of a project recorded on a laptop), `resolve_log_root` then found no `.bth.toml` and filed the run under `~/.bth/log/unaffiliated/` with `project_id` null, so `bth sql --project <slug>` missed it. The config rung now uses the directory where `.bth.toml` was found walking up from cwd; the recorded root stays identity/display only (`identity_root`). Ladder order is unchanged: `BTH_WORKSPACE_ROOT`, git toplevel, found `.bth.toml` directory, cwd.
- **A slug-bearing `bth run` never falls back to `unaffiliated` silently.** In log mode, a run whose log root resolves to unaffiliated now fails before launch (exit 1, no subprocess) with an error naming the slug, cwd, recorded root and resolved `fs_root`. A run with no slug (other writers) is unchanged. Existing runs already in `~/.bth/log/unaffiliated/` are not moved; re-ingest is a separate follow-up.

## [0.13.0a9] - 2026-10-30

### Added
- **Step-back reviews** (PR #149): the `bathos-step-back` skill ships in the plugin bundle.

### Fixed
- **Plugin snapshot regenerated.** `src/bathos/agent_plugin.json` was stale (plugin version `0.5.4`, plain `uvx` launch) and lacked the step-back skill. It is now built from `.praxia/manifest.toml` at this version.

## [0.13.0a8] - 2026-10-26

### Changed

- **`bth run` keeps its provenance out of the working tree (debt #3049; spec `261026_provenance-out-of-working-tree`).** The per-run sidecar lock is now a commit under `refs/bathos/locks/<run_id>` in the sidecar's repo (HEAD's tree plus the lock at its G19 path, built with a temporary index, read back by sha256), and `run.manifest_path` holds a `git:<common-dir>#refs/bathos/locks/<run_id>:<relpath>` URI instead of a file path. `verify_run_manifest` (new `verify_run_manifest_detail` returns the reason) and blast-radius manifest-text matching read all three forms: a `git:` URI, a plain path, and a missing path whose lock ref still holds the blob. When no ref can be written (no repo, a sentinel git hash, a sidecar outside the repo, a failed write) the lock goes to `<lock_dir>/<project_slug>/<run_id>.bth.lock.toml` (default `<catalog_dir>/locks`), never beside the sidecar, and `run.lock_written` records `ref_error`. `lock_location`, `lock_dir` and `ignore_outputs` resolve argument, `BTH_LOCK_LOCATION`/`BTH_LOCK_DIR`/`BTH_IGNORE_OUTPUTS`, `cwd/.bth.toml [provenance]`, `[tool.bathos.provenance]`, `~/.bth/config.toml [provenance]`, default, and a malformed file or invalid value fails loudly (`BTH_LOCK_DIR=none` disables the fallback directory). `lock_location = "tree"` restores the old in-tree file. Each run now adds only the missing lines of `/.bth/refs/manifest.jsonl`, `/.bth/refs/.manifest.lock`, `/.bth/log/` and `/outputs/provenance/` to `.git/info/exclude` (the old early return skipped the rest whenever the manifest was already ignored), in the script's repo and in cwd's, and warns once per path it cannot ignore. `bth init` puts `outputs/` in the `.gitignore` of new projects; existing projects opt in with `ignore_outputs = true`. **Portability trade-off:** a lock in a ref is not a file in the working tree, so it no longer travels with commits, `bth sync` or myxcel rsync; `bth lock push`/`fetch` move the refs and `bth lock materialize` writes the identical file at its G19 path for the owner to commit.

### Added

- **`bth lock` command group (and MCP tools `lock_materialize`, `lock_relocate`, `lock_untrack`, `lock_push`, `lock_fetch`).** Dry-run unless `--apply`, idempotent, refusing a dirty index when they would stage; the MCP forms require `project_root` and a write token. `materialize --run-id X` writes a ref's lock byte-identically at its G19 path. `relocate` classifies in-tree locks (tracked: "keep (committed evidence)"; untracked and matching a catalog run: "safe to delete") and gives each a ref, and never deletes. `untrack` is `git rm --cached` for a tracked `manifest.jsonl`/`.manifest.lock` only, never touches the on-disk file, re-runs the ignores, and prints the G31 and merge-conflict consequences. `push`/`fetch` use the explicit refspec `refs/bathos/locks/*`. New error codes `lock_ref_write_failed`, `lock_not_found`, `index_dirty`. `bth run` warns once per process when it finds a tracked manifest or untracked in-tree locks.
- **Distributional breakdown discipline for worst-case aggregates (debt #3045, spec 261026).** A sidecar `[breakdown]` block (`unit`, `[breakdown.aggregates.<col>]` with `direction`, optional `bound` and `margin`, prefix keys ending in `*`, or a `waive` reason) makes a run emit `<col>__worst_unit`, `__second`, `__median`, `__n_units` and `__n_over`; `[result_schema_meta.<col>] aggregate = true` opts a column into detection. `bth run` warns on stderr (the MCP `run` tool returns `warnings`) when an outcome condition or `[observe].sanity` reads a max/min/worst/peak aggregate with no breakdown, and when a clean non-residual verdict lacks the summary columns; `bth lint` adds `AGGREGATE_WITHOUT_BREAKDOWN` and rule card STAT-005; `validate-sidecar` warns. **Claim-bound campaigns refuse** (`BreakdownRefused`, new error codes `breakdown_missing`, `sidecar_unverifiable`, `fork_record_missing`) at `bth run --campaign`, `campaign add`, `claim register` and `campaign conclude` (confirmation and sequential; exploration warns) when a member's run-time sidecar leaves an aggregate uncovered; `--force` and `force_verdict` do not bypass, and a waiver added after the run does not count. Existing claim-bound campaigns whose members read such aggregates will refuse at register or conclude; the remedy is a re-run with `[breakdown]` or a narrowed claim.
- **Known limit of the claim-bound breakdown gate.** It fails closed: a claim-bound member whose run-time sidecar cannot be verified is refused with `sidecar_unverifiable`. That covers old, imported or repaired runs that recorded a `sidecar_path` but no `sidecar_sha256`, and runs whose live sidecar was edited after the run with no pinned ref holding the original. Such campaigns need a re-run, or the original sidecar pinned (`refs/bathos/runs/<id>`), before they can register or conclude. The gate is not weakened for them.
- **`near_bound` obligation, default ON.** A clean run whose `[breakdown]` aggregate sits at its `bound` (one of at least two units over, or within `margin`, default 10% of the bound) opens `run_<id>_near_bound`; opt out with `BTH_OBLIGATION_NEAR_BOUND=0` or `[obligations] near_bound = false` (conclude still recomputes it for claim-bound campaigns). It never blocks a run. `resolve_flag` gains `default=`.
- **Postmortem `format = 2`: `[fork]` and `[[amendments]]`.** `bth postmortem scaffold` writes format 2 with an empty `[fork]` and a commented checklist of open obligation ids (run-id prefixes resolve to the full id). `bth postmortem validate` now discharges the obligations a valid postmortem names (it did not before: `discharge_from_postmortem` had no caller) and reports `discharged` / `not_discharged`; `discharged_by` is workspace-relative. Discharging `near_bound` needs a valid `[fork]` and an entity check, and a later postmortem can re-point it (`superseded_by_paths`). `[[amendments]]` record later evidence about a verdict and never change `runs.outcome`. `ValidationResult` gains `warnings`; `Sidecar.from_declaration` replaces the 7-field rebuild of the `run.started` declaration; `query.lookup_run` does unique-prefix run lookup (`AmbiguousRunId`).
- **`bth backfill-declarations` and the `run.declaration_backfilled` event (log mode).** Runs recorded before #3717 (260729) carry NULL `claim_discriminates` / `claim_isolates` even when their sidecar declared them, so the Union Gate reports their clauses as unmapped and downgrades the campaign to `confounded`. The command finds those runs and fills a field only from sidecar bytes whose sha256 equals the run's recorded `sidecar_sha256`. It looks at the recorded `sidecar_path` first, then the same project-relative path under each registered local root (cluster runs record a remote path, debt #2225), then that path's git history. A sidecar edited after the run hashes differently and is never used. The fold applies the event only to a field still NULL, so a value the run recorded itself always stands. It is a dry run unless `--apply`; `--run-ids` (prefixes) and `--project` narrow it, and `--show all` lists every candidate with its status (`backfillable`, `no_declaration`, `unresolved`, `parse_error`). The event goes to the run's own project log. MCP mirror: `backfill_declarations` (write token). Legacy mode is refused: a warm-tier UPDATE is lost on the next rebuild from cool fragments.

#### Per-repo outcome on upgrade

| Repos | Outcome |
|---|---|
| praxia | New lock files stop appearing. The **tracked manifest keeps dirtying every run** until `bth lock untrack` plus a commit, and untrack costs G31 history. Full relief needs praxia-side work (G31 accepting clean-run proof from something other than a per-worktree file; handoff `261026_provenance-praxia-g31-handoff`, tracked as praxia debt #3062, **blocking** praxia's relief). G19/G31 evidence runs still need `materialize` plus a commit. |
| protamer, asr, plegadx, tev_design | New lock files stop appearing (where any were written). The tracked manifest dirties every run until `untrack` plus a commit. No G31 dependency is known. |
| biosensors | Locks stop. The manifest, `.bth/log/` and `outputs/provenance/` are ignored. The tree is clean if its scripts write nothing under `outputs/<run8>/`, or once `ignore_outputs = true`. The 35 stray locks: `relocate`, then delete. |
| clean repos (lathex, colliculix, denxity, mpnn_ext, prolix) | No change. |
| cluster / no-`.git` hosts (any repo) | Locks go to `<catalog_dir>/locks/`, not the sidecar directory, and do not travel with `bth sync` (which syncs only `runs/` and `campaigns/`). Per myxcel's config and source (read, not exercised), its default pull is `outputs/` only, so the lock directory is not pulled either. Evidence on those hosts is the catalog record plus that directory. |

Migration order: read the run-time warnings, then `lock relocate`, then `lock untrack` (with its caveats), then `materialize` where G19 evidence is wanted.

**Known limits.** (1) Repositories using the sha256 object format fall back to the lock file (the ref path assumes 40-hex object ids and a create-only `update-ref` against the zero oid). (2) A `safe.directory` ownership failure from git is indistinguishable from a missing ref and reads as `lock_not_found`. (3) A commit-ref lock is parentless when `run.git_hash` comes from a different repo than the sidecar's (the commit is absent there). (4) `bth lock push` sends the whole history reachable from each lock carrier's parent, not just the lock blobs.

**Notes for the spec (corrections found while implementing):** `cite.py` (lines 25, 36, 50) and `index.py` (line 145) only display or store `manifest_path` as a string and never open the file, so they needed no resolver and are unchanged; only `verify_run_manifest` and blast-radius manifest-text matching read the lock.

### Fixed

- **`bth migrate` no longer rewrites frozen cool fragments in log mode, and `bth verify` tells a schema-only rewrite from a data change.** On 261025 a plain `bth migrate` upgraded all 6,964 cool fragments to schema v18 after cut-over. Every import hash changed, so `bth verify` failed with 6,964 `legacy_write_after_cutover` findings although no folded value changed. A real (non-dry) `bth migrate` now refuses in log mode. Verify reports a fragment whose imported fields are unchanged apart from `schema_version`, and whose new columns hold exactly the defaults the upgrade inserts, as one advisory `legacy_schema_upgrade_after_cutover` warning that does not fail the runlog tier; per-fragment details stay in `stats["findings"]`. Any other change is still `legacy_write_after_cutover`.
- **`bth repair` no longer plans a warm-tier rebuild in log mode (debt #2819 item 7).** `bathos.db` is frozen after cut-over and `compact(force_rebuild=True)` refuses there, so a `rebuild_warm` action could only fail at apply. The scan now reports a warning pointing at rebuilding `index.db` instead, and the handler refuses explicitly.

## [0.13.0a7] - 2026-10-23

### Added

- **Per-run provenance of named installed dependencies (debt #2946, schema v18).** A project opts in with `track_packages = ["aminx", ...]` under `[provenance]` in a sidecar or `.bth.toml`, or under `[tool.bathos]` in `pyproject.toml` (lists are combined; `dist:module` when the import name differs). Every run then records a new nullable `dependency_provenance` column: a JSON object of flat scalar keys per package (`<pkg>_version`, `<pkg>_wheel_sha256`, `<pkg>_wheel_sha256_source`, `<pkg>_source_commit`, `<pkg>_module_path`, `<pkg>_module_in_dist`) plus `probe_python` and `probe_status`, queryable with `json_extract_string`. Values that cannot be established are the literal `"unknown"`. The probe runs under the script's own interpreter, rebuilt from argv, because `bth` usually lives in its own tool venv. It resolves modules with `importlib.util.find_spec`, so nothing is imported. `<pkg>_module_in_dist` is true only when the file `import` would load is listed in that distribution's RECORD, or lies in an editable install's source tree. A vendored or source copy shadowing the installed dist reads false and prints a stderr warning. The wheel hash comes from `direct_url.json`, then from the local wheel file (trusted only if its RECORD matches the installed one), then from `uv.lock` for the installed version and wheel tags. The source commit comes from PEP 610 `vcs_info`, an editable checkout's `HEAD` (`-dirty` if modified) or a `+g<sha>` version label. A malformed `track_packages` refuses the run. Runs without the setting record `null`, and v17 fragments migrate to `null`.

- **Submit and preflight sidecar discovery, and the enforced stage set (spec 261016 B2 review).** `bth submit` scans every `.py` token for an adjacent sidecar (it used to stop at the first). When `[gate] requires_enforce_after` is active and no sidecar can be found (no `.py` token, or an enforced-directory script without one), submit blocks with a `--sidecar PATH` hint; without enforcement it warns and continues. `bth preflight` accepts `--sidecar PATH`. `ablation` is now an enforced stage alongside `validation` and `production`.
- **`[requires]` and `[budget]` are enforced at `bth submit` preflight and in `gate_check` (spec 261016 B2).** A `[requires]` table names an artifact glob, a dotted `json_key` and a `must_equal` (a literal, or `"HEAD"` with short-sha prefix matching); `reject_suffixes` defaults to `-dirty` and `-unverified`. A `[budget]` table with `probe_record` and `record_per_unit_key` blocks a `per_unit_s` that undershoots the measured value by more than `tolerance`. Unmet requirements block at `validation`/`production` once `.bth.toml [gate] requires_enforce_after` is reached, and warn otherwise; the cutoff has no default. A `[requires.waiver]` lets a run through and is recorded in the run's metadata. A malformed `[gate]` value and any internal error in the check fail closed. `[requires].artifact` and `[budget].probe_record` resolve from the project root (the outermost `.bth.toml` within the git repository, else the git root), not the sidecar's directory, so a sidecar next to its script can cite an `outputs/profiling/` record; a match that escapes the project root through a symlink is unmet. New `bth preflight <script>` (exit 0 pass/warn, 1 block, 2 missing in an enforced directory; `--json`), and `bth submit` now blocks before any push or queueing. An optional `hint` key on `[requires]` is echoed as the resolution hint, and `[budget]` accepts `record_per_unit_key`.

- **`[requires]` and `[budget]` sidecar tables are parsed and validated (spec 261016 B1).** Both are optional and allowed only on `[experiment]` sidecars. `[requires]` declares a precondition on an artifact (`workload`, `artifact`, `json_key`, `must_equal`, `reject_suffixes`, `applies_if`, and a `[requires.waiver]` with a required `reason`). `[budget]` declares a wall-time estimate (`est_wall_s`, `per_unit_s`, `n_units`, `probe_record`, `tolerance`) and rejects an estimate that contradicts its own parts. This change parses and validates only; no gate enforces either table yet.

- **`$BTH_PROGRESS_PATH`, an advisory per-run progress file (#105).** `bth run` exports the
  path of a per-run file in the temp directory. A script may overwrite it atomically with a
  small JSON object `{"done": int, "total": int, "unit": str, "updated_at": iso8601}`. It is
  optional and never read as a result, is not part of the run hash, and produces no event. It
  is removed when the run ends. A missing, partial or malformed file reads as unknown. `bth show`
  (`get_run`) adds a `progress` key only while the run is `running` and a usable file exists.

### Fixed

- **`bth campaign add` works after cut-over (debt #2841).** It looked up the campaign and the run in the legacy `bathos.db`, which is frozen at cut-over, so every campaign created since then was "Campaign not found". In log mode it now resolves both against the folded index and records `campaign.run_added` as before. A run that exists only as a legacy cool fragment (pulled from a host that is not cut over, or written by an older bathos) is reported with a pointer to `bth migrate --import-legacy` instead of "Run not found". The confirmation-campaign ordering check now also reads the index's string timestamps; it was silently skipped in log mode. `campaign add` and `prepare_catalog_for_conclude` no longer write to, or create, `bathos.db` in log mode.
- **Campaign writes after cut-over no longer need `bathos.db`, and `campaign add` reads a current index (debt #2843).** Cut-over renames `bathos.db` away, after which `campaign_create`, `campaign_conclude` and `bth report emit` failed with "Catalog database not found". In log mode the catalog write connection is now the index read view, since those paths only emit events there. `add_run_to_campaign` folds pending log events before it reads the index, so a library caller, or a run whose post-write ingest failed or was skipped (SLURM), no longer gets "Run not found" or a stale campaign. Log-mode adds on one catalog are also serialised by `campaign_add.lock`. Two adds to a sequential campaign could otherwise both read "no threshold yet" and emit conflicting `campaign.threshold_set` events, which bypassed the threshold lock and blanked the campaign's e-values at the next fold. The create, conclude and add MCP tools each read the mode once, in one unit of work, as does `prepare_catalog_for_conclude`. `claim register` and `claim attest-parity` (MCP) also read the index after cut-over; they required `bathos.db` and looked campaigns up in the frozen file. A campaign-conclude hook now sees the campaign as concluded in log mode: the index is refreshed before hooks run.
- **MCP write tools need no token over stdio (debt #2841).** Agent sessions cannot read `~/.bth/mcp_token`, so every `@require_write_token` tool (`run`, `campaign_create`/`add`/`conclude`, `claim_register`, `compact`, `sync`, and the rest) was unusable from an agent, while the matching `bth` commands needed no token. `bth-mcp` serves stdio only, and its caller owns the process, so the stdio entry point now skips the check. That entry point pins `transport="stdio"`, so `FASTMCP_TRANSPORT` cannot make it serve HTTP while it is marked as stdio. The check still applies when the tools are served any other way, and `BTH_MCP_REQUIRE_TOKEN` forces it back on (`1`/`true`/`yes`/`on`; any unrecognised value also turns it on).
- **`bth migrate --to-log` no longer refuses a run whose only postmortem trace is a free-text `postmortem_summary`.** The `postmortem_unset_default` class required `postmortem_summary` to be empty as well as `postmortem_path` and `postmortem_author`. Four `oaf` runs on the Engaging catalog carry a hand-written summary and nothing else, so their five empty `postmortem_*` columns against the fold's typed defaults counted as 20 unclassified residual lines, which aborts the migration before `--accept-residual` is consulted. A real postmortem always sets the path and author (`compact.py` apply and `fold_runs.py` event fold write them together), so the summary alone is no longer evidence of one; path or author still refuses.
- **`bth migrate --to-log` now shows what blocks a cut-over (debt #2828).** The dry-run printed only a count of unclassified lines, and a real run that stopped at `unclassified_residual` or `residual_pending` printed neither the lines nor the residual count. All three statuses now print the residual count by class, and each unclassified line (table, key, column, legacy and staged value; the first 50, then a count of the rest) on stderr. The `--accept-residual` help now says it only confirms an already-classified residual, never clears an unclassified line, and that its hash must come from a real run, since a real step 1 reaps stale runs.
- **`read_runs` no longer reads `run_<id>.tmp.parquet` files.** A stale tmp fragment pulled from a remote duplicated a run as `running` and made reap re-reap it on every migrate pass.
- **The POPPER adversarial-check advisory is now actually run (backlog #4234).** `check_popper_adversarial()` was documented as a shipped Tier-2 lint advisory (0.8.0) but no lint path called it. It is now part of the shared `lint` aggregator, so `bth lint` and the MCP lint tool both report `popper_missing_adversarial_check` as a WARNING for a `scripts/experiments/` sidecar with a `[popper]` block and no `adversarial_check` in any `[outcomes.*]` branch. It is a WARNING only and does not make `ok` false.

## [0.13.0a6] - 2026-10-15

### Changed

- **duckdb prerelease floor: `duckdb>=2.0.0.dev2610011535` (debt #2688, #2011).** Every bathos
  client shares `~/.bth/catalog/bathos.db`, and DuckDB refuses to read a storage version newer
  than it supports. On 2026-10-13 a dev-build client wrote the catalog at storage v69 and the
  stable-duckdb `bth` (reads 64–68) could no longer open it. A floor in `[project.dependencies]`
  is honoured by `uv tool install`, PyPI installs and dependents alike; `[tool.uv] prerelease =
  "allow"` (also added) only affects this repo's own `uv lock`/`sync`/`run` — verified with a
  spike on uv 0.11.21. Raise the floor to the first stable duckdb 2.x when it ships.
- **`bth run` binds scripts behind wrapper prefixes (debt #2725).** `env`, `timeout`, `nice`,
  `taskset`, `stdbuf`, `ionice` and `numactl` prefixes are now seen through, so
  `bth run -- timeout 900 python scripts/experiments/x.py` finds its sidecar. **Such commands
  now go through the pre-registration gate**; one without a sidecar is refused instead of
  running untracked.
- **MCP `run_tool` normalises `tags` and `output_paths` (debt #2203, #2217).** A comma-separated
  tag string is split into tags (a tag that itself contains commas is now split too), and a
  JSON-list string of output paths is expanded.
- **A bare `.py` script run via MCP uses the project venv (debt #2236)** through
  `uv run --no-sync python` when the working directory has a `.venv`; otherwise it keeps
  bathos's own interpreter and says so. A `pyproject.toml` alone is not used, because `uv run`
  would create a venv as a side effect.
- **MCP `check` scans every run (debt #1476)** instead of the first 50. Slower on large catalogs.
- **`compact()` raises `CorruptDatabaseError` (debt #2010)** with remedies, instead of a raw
  `duckdb.ConstraintException`/`InternalException`, and never rebuilds automatically.

### Fixed

- **A sixth Migration step-3 residual class, `postmortem_unset_default`.** `bth migrate --to-log`
  aborted with `unclassified_residual` on a catalog holding runs whose five default-bearing
  `postmortem_*` columns read empty in the warm DB while the fold supplies the typed defaults
  (`{}` / `unassigned` / `none`); both sides mean "no postmortem", so the pair carries no
  information. Narrowed three ways so it cannot widen into "legacy is empty, therefore ignore":
  pinned to an exact (column -> default) table, so an empty legacy value against a *real* staged
  verdict stays unclassified and still refuses the migration; gated on the whole row showing no
  postmortem (`postmortem_path`/`author`/`summary` all empty), because `postmortem.py` validates
  neither `status` nor `hypothesis_status` against an enum and so a genuine postmortem could
  write `""` into one of the five; and tested last in `_classify`, so it can only convert an
  otherwise-unclassified residual and never takes one from a class that already owns it
  (notably `fragment_not_yet_compacted`, which competes for the same rows). Residual reports
  gain one line per affected column, and the report sha256 changes accordingly.

- **`BTH_LOG_LEVEL` works under the cisternal cutover again (debt #1202).** `init_via_cisternal` now
  forwards `level` (else `BTH_LOG_LEVEL`) to `cisternal.init(level=...)`, added in cisternal
  0.1.1a11 (cisternal debt #2272), instead of dropping it with a `RuntimeWarning`. Records below
  the level are dropped at `emit_event`; cisternal never filters spans or heartbeats. With no
  level set, cisternal's default applies (`CISTERNAL_LOG_LEVEL`, else no filtering). Requires
  `cisternal>=0.1.1a11`.

- **Finished runs no longer stay `running` in the warm tier (debt #2689, #1647).** `bth compact`
  only ever INSERTed, so a cool fragment rewritten at run end never reached `bathos.db`. Existing
  rows are now refreshed (status, exit code, duration, outcome, metadata and the finish-time
  columns: residual flag, adversarial check, output paths, parity, differential), and
  `CompactResult.refreshed` counts them. Warm-only data survives: `reaped` metadata, a postmortem
  verdict override when compact runs from a workspace without that postmortem, and real metadata
  against an empty cool `{}` from a `bth repair` re-export.
- **Queries fall back to cool when `bathos.db` has no `runs` table (debt #1477).**
- **A spawn failure no longer leaves a `running` zombie (debt #2726).** The run is finalized
  `failed` / `outcome=error` with `spawn_failed: ...`; exit code 127 when the executable is not
  found, else 1.
- **Silent `bth run` outcomes now warn on stderr (debt #2343, #2241, #2244)** when a sidecar run
  exits 0 with outcome `unknown`/`error` (missing result file, no condition matched, or several
  `--out` JSON files to choose from), unless the user declared that label. Exit code unchanged.
  Also warns when an enforced script was named but could not be bound.
- **MCP `campaign_create` accepts `sequential` and `parent_campaign_id` (debt #2080, #2078);
  `campaign_conclude` accepts `workspace_root` (debt #2193); `list_runs` reports `limit` and
  `truncated` (debt #2206).**
- **Empty or invalid myxcel JSON raises `RuntimeError` (debt #2228)**, which `bth submit`
  handles, instead of an uncaught `JSONDecodeError`.
- **`bth validate-sidecar` warns on unknown `[experiment]` keys with a did-you-mean (debt #2195)**;
  `bth submit` warns when sidecar auto-discovery finds no script (debt #2205). Both advisory.
- **Cluster run-log pull works (debt #1993).** `myxcel pull-path` is wrapped for real, a
  cyclopts-era myxcel without it is reported as a capability gap, and L3 cluster validation
  passed for absolute and `~/projects/...` remote roots (records 34e9ca99, 7b3bf8c3; needs
  myxcel with `remote_home`, myxcel PR #32).
- **`get_run` falls back to a single cool fragment when warm misses** (debt #2110, partial;
  display callers only), and catalog reads open read-only so they stop blocking each other.
- **runlog reports what a command is waiting for** instead of hanging silently on a lock
  (debt #2012); the lock manifest is valid TOML and `bth run` no longer records `agent_id`
  (debt #2318).
- Skill and agent docs: `[claim.union_gate]` table headers (#2222), `--files a,b` for the
  blast-radius file anchor (#2685), `--` separator in `bth run`/`submit` examples (#2212), and the
  experiment-runner agent's tool frontmatter (#2209). Guard tests for project-root usage (#1181)
  and plugin-export asset/section coverage (#236).

### Added

- **`bth plugin install|update|export|info`** via cisternal 0.1.1a13, and the repo is installable
  from GitHub (`/plugin marketplace add maraxen/bathos`, then `/plugin install bathos@bathos`).
- **Shared `prose-biosafe` skill** with a bundled prose linter.

## [0.13.0a5] - 2026-09-30

### Fixed

- `bth init --assign-id` now also registers the project root in `~/.bth/projects.toml` (result gains `registered`). Before cut-over nothing else registered a root, so `bth migrate --to-log` saw zero roots and would have routed every legacy run to `unaffiliated/`. A root registered without an id picks the id up on re-registration. bathos's own `.bth.toml` slug corrected from `prolix` to `bathos` and given a project id.

- **A pre-registered fail/marginal outcome signaled via non-zero exit is no longer laundered
  into `outcome='error'` (debt #1977).** `bth run`'s exit-code guard used to short-circuit
  `evaluate_outcome()` on any non-zero exit, recording `outcome='error'` with reason
  `exit_code=N` even when the script had already written a complete result payload selecting
  a genuine pre-registered branch (e.g. a script that emits its result JSON and then exits
  non-zero to signal its own `fail` condition). `runner.py` now evaluates the sidecar's
  outcome conditions after a non-zero exit too, but only when the result payload parses and
  contains every declared `[result_schema]` field; a missing/partial/unparseable payload, or
  no sidecar at all, keeps the old `error` / `exit_code=N` behavior unchanged. This is
  deliberately one-directional: a payload that evaluates to `pass` is **never** recorded as
  `pass` when the exit code is non-zero (a crashed process is never a pass) — it is recorded
  as `error` with a reason naming both facts
  (`exit_code=N; outcomes evaluated to pass despite non-zero exit`). "Success" is defined as
  the literal outcome label `pass` (the convention already used by `claim.py`/`gate.py`/
  `parity.py`), not the broader `derive_pass_labels()` set used for e-value direction, which
  is not a safe stand-in here since it does not itself exclude a `fail`-named branch.
  - **CRITICAL follow-up: a stale fallback file could be adopted by a crashed run.**
    `_read_result_emission()`'s fallback sources — the `<script_stem>.bth-results.json` file
    adjacent to the script, and a single registered `--out` JSON — are never removed before a
    run, so either can still hold a payload from an *earlier* invocation. Before this fix, a
    crash that wrote no new result of its own could silently adopt that stale payload and be
    recorded under its (wrong) outcome. The reader now reports which source it used
    (`env_var` — the per-run `BTH_RESULTS_PATH` temp file, unique per run id and therefore
    always fresh — vs. `adjacent_fallback` / `out_fallback`) and that source's `mtime`; on the
    non-zero-exit path only, a fallback-file payload is evaluated solely when its `mtime` is
    `>=` a wall-clock timestamp captured immediately before the subprocess was spawned (no
    slack in the permissive direction). The zero-exit path is unchanged — it still trusts all
    three sources exactly as before, staleness or not.
  - **HIGH follow-up: an `unknown` outcome on a crashed run dropped the crash fact.** When a
    complete, fresh result payload evaluates to `unknown` (no `[outcomes]` condition matched)
    after a non-zero exit, it is now recorded as `outcome='error'` with reason
    `exit_code=N; no outcome condition matched`, rather than `outcome='unknown'` with an empty
    reason. Any other honest non-pass label recorded on a non-zero exit (`fail`/`marginal`/a
    custom name) now always carries `outcome_error_reason = "exit_code=N"` too, so the crash
    fact stays queryable instead of sitting behind an empty string.
- **`bth migrate --to-log --dry-run` is now a genuine no-write preview.** `--dry-run` used to
  be silently ignored on the `--to-log` path, so a "dry run" actually ran step 1 for real
  (remote pull + mirror, reap `apply=True`) and staged a real import before stopping at
  `residual_pending`. It now skips remote pull/mirror (reporting the `(root, remote)` pairs a
  real run would have pulled as `would_pull`), reaps with `apply=False`, keeps the read-only
  squeue check, and imports/folds/diffs entirely inside a throwaway scratch directory —
  never touching the catalog dir, `~/.bth/log/`, or `~/.bth/projects.toml` (one caveat: the
  empty `writers.lock` mutex file may still be created, see below). New `dry_run` status with
  an advisory `report_sha256`/`would_pull`; combining `--dry-run` with `--accept-residual` is
  now rejected outright. Wired into both the CLI and the `migrate_to_log` MCP tool.
- **`attest_parity`'s legacy (flag-off) path dropped attestations on the next force-rebuild.**
  It updated only the live `bathos.db` `campaigns.claim_sha256` and never called
  `write_campaign_cool` (unlike `register_claim`'s equivalent legacy write), so
  `bth compact --force-rebuild` silently reverted an already-attested claim back to its
  pre-attestation state. `catalog_dir` is now threaded through `_attest_parity_impl`, which
  writes the cool campaign JSON too, mirroring `register_claim`; found by the AC-17
  differential extension.
- **`bathos.cluster.pull_path` (and therefore the cluster run-log pull) never actually worked
  — it now fails loudly instead of silently.** The previous implementation shelled out to
  `myxcel pull <remote> <remote_path> --dest <local_dest>`, but the installed `myxcel pull` is
  `myxcel pull [OPTIONS] {remote} {project}` — a registered project name, not a filesystem
  path, and no `--dest` option at all — so every real call failed with a myxcel usage error,
  invisibly, because tests mocked this function directly. `pull_path` now raises
  `MyxcelCapabilityGapError` outright rather than mis-invoking the CLI; myxcel needs a new
  arbitrary remote-path → local-dest pull capability before this can work (tracked as praxia
  debt #1993). `pull_cluster_log` returns a structured `ClusterLogPullResult` (`pulled`,
  `failures`) instead of `None`, and `bth sync --pull` / the `sync` MCP tool now report
  `cluster_log_pulled: false` plus per-subpath failure reasons honestly, rather than reading
  "no exception raised" as success.

### Added

- **Migration step 0 now refuses on a per-project `catalog_dir`, plus `bth migrate
  --consolidate-catalog` to fix it (debt #1998, spec v39).** A registered root whose
  `.bth.toml` explicitly sets `[project] catalog_dir` to somewhere other than the catalog
  being migrated is obsolete under the project-local run log: its own `bth run`s write there
  instead of the migration catalog (real case: asr has 110 runs that exist only in its own
  private catalog, invisible to `--to-log`), and post-cut-over that catalog would never carry
  a cutover marker, leaving the project stuck writing legacy-mode forever (split brain).
  `bth migrate --to-log` now refuses unconditionally (status `foreign_catalogs`, no `--force`
  override; checked before the dry-run branch, so `--dry-run` reports it too) while any such
  root remains registered. `bth migrate --consolidate-catalog <root>` (CLI) /
  `consolidate_project_catalog()` / the new `consolidate_catalog` MCP tool fold the fix:
  additively copy only `runs/`, `campaigns/`, `submits/`, `reaped/`, `sidecars/` from the
  foreign catalog into the migration catalog, never touching the source. Run fragments are
  matched by run id anywhere under the destination's `runs/` (not by relative path), so a
  flat-layout source fragment already compacted into the destination under its project-slug
  subdir is recognised rather than duplicated; a run id new to the destination lands under
  `runs/<project_slug>/`, the slug read off the fragment's own column; a same-id fragment with
  differing bytes is reported informationally (`already_present_differs`), destination always
  winning. The other four subtrees stay path-matched, with a same-path differing file reported
  as a real conflict and left uncopied. `--dry-run` computes the identical plan without
  writing; a real apply takes the destination's writers lock and runs a normal `bth compact`
  afterward. Refuses on a destination already past cut-over (use `--import-legacy` instead).

- **PR #74 review fixes for `--consolidate-catalog` (debt #1998, 260927).** An unclean result
  no longer looks like success: `status` is now `"needs_review"` (never `"ok"`) whenever
  `conflicts > 0` or `unplaceable` is non-empty, for dry-run and apply alike, and the CLI exits
  non-zero on anything other than `"ok"`. The subtree allowlist now also folds `anchors/`,
  `ledger/`, `blast_radius/`, `archived_items/` (path-matched, same as `campaigns/submits/
  reaped/sidecars` -- each is a flat directory keyed by a globally-unique per-fragment uuid, so
  there is no id-collision case to resolve the way `runs/` has); attestations already live
  under `sidecars/attestations/` and needed no new entry. Any other top-level source entry
  (`harness_runs/`, `quarantine/`, etc.) is now reported in a new `skipped_unknown` list rather
  than silently ignored. Closed a TOCTOU window: an apply now plans *inside* the destination's
  writers lock (a dry run still plans without it), and each file additionally gets a per-file
  no-clobber check immediately before the rename (temp-then-`os.link`-then-unlink, falling back
  to an exists-checked `os.replace`) -- a file that appeared at the destination since planning
  is never overwritten; it is reclassified as already-present or a late conflict/differs entry.
  Every subtree now skips temp/dotfile names (`*.tmp`, `*.tmp.parquet`, `*.json.tmp`,
  `*.parquet.tmp`, or a leading `.`) on both the source scan and the destination index. A run id
  repeated within the source itself is now byte-compared against the first queued occurrence
  instead of assumed identical. `already_present_differs` is now a list of run ids (capped at
  200, same as `conflict_paths`) with a new uncapped `already_present_differs_count` alongside
  it. `project_slug` is sanitized before use as a path component (rejecting empty, `.`, `..`,
  or a value containing `/`, `\`, or NUL) and the resulting destination path is asserted to
  resolve under `dest/runs/`, both reported as unplaceable rather than trusted. A new
  `refused_source_log_mode` status refuses when the *source* itself already has a cutover
  marker (symmetric with the existing destination-side `refused_log_mode`). New
  `--source-catalog`/MCP `source_catalog` closes the documented race window between
  consolidating and removing `catalog_dir`: after committing the key's removal, re-run
  `--consolidate-catalog` a second time with `--source-catalog` pointing at the same foreign
  catalog and confirm it copies 0 files with `status == "ok"` before retrying `--to-log`.

- **Two more Migration step-3 residual classes, `output_metadata_drift` and
  `postmortem_worktree_deleted`** (debt #1944; spec v37, narrowed further in v38). A
  `runs.output_metadata` residual classifies as `output_metadata_drift` only when both sides
  name the same set of output paths, every differing path is workspace-relative (never
  absolute), and — the narrow part added in the v38 remediation pass — every differing path's
  two sides are exactly `{"missing", "present"}` (debt #1944's actual signature: a compact run
  from the wrong cwd sees a relative output as absent). A genuine content mutation — both
  sides `"present"` with a different `sha256`/`size_bytes` — now correctly stays
  unclassified instead of getting the same "explained" label. `postmortem_worktree_deleted`
  was investigated and documented as structurally unreachable with this importer/fold: no
  compared column carries a "which worktree" signal, `compact.py`'s postmortem walk always
  resolves to the main worktree and prunes `.claude/worktrees/`, and `run.postmortem_applied`
  never fires before cut-over — see `_classify`'s docstring in `migrate.py` for the full trace.

## [0.13.0a4] - 2026-08-31

### Added

- **Blast-radius assessment (Phase 1, backlog #4551).** `bth blast-radius assess
  --commit <sha>|--commit-range <a..b>|--file <path>` answers "a bug was found/fixed here —
  which past runs does it implicate?": a new `blast_radius_ledger` (mirrors
  `trust_ledger`'s durable dual-write shape, composite-keyed on `(entity_type, entity_id)`
  for Phase 2 forward-compat) records "affected"/"unverifiable" runs via a v1 file-path
  heuristic + git ancestry check, reusing `check_runs()`'s DIRTY_RUN/UNKNOWN_CODE
  classification for the unverifiable bucket. `bth blast-radius clear` manually clears a
  flag (requires a reason, not attestation-gated in Phase 1). `bth query blast-status`
  and matching MCP tools (`blast_radius_assess`, `blast_radius_clear`,
  `get_blast_radius_status`) round out the surface. Spec:
  `.praxia/docs/specs/260826_blast-radius-assessment-skill.md`.
- **Blast-radius Phase 2a: campaign/claim propagation, dependency anchor, shadow
  auto-clear (backlog #4552).** `bth blast-radius assess --dependency` adds a 4th anchor
  type (dependency-lock-drift, reusing `check_dependency_lock_drift`/`hash_dependency_lock`
  as-is; a run with no recorded `dependency_lock_sha256` goes to "unverifiable", not a
  silent "unaffected"). Every `assess` now also propagates to campaign-level
  (`propagate_to_campaigns`, more-severe-state-wins across member runs) and claim-level
  (`propagate_to_claims`, naming which union-gate clauses are backed by an affected run —
  same covering-run matching `run_union_gate` uses) ledger records. A shadow auto-clear
  verdict (`compute_shadow_auto_clear_verdict`, an output-SHA-drift proxy signal) is
  computed and stored on every "affected" flag but never applied — pure observability
  ahead of ever trusting it to act. `bth campaign review`'s output gains informational,
  non-gating `blast_radius_status`/`claim_blast_radius_status` fields. The event/git-hook
  shadow trigger is split out to backlog #4555 (needs its own OS-integration design pass).
- **Blast-radius Phase 2b: event/git-hook shadow-mode trigger (backlog #4555).**
  `bth blast-radius install-hook`/`uninstall-hook` wrap `core.hooksPath` around a
  bathos-managed directory (`bathos.git_hooks`) that preserves whatever hooks were already
  active — chains to a pre-existing `post-commit` (if any), symlinks every other hook name
  through unchanged, and restores the exact prior `core.hooksPath` on uninstall. The
  installed `post-commit` script does only a cheap keyword check inline
  (`fix`/`bug`/`regression`/`hotfix`/`patch`, hardcoded, case-insensitive) and spawns
  `bth blast-radius shadow-check "$sha"` detached (`setsid nohup ... &`) — all real logic
  lives in `record_shadow_trigger()`, which reuses `assess_blast_radius(commit=...)` and
  logs a `entity_type="shadow_trigger"` ledger record (`to_state="shadow_only"`, keyed by
  commit sha) on the same `blast_radius_ledger` table, never calling `flag_blast_radius` or
  either `propagate_to_*` function — a shadow trigger can never durably affect a real
  run/campaign/claim's state. `bth query shadow-log` lists recent firings for calibration
  review.
- **Cluster cool catalog without rsyncing `bathos.db`.** Campaigns live as cool JSON under
  `{catalog}/campaigns/{uuid}.json`. Cluster jobs write `{remote_root}/.bth/catalog`. Conclude,
  emit, and postmortem overlay cool JSON onto warm DuckDB after compact/prepare.

### Changed

- **`bth` is now a cyclopts app; Typer is gone (backlog #4702).** All 78 commands were
  migrated off `typer` onto `cisternal`'s registry-driven `wire()` pattern (49 commands
  shared with the `bth-mcp` server surface) plus a hand-written "CLI-only batch" (22
  commands with no MCP equivalent); `src/bathos/cli.py` (the old Typer app) is deleted,
  `typer` is dropped as a dependency entirely, and `bth-preview` (the Milestone 1 pilot
  entry point) is retired now that `bth` itself is the cyclopts app. Two accepted
  behavior changes: `bth campaign create --campaign` is now `--campaign-id` (a cisternal
  `wire()` limitation resolving `Annotated`/`cyclopts.Parameter` metadata through modules
  using `from __future__ import annotations`); and `ls`/`show`/`campaign ls`/`campaign
  show`/`campaign review`/`outputs list`/`outputs summary` now emit plain JSON instead of
  Rich-formatted tables, pending a future cisternal "rich CLI contracts" feature. Migrating
  all 25 CLI-level test files onto the real app (`tests/_cyclopts_runner.py`'s
  `CyclopticRunner`, replacing `typer.testing.CliRunner`) surfaced and fixed several real
  functional regressions along the way: `bth run`'s extra-args passthrough to the wrapped
  script and its hard-fail on a missing `project_slug` (both silently regressed, then
  restored to match the old Typer command's behavior, along with the same
  silently-defaulted-slug bug in `archive-artifact`); `_get_catalog_dir`'s missing
  `.bth.toml` `[project] catalog_dir` lookup; `bth ls`'s default `--limit` (restored
  20, was silently 10) and its `-n`/`-p` short-flag aliases; `mcp_lint`/`mcp_verify`
  leaking a CLI-only `"error"` envelope key to MCP callers; a duplicated/drifted
  "No .bth.toml found" guard across `remote add/list/remove/test` and `submit`
  (consolidated into one `cli_common.require_project_config_path()` helper); and
  `catalog-version` silently dropping its corrupt-fragment warning and entire
  "Warm DB version" report during the port (both restored, uncolored — colored terminal
  output is not restored project-wide, matching the JSON-first direction above).
  `scripts/analysis/migrate_cli_to_cyclopts.py`, the one-time migration-assist tool that
  drove this port's batch sequencing, is deleted along with its generated
  `cli_migration_map.toml` now that the migration it assisted is complete.

### Fixed

- **One corrupt cool-tier fragment no longer aborts catalog maintenance for every project.**
  `read_runs()` (and the new `read_runs_report()`) and `migrate_catalog()` used to call
  `pq.read_table()` over every fragment with no per-file error handling; a single truncated
  Parquet fragment (e.g. from a killed SLURM job) raised `pyarrow.lib.ArrowInvalid` out of
  `bth compact` and `bth migrate --dry-run`, blocking maintenance catalog-wide until an
  operator manually renamed the bad file aside. Both now skip an unreadable fragment, log a
  WARNING, and report it in the result (`CompactResult.corrupt_fragments`,
  `MigrateResult.corrupt`) instead of raising -- printed loudly by the CLI with a pointer to
  `bth repair --tier cool` (already has a `quarantine_corrupt` action; unchanged here).
  Default is skip-and-report so maintenance always completes; `bth compact --strict` opts into
  the old hard-fail behaviour for CI/automation that wants corruption to be build-breaking.
  Corrupt files are never auto-deleted or auto-quarantined by compact/migrate themselves.
- **`bth migrate` gains `--project` scoping.** Previously always scanned every project's
  fragments under `runs/`; on a large multi-project catalog this made a routine "migrate what
  I just added" ask into an unscoped, unreviewable operation touching thousands of unrelated
  fragments. `bth migrate --project <slug>` now scans only `runs/<slug>/`; the CLI always
  prints which scope ran (`ALL projects` or `project '<slug>'`) so the default stays visible
  rather than silent. Investigation note: `bth compact` never needed `migrate` to run first --
  `read_runs()`'s permissive multi-fragment concat plus `_apply_migrations()` at warm-ingest
  time already tolerate old-schema cool fragments; `migrate_catalog` only matters for
  consumers that read raw cool-tier Parquet directly expecting a uniform on-disk schema.
- MCP `campaign_create` uses `connect_catalog_db` (compacts if needed) and lists cool-tier open
  campaigns for the duplicate-name warning.
- MCP `campaign_conclude` returns `{"error": ...}` for `CampaignError` and a missing catalog
  instead of raising.
- `get_campaign` re-raises ambiguous ID prefixes; CLI prints `Error:` rather than "not found".
- Claim readers (`load_registered_claim`, attest-parity) resolve paths through
  `resolve_claim_path` so registered `../` paths cannot escape the workspace.
- Sequential compact skips all `seq_position` writes for a campaign on sidecar threshold
  mismatch (catalog-wide) instead of leaving a partial fill.

## [0.13.0a3] - 2026-08-20

**Alpha pre-release.**

### Added

- **`capture_git_state()` now consumes myxcel's provenance sidecar and env channel**, instead
  of shelling out to `git` on a cluster copy that has no `.git` at all (myxcel deliberately
  excludes it from cluster syncs). Two channels, a defined precedence (a real repo governing
  the same root always wins; otherwise env, then sidecar, then the legacy shellout), and a new
  `dirty_content_id`/`provenance_source` pair on `GitState`/`Run`. Companion change on the
  myxcel side (myxcel#14) is required for this to actually receive data — inert without it.
- **Stale-script runtime gate and archive/restore for script+output bundles.** A sidecar TOML
  can mark a script `stale=true`; `bth run` refuses to execute it (both collaborative and
  autonomous agent mode) unless `--allow-stale`. `bth archive-artifact`/`bth restore` move a
  stale script's tracked content into a durable, git-notes-backed ledger and recover exact
  original bytes later, including a fresh-clone fallback with no local catalog. `bth lint`
  proposes (never auto-archives) stale-but-unarchived candidates; sprint-audit Signal 14
  surfaces the same check across all registered projects.
- **Every run's commit is now pinned to a durable ref, and dirty trees are snapshotted.**
  Measured on one project's catalog: git provenance silently bundled three different
  properties — capture (100%), reachability (40.6%), and fidelity/clean-tree (7.8%) — so most
  recorded hashes described a tree that never existed, or no longer resolves after a history
  rewrite. Dirty runs now commit their actual tree contents via a throwaway index (caller's
  index/worktree/branches untouched) and pin that; the resulting mapping lives somewhere git
  history rewrites can't take it with it.
- **Dirty snapshots taken on a remote/cluster run are carried home as bundles**, since a ref
  only protects objects in the object store it's pinned in, and cluster nodes cannot reach
  GitHub to push one directly. Only exports when both remote and dirty — a clean run's hash is
  already reachable through the normal catalog sync, so bundling it would move bytes both ends
  already have. Rides `outputs/provenance/`, the directory already synced back, so no new
  transport or credential path.
- **`using-bathos` skill split into 5 focused skills** (`using-bathos` core, `bathos-cluster`,
  `bathos-campaigns`, `bathos-literature-parity`, `bathos-mcp`), each with distinct trigger
  phrases, and a two-way content fork between the legacy and plugin-bundle skill sources
  (independently hand-edited for months, each missing the other's updates) reconciled into the
  union.

### Fixed

- **`bth export --surface claude` was silently producing an empty/broken plugin bundle**
  (`.praxia/manifest.toml` needed a `../` prefix for cisternal's manifest-relative path
  resolution, and a bogus `[plugin.export_command]` table was corrupting the commands list).
- **A draft postmortem could silently overwrite a completed run's recorded outcome** in
  `compact()` — a variable was assigned inside a `status != "draft"` guard but consumed outside
  it. Found while fixing the original assigned bug: `compact.py`/`postmortem.py` scanned for
  sidecars with a boundary-unaware `rglob`, crossing into vendored submodules and nested
  `.claude/worktrees/` checkouts and silently overwriting run/campaign-keyed entries with stale
  copies (worse than the same bug in `linter.py`, which only produced duplicate warnings).
- **Sidecar-scanning lint checks re-landed the same boundary-crossing fix** (the original,
  #30, was 11 commits behind main's `check_baseline_ref_exists` signature change) — one shared
  walk now stops at any directory carrying its own `.git`, catching submodules and worktrees
  without special-casing either. Also: a run's own `*.bth.<run_id>.bth.lock.toml` file was
  being flagged as a script with the wrong extension.

## [0.13.0a2] - 2026-08-07

**Alpha pre-release.** Still alpha: this release *removes* three CLI flags, an MCP tool
parameter, and two dead function parameters, and tightens the Review Coverage Gate — so
APIs here continue to change without a deprecation period, per the 0.13.0a1 notice.

The headline is infrastructural. **CI passes for the first time in the repo's history.**
Every run before 2026-08-07 was red, and the failure was not one thing but four nested
ones, each invisible until the one before it cleared. Fixing the reporting so that can
never recur again is most of what is listed under Added and Changed below.

### Changed

- **The Review Coverage Gate now requires a *substantive* `[review]` entry, not merely a bound
  one.** `review_coverage_check` previously added `entry.bears_on` to the covered set without
  inspecting any other field, so an entry whose only content was `bears_on = "H1"` marked H1
  covered and let a confirmation campaign conclude — authoring empty placeholders satisfied the
  gate outright. Coverage is now the C1 tier bar plus the binding, via a new
  `sidecar.covering_id()`.
  - **The shapes this actually closes are `disposition` and `commit`.** `validate_sidecar`
    already required `ref`/`claim` on literature entries and `source`/`what_was_checked` on
    implementation entries, so the fully-degenerate entry was rejected earlier in the pipeline.
    But `disposition` is optional there and `commit` is not required at all — so a literature
    entry citing a real paper against a real hypothesis while recording *no finding*, and an
    implementation entry naming a repo with *no pinned revision*, both passed validation and
    both counted as coverage. Those were the gameable shapes.
  - The gate reads sidecars from disk at conclude time without re-validating them, so requiring
    `ref`/`source` here as well is deliberate defense-in-depth for sidecars that bypassed or
    predate validation.
- **`review_tier()` C1 now also requires `ref` (literature) and `source` (implementation)** — a
  deliberate tightening beyond the spec's tier table, which states C1 as "`bears_on` +
  disposition, or an implementation read at a pinned commit". Without it the lattice inverts:
  C0 is defined as "DOI + claim", so an uncited entry carrying a binding and a verdict would
  grade C1 while failing C0's own content bar. An attestation about a source nobody can look up
  is also unfalsifiable in principle — the "review theater" risk §8 of the spec names.
  - Tier and coverage remain **distinct** standards: `bears_on` is not required for C1 (a pinned
    implementation read is a genuine review even when it binds to no claim id), but it is
    required for coverage. `covering_id()` composes the two rather than conflating them.
  - `review_tier` had no production consumers before this change — only tests. The coverage gate
    is its first, which is why the standard now lives in one place instead of two.

### Added

- **Rule-card corpus v1 — 16 citable cards, `bth ref`, and MCP mirror** (build-order step 1).
  A rule card is one rule with an id that other machinery can *cite*; that citability is the
  point, since prose cannot be referenced by a lint advisory or recorded in a post-mortem.
  Cards live in `agent_assets/corpus/{stat,design,prereg,hygiene}/` as `<ID>_<slug>.md`.
  - **v1 converts existing lint checks and invents no methodology** (decision D4). Every card
    records a `source_check` naming the `linter.py` function it derives from, and two
    maintenance traps assert that mapping stays honest in *both* directions:
    `test_every_shipped_card_cites_a_real_lint_check` and `test_every_lint_check_has_a_card`.
    Coverage is 16/16 each way. Two further traps keep the corpus self-consistent —
    `test_shipped_applies_when_fragments_all_evaluate` (no typos or unknown columns in any
    shipped fragment) and `test_shipped_see_also_ids_resolve` (no dangling cross-references).
    The authored statistics/experimental-design batch lands separately, so "does the mechanism
    work" and "is this claim about statistics correct" are never argued in the same change.
  - The design assumed twelve checks; `linter.py` actually defines sixteen. The two extra
    (`check_positive_control_missing`, `check_multiple_comparisons`, both from debt #1071) are
    the most statistically substantive in the file, so the spec's count was corrected rather
    than followed.
  - **`applies_when`** is an optional DuckDB fragment evaluated against one row of facts about
    a script and its sidecar (`corpus.CONTEXT_COLUMNS`, 18 documented columns). Only **6 of 16**
    cards carry one — the other 10 are reference material, because a card with no
    `applies_when` never fires rather than firing on a bad proxy.
  - The spec claimed this reuses `[outcomes].condition`'s evaluation path. **That claim was
    false and was corrected before merge**: the column sets are unrelated. What *is* genuinely
    shared is the row builder — `sidecar.py`'s nested `_sql_literal` promoted to a module-level
    `single_row_projection` that both call. The mechanism is shared; the columns are not.
  - **Failure posture: never fatal.** A malformed card, a duplicate id, or an `applies_when`
    naming an unknown column is skipped and reported — one bad card must not make `bth ref
    applicable` useless for every script. `applicable_cards` returns *fired* and *unevaluable*
    separately, so a card that could not be checked is never indistinguishable from one checked
    and not matched.
  - Surfaces: `bth ref list | show <id> | search <query> | applicable <script> [--show-context]`
    and MCP `reference_list` / `reference_get` / `reference_search` / `reference_applicable`.
    Core logic in `corpus.py`, with `cli.py` and `mcp.py` as thin layers.
  - Fixes a bug found while smoke-testing: an empty script stem made the catalog count query
    `command LIKE '%%'`, matching every run in the catalog instead of returning zero.
- **`[review]` sidecar block — targeted literature and implementation review** (build-order
  step 2). Parse and validate only; no gate, so real entries can accumulate before anything
  depends on them.
  - `[[review.literature]]` carries `ref` / `claim` / `bears_on` / `disposition` / `checked`;
    `[[review.implementation]]` carries `source` / `commit` / `what_was_checked` / `bears_on` /
    `disposition`. Dispositions are validated against closed sets (`supports` / `contradicts` /
    `scope-differs`, and `matches` / `diverges` / `not-applicable`) — a *wrong* one is an error
    rather than ignored, because obligation trigger (4) keys on `disposition == "supports"` and
    a typo would silently disable it.
  - **Tier is derived, never declared.** `review_tier()` grades `""` / `C0` cited / `C1`
    reviewed from content, so an author cannot assert a stronger tier than the entry supports —
    the same posture as parity's cap-lattice. C2 (`parity`) is deliberately *not* derivable
    here: it is earned by the existing five-phase literature-parity audit, not by anything a
    sidecar can assert about itself.
  - Named **C0/C1/C2, not R0/R1/R2**, to avoid colliding with the existing `reproduction_rung`
    scale (R0–R4) — a live misreading hazard for anyone moving between the two schemas.
  - `bears_on` is **optional until it can be checked** (D2): it becomes mandatory only when a
    claim is registered *and* the campaign mode is gated, matching how `validate_sidecar`
    already skips claim-dependent checks rather than inventing a second rule.
  - **Applies to every sidecar kind.** The parsing block initially sat nested inside
    `if "experiment" in data:`, so a benchmark, validation, or debug sidecar silently parsed
    `[review]` to `None` — and every test went through a helper that always wrote
    `[experiment]`, so the whole suite passed against the bug. Now lifted out of the kind branch
    and parametrised across all four kinds.
  - `review = "text"` is legal TOML and satisfies `"review" in data`, which raised
    `AttributeError` straight out of `parse_sidecar` instead of the `SidecarError` callers
    expect. Non-table `review` values are now ignored with a warning.
- **Review Coverage Gate at `bth campaign conclude`** (build-order step 3) — advisory by
  default. Walks the claim's hypotheses and confounds and requires each to be covered by at
  least one `[review]` entry whose `bears_on` names it, drawn from the member runs' sidecars.
  Structurally identical to the existing Union Gate.
  - **Scoped to `mode in ("confirmation", "sequential")`.** "Confirmatory" is not a real concept
    in the code — `rg "confirmatory|campaign_type"` over `campaigns.py` returns nothing; the
    actual field is campaign `mode`, and `conclude_campaign`'s own downgrade logic already
    groups those two together. Exploration campaigns are skipped entirely rather than printing
    an advisory line.
  - **An empty slate returns `empty_slate`, never `covered`.** A gated campaign whose claim
    declares zero hypotheses and zero confounds satisfies "each is covered" vacuously, so §4
    requires the empty required-set be treated as uncovered/error.
  - **`sidecars_unreadable` is reported, not swallowed** — a sidecar that could not be parsed is
    not evidence that review is absent, and a caller must be able to tell the two apart.
  - **Binary by construction**, so there is no threshold to calibrate. §7 gated this step behind
    observing real `[review]` data specifically so that a *numeric* gate would not be guessed; a
    covered/not-covered gate has no such parameter, so building it introduced no uncalibrated
    constant. A test asserts the gate body contains no float literal.
- **Post-mortem obligation triggers, each behind its own opt-in flag** — all four §5 triggers
  now have live call sites: `outcome_failed` + `adversarial_check_fired` (at run end, in
  `runner.run_script`), and `campaign_confounded` + `citation_contradicted` (at `bth campaign
  conclude`). Every flag defaults **off**, so with none set nothing writes to the ledger and
  no verdict changes:
  - `BTH_OBLIGATION_OUTCOME_FAILED`, `BTH_OBLIGATION_CAMPAIGN_CONFOUNDED`,
    `BTH_OBLIGATION_CITATION_CONTRADICTED`, `BTH_OBLIGATION_ADVERSARIAL_CHECK_FIRED` —
    independently toggleable, because they differ sharply in blast radius.
    `citation_contradicted` can only fire where a `[review]` entry already exists;
    `outcome_failed` fires on any non-pass run.
  - `BTH_OBLIGATION_ENFORCE` — separate from the opening flags. Off (default), `conclude`
    lists open obligations for the campaign and its member runs and warns; on, it downgrades
    the verdict to `confounded` for confirmation/sequential campaigns. Mirrors
    `BTH_REVIEW_COVERAGE_ENFORCE`: opening is observation, downgrading is enforcement.
  - `bth submit` warns about open obligations and never blocks (D1), unflagged but inert
    while the ledger is empty.
  - `sidecar.derive_pass_labels()` / `is_failure_outcome()` — trigger 1's predicate, defined
    against the same pass-label set `compute_evalue` derives rather than a literal `"fail"`
    match, so freely-named labels like `unstable` or `no-go` are caught.
- **`adversarial_check` is now evaluated, not just declared** — schema v14 adds
  `adversarial_check_result` (`"passed"` / `"fired"` / `NULL`). It is a **new column, not a
  widening of `adversarial_check_status`**: that field records whether a check was *declared*
  (present/missing/n/a), a declaration fact, while this records what happened when it *ran*.
  Pre-v14 rows migrate to `NULL` rather than `"passed"` — a run that predates evaluation was
  never checked, which is not the same as having been checked and cleared.
  - **Polarity: an `adversarial_check` is a stricter conjunct the outcome must ALSO clear, so
    it FIRES when it evaluates FALSE.** Settled from the D3 ADR (a condition that "would flip
    the outcome if the hypothesis were wrong"), the v0.6 spec's own strengthened-conjunct
    example, and the spec's distinct-column lint heuristic — all three agree, and the rival
    "refuter that fires when true" reading cannot account for the example.
  - `check_adversarial_checks` finally implements spec Item 6 heuristics **(a)** tautological
    conjuncts (`AND 1=1`, `AND TRUE`, `col = col`) and **(b)** distinct-column preference,
    both WARNING. The ADR's Consequences section had described both as shipped mitigations
    since 2026-05-26; neither existed, and only field *presence* was ever checked.
- **`[obligations]` section in `.bth.toml`** — durable, versioned opt-in for the four triggers
  plus `enforce`, following the existing `[claim]` precedent. Resolution order is env var
  (winning in **both** directions, so `BTH_OBLIGATION_X=0` genuinely disables) → config → off.
  The config file is the durable home because a SLURM job reads the same `.bth.toml`, whereas
  a shell-only export is honoured locally and silently skipped on the cluster — which would
  produce a ledger where identical work does or does not open obligations depending on where
  it ran. A malformed `.bth.toml` resolves to "not enabled" rather than raising.
  - `[claim] review_coverage_enforce` gives the Review Coverage Gate the same config path,
    resolved through the shared `config.resolve_flag()` so the two gates cannot drift apart on
    the subtle half (the tri-state env read). It was previously `os.environ`-only.
  - **Enforcement is now on in bathos's own `.bth.toml`**: `citation_contradicted`,
    `adversarial_check_fired`, `outcome_failed`, `obligations.enforce` and
    `claim.review_coverage_enforce` are all `true`; `campaign_confounded` stays off so the
    obligation gate and that trigger are not entangled before either is observed. Measured
    exposure at the time of enabling: 3 open confirmation campaigns carry a registered claim
    and no sidecar yet carries a `[review]` block, so those three downgrade to `confounded`
    at conclude until review entries are authored (`--force` bypasses with an audit trail,
    and `BTH_REVIEW_COVERAGE_ENFORCE=0` disables per-invocation).
- **Integration test for the Review Coverage Gate's conclude-time seam** — the check was
  unit-tested but its wiring and flag were not, which the spec audit called out and the
  handoff carried as deferred. Covers advisory-by-default, config-driven downgrade,
  env-disables-config, exploration-mode exemption, and — the property failed attempt b1
  lacked — that a *covered* campaign is not downgraded.
- **Campaign-scoped post-mortems** — `bth postmortem show|scaffold --campaign-id` and the
  `postmortem_get` / `postmortem_scaffold` MCP mirrors. The `campaign_id` field was previously
  write-only: both retrieval surfaces matched on `run_id`, and scaffolding was hard-keyed to a
  Run row. Campaign templates land in `.bth/postmortems/` with the campaign's open obligations
  listed as a commented checklist (never pre-filled into `discharges`).
- **Instrument-sensitivity discipline (debt #1071)** — schema v13 (`differential_status`,
  `differential_off_value`, `differential_on_value`, `differential_effect`,
  `dependency_lock_sha256`):
  - `[differential]` sidecar block + `bth run` pre-flight: runs the script once with a
    declared knob off, once on, and asserts the results `differ`/are `identical` before
    trusting the main run. A failed invariant records the run with the new reserved outcome
    `invalid_measurement` instead of a misleading pass/fail/null result.
  - `check_positive_control_missing` lint (WARNING) for null-capable outcomes with no
    `[differential]`/`[controls]` positive control declared.
  - Claim-tier AC-23: `kill_condition_satisfiable_by_null` is now required; when `true`, a
    `union_gate` clause must be tagged `positive_control = true` — schema-enforced instead of
    an ad hoc clause-naming convention.
  - `differential_confound_check()` re-derives positive-control clause coverage live at
    Union-Gate time, downgrading to `uncontrolled` if the covering run's own dependency-lock
    hash has drifted from the current `uv.lock` since its differential pre-flight passed.
  - Sprint-audit Signal 11 (`differential_staleness_count`), filling the numbering gap
    between Signal 10 and 12.
  - Static `bth lint` check for sidecar outcome conditions OR-ing together 3+ uncorrected
    significance-test comparisons (`OutcomeSpec.multiple_comparisons_correction` escape hatch).
- **`[confounds.synthetic_recovery]` claim-tier gate (BP-2)** — ports asr's C1 pre-run
  synthetic-invariant gate into a native, project-agnostic bathos primitive. New `bathos.gate`
  module: a self-attested pass/fail ledger (`.bth/synthetic_recovery_ledger.json`, `bth gate
  stamp <name> --result pass|fail`) plus a GREEN/STALE/RED/UNKNOWN staleness state machine
  (`bth gate status`) keyed on whether a gate's declared guarded source paths changed since the
  last recorded pass (`git.paths_changed_since`). Wired into `bth claim validate` (diagnostic),
  `bth claim register` (advisory warning), and `bth campaign conclude` (hard downgrade to
  `'confounded'` for confirmation/sequential campaigns, warning-only for exploration — same
  pattern as the existing `[confounds.reference_parity]` check). See
  `.praxia/docs/decisions/260721_bp2-bp3-claim-tier-gate-ports.md`.
- **`campaigns.negative_check` + `bth campaign conclude --negative-check` (BP-3)** — ports asr's
  C5 negative-claim falsification check as a structured attestation field (not a regex-heuristic
  port, per the asr design doc's own stated preference). A registered claim's `conclude` call with
  a negative-sounding `--outcome` (configurable vocabulary, default ported from asr's C5 wordlist,
  overridable via `.bth.toml [claim] negative_outcome_pattern`) now requires a non-blank
  `--negative-check` backing/hedge, mirroring Union Gate's opt-in-on-claim-registration adoption
  ladder — campaigns with no claim attached are unaffected.

- **CI runs, and can fail, for the first time in the repo's history.** Four blockers were
  nested such that each was invisible until the one before it cleared — an
  unregistered-exception failure, three export tests broken by an upstream `cisternal` path
  bug, 160 ruff errors, and a `pyright` step that could not terminate. Clearing them exposed
  two more: `pytest-cov` was never a dependency, so the coverage step had never run, and
  `uv sync --dev` omitted the `stats` extra, so 15 tests failed outright while the viz suite
  silently `importorskip`ped itself into never having been exercised at all. Install is now
  `uv sync --all-extras --dev`.
- **A type gate that can fail the build** — `uv run ty check src`, replacing the `pyright`
  configuration that was added at v0.1.0 scaffolding and never once executed. `src/` carries
  52 diagnostics, so rather than start the gate non-blocking (precisely how the previous one
  rotted), every already-clean rule keeps its default severity and gates, while the nine
  dirty rules are demoted to `warn` with their counts recorded in `[tool.ty.rules]`. Fixing a
  rule means deleting its line. `error-on-warning = false` makes that split meaningful — ty
  exits non-zero on any diagnostic otherwise. Scoped to `src/`; `tests/` has 110 and is
  separate work.
- **`tests/test_cli_flag_contracts.py`** — CLI-layer contract tests. No test had ever invoked
  `lineage`, `classify`, or `postmortem validate` through `CliRunner`; every existing test
  called the library function directly, so a flag that never reached the library was
  structurally invisible. That is the root cause of all three dead flags below.
- **`tests/test_mcp_signature_contracts.py`** — pins that no `mcp_<name>_tool` may declare a
  parameter its `<name>_tool` implementation cannot accept, across all 36 pairs.

### Fixed

- **`bth lineage --depth` now works, as does the identical dead `depth` on the MCP
  `lineage_prov` tool.** The recursive CTE already computed a depth column and hardcoded
  `a.depth < 50` as an anti-cycle guard; that bound is now the caller's limit, bound as a
  query parameter rather than interpolated. The default is 50 on every surface, so nothing
  changes unless the flag is passed — the previously *advertised* default of 10 would have
  silently truncated any chain deeper than 10 had it ever been wired up. The MCP surface
  mattered more than the CLI: `depth` was already published in the tool schema, so agents
  could pass it and be ignored.
- **The MCP `archive` tool had never worked.** `mcp_archive_tool` declared `keep_cool` and
  forwarded it to `archive_tool`, which has no such parameter, so every authenticated call
  raised `TypeError`. Three things hid it: `@traced_tool` never re-raises and shapes
  exceptions into an `ok=False` envelope, making a tool that cannot run indistinguishable
  from one reporting a domain error; `archive_tool`'s own docstring documented the parameter;
  and the only test touching the tool exercises the auth-rejection path, which short-circuits
  before the body.
- **Telemetry log level is no longer silently dropped on the cisternal path.** On the legacy
  path `level` is a real severity filter (`init_telemetry` calls `root_logger.setLevel`), but
  `cisternal.init()` takes no level and cisternal has no severity or filtering mechanism
  anywhere, so it cannot be forwarded — opting into `CISTERNAL_TELEMETRY` silently disabled
  `BTH_LOG_LEVEL` as well. It now warns. Upstream gap tracked as debt #1202; the cutover is
  opt-in and off by default.
- **`validate_popper_block` now emits `sidecar.validate_error`** like its three siblings,
  which take the same `sidecar_path` and use it. Popper failures were the only sidecar
  validation errors with no telemetry trail. The one `WARNING:`-prefixed advisory
  deliberately emits nothing — labelling it `validate_error` would misreport it.
- **Registered 5 unregistered domain exceptions** in `EXCEPTION_TO_CODE`, which had been
  falling through to a generic code.
- **`bth new-experiment` scaffolded a degenerate `adversarial_check`** — the template paired
  `condition = "metric < 5.0"` with `adversarial_check = "metric >= 5.0"`, its own negation.
  As a stricter conjunct that is a contradiction, so once trigger 3 was wired it would have
  opened an obligation on *every passing run of every scaffolded experiment*. Nothing caught
  it because lint heuristic (b) had never been implemented. The template now uses a genuine
  additional bar on a distinct variable, and a regression test asserts it lints clean.

### Changed

- **Rebase onto `cisternal`** — the sibling telemetry/export dependency was renamed
  upstream from `cisterna` to `cisternal` (PyPI name collision with an unrelated
  package). Bathos now depends on the real, published `cisternal>=0.1.0a1` from
  PyPI unconditionally (dropped the `python_version >= '3.13'` marker and the local
  `../cisterna` editable path override — the CI stub workaround from #22 is no
  longer needed). Python floor bumped `>=3.12` → `>=3.13` to match. Telemetry bridge
  (`telemetry_bridge.py`) renamed `cisterna_*` → `cisternal_*`; cutover env var
  renamed `CISTERNA_TELEMETRY` → `CISTERNAL_TELEMETRY`.
- **Every pull request gets a CI run.** The `pull_request` trigger filtered on
  `branches: [main]`, so a PR based on anything else got no checks at all — which withholds
  CI from exactly the stacked PRs that most need it. The filter is gone.
- **Steps after a failing step now run anyway** (`if: ${{ !cancelled() }}`). A failing step
  short-circuits the rest, and GitHub renders those as `skipped` — visually identical to a
  step that passed. That is how the `pyright` step looked healthy for its entire life while
  never executing once.

### Removed

- **`bth classify --no-content`** — named a feature that was designed and then explicitly
  rejected before implementation. The flag was copied verbatim from the spec's CLI-surface
  section, which was never scrubbed; the implementation landed five minutes later without it.
  Classification is pure regex on the filename stem, with no content I/O in the module.
- **`bth postmortem validate --strict`** — claimed to "treat missing run ID as error", but
  that is already enforced unconditionally and upstream: `parse_postmortem` raises before
  `validate_postmortem` is reached, and a postmortem with `campaign_id` and no `run_id` is
  valid by design. Unused since the file's first commit. `--strict-files` is genuinely wired
  and untouched.
- **`keep_cool` from the MCP `archive` tool** — removed rather than implemented, because
  `bathos.archive.archive()` only exports warm→cold and never removes cool-tier fragments.
  There is no deletion for a "keep" switch to suppress.
- **`pyright`** — this project does not use it. It was configured at v0.1.0 and never ran.
  Replaced by the `ty` gate above.
- Dead parameters behind the removed flags: `strict` and `catalog_dir` from
  `validate_postmortem` (of 21 call sites, zero passed `catalog_dir`), and the redundant
  `catalog_dir` from `check_baseline_ref_exists`, where `db_path` is derived from it at every
  call site.

---

## [0.13.0a1] - 2026-07-17

**Alpha pre-release.** Ships work merged since 0.12.0 that had accumulated without a
version bump; see the README's alpha notice — APIs here may still change without a
deprecation period.

### Added

- **Statistical battery + baseline-budget gates (B2-01, `stats_gates.py`)** — `run_stats_battery`
  (Wilcoxon/Friedman+Nemenyi, alpha=0.05 Holm; Cohen's d, win-rate, breakdown-point, ICC) and
  `check_baseline_budget_equivalence`, plus `wilcoxon_signed_rank`/`win_rate`/`breakdown_point`
  primitives.
- **`Run.seed` + HPO budget schema (B2-02)** — `Run.seed`, `Run.baseline_hpo_trials`,
  `Run.baseline_hpo_compute_budget` columns, and `campaigns.count_seeds_for_script`/
  `count_runs_for_script` conclude-time counting helpers (feed the seed/trial power floor).
- **Capability probe MCP endpoint (B2-06)** — liveness check for `Run.seed` + stats-battery
  availability, for callers gating on capability before dispatch.
- **Multi-parent campaign & run DAG + PROV emission (B2-03, `campaign_edges.py`)**.
- **Sidecar drift detection (B2-04)** — promotes `SIDECAR_HASH_MISMATCH` to a first-class check.
- **`stdout_sha256` + self-signed manifest verification (B2-07)**.
- **Bathos-side component-level sidecar binding (B2-08)** — cross-repo bridge support for
  component-granular attestation.
- **Bathos declared as a readback capability provider** (plugin registration).
- **S1-S7 readback/anchor/attestation/figure-registry/harness series** — read-back/query API
  (`resolve_pin`, campaign/figure sidecar readers), generic sidecar anchor insert-by-`(path,
  sha256)`, attestation sidecar kind + verdict-aware query, harness-as-bathos-run wrapper for
  `port/` T1-T5, typed pointer-only `figure_entry` schema, S3 durable (S3-backed) trust ledger
  with ratchet-enforced graduation, C3 concentration-alarm catalog-backed lint check.
- **`bth claim` subcommands** closing CLI/MCP parity gaps; env-gated cisterna telemetry cutover.

### Fixed

- Shared-secret token auth on write-verb MCP tools (debt #619).
- `validate_attestation` now enforced at register time (debt #638).
- Three audit debts closed in readback/attestation/trust-ledger (#639, #640, #645).
- Five cross-project bathos debt items resolved (#478, #477, #491, #479, #485/#487/#369).

---

## [0.12.0] - 2026-06-23

### Added

- **Claim-tier rigor** — pre-registered `claim.bth.toml` workflow for confirmation campaigns:
  - **`bth claim scaffold/register/validate`** — campaign-linked claim files with SHA integrity at register/conclude
  - **Union Gate** at `bth campaign conclude` — clause-coverage check; soft-block downgrade to `confounded` for confirmation/sequential modes
  - **`claim_coverage_<id>.json` sidecar** (AC-12) — emitted after conclude with covered/uncovered clause lists
  - **Heuristic discriminability lints** (AC-04/05/06) — zero-power, positive-testing-bias, and single-cell-gate advisories in `validate_claim` / `linter.py`
  - **AC-13 `[baseline_parity]` confound lint** — baseline admissibility and equivalence-bound checks
  - **Signal 12** in sprint-audit — flags confirmation campaigns with missing/unregistered claims
  - **Schema v8** — `claim_discriminates` and `claim_isolates` columns on warm tier (compact INSERT fix verified in #2276)
- **Literature-parity v1** — reusable cross-project baseline validation workflow (epic #2214):
  - **`parity.bth.toml` schema** + validator; **X1 cap-lattice grader** (`compute_grade`)
  - **`parity_validate.py`** runner + companion sidecar; **`attest_parity()`** atomic claim binding with R2 rollback (AC-21)
  - **`parity_confound_check()`** — infers `controlled` / `controlled-by-protocol` / `uncontrolled` from `parity_run_type` column + run outcome
  - **F2 conclude-gate** — downgrades confirmation verdict when `reference_parity` is uncontrolled
  - **F3 submit-gate** — `check_parity_confounds_for_submit()` for sidecar-declared parity prerequisites
  - **`bth campaign attest-parity`** + MCP **`claim_attest_parity`** (T8)
  - **Signal 13** — flags uncontrolled `reference_parity` on confirmation campaigns with registered claims (T9)
  - **Schema v9** — `parity_run_type` promoted to first-class COOL column (survives cool→warm compaction)
  - **Skill section** — literature-parity protocol in `/using-bathos`
- **AC-20 SHA-drift detection** (`#2580`) — `check_output_sha_drift()` compares catalog `output_metadata` SHA256 to on-disk files; `parity_confound_check()` downgrades controlled parity on drift; `bth check --check-outputs` reports drift and exits non-zero
- **Structured MCP error taxonomy** (#793) — `BathosErrorCode`, `traced_tool` catch-and-shape envelope, `tests/test_mcp_envelope.py`

### Fixed

- **`claim_discriminates` / `claim_isolates` NULL-on-ingest** in compact INSERT (#2276)
- **Parity gate remediation (B1)** — graded-path vs legacy equivalence-bound routing; `validate_claim` and conclude/submit gates aligned
- **`rich_fmt` test stability** — assert cell values instead of Rich-truncated column headers (debt #237)

### Notes

- Total suite: 908 tests passing. Literature-parity spec: `.praxia/docs/specs/260618_literature-parity-v1-design.md`. Claim-tier spec: `.praxia/docs/specs/260616_bathos-claim-tier-rigor-open-design-call.md`.

---

### Added

- **Experimental controls discipline** — enforcement of scientific controls at the sidecar, lint, submit, and sprint-audit levels:
  - **`stage_name` write path** — parsed from `[experiment].stage_name`, written to `Run` record at `runner.py`; non-canonical values coerced to `exploration`
  - **`[reproduction]` sidecar block** — `ReproductionBlock` dataclass with `tolerance_pct`, `reproduces_run`, and `requires_pass_stem` fields; structural validation in `validate.py`
  - **`[controls]` sidecar block** — `ControlsBlock` dataclass; `positive_outcome`/`negative_outcome` labels cross-validated against `[outcomes]` keys
  - **Reproduction prerequisite gate** (`bth submit`) — hard exit `REPRODUCTION_PREREQUISITE_UNMET` for `validation`/`production` stage experiments when a required predecessor run with `outcome=pass` is not found; advisory WARNING (no exit) for `exploration`/`calibration` stage
  - **`control_arm_rate` sprint-audit signal** (Signal 9) — flags campaigns at `validation`/`production` stage with zero `ctrl_*` outcome runs
  - **`baseline_ref` Tier-2 lint check** — queries warm-tier for referenced benchmark run UUID; emits WARNING if not found
  - **Novel/reproduces Tier-1 lint enforcement** — `ERROR` for `validation`/`production` sidecars missing `[reproduction]` block or `novel=true`
  - **`bth new-experiment` scaffold fix** — generated sidecar now passes `validate_sidecar` out of the box (fixed `reasoning`, `is_residual`, SQL conditions, `result_schema`, `stage_name`, `novel`, commented `[reproduction]`/`[controls]`)
  - **Submit-provenance Parquet** — atomic write to `submits/<slug>/` at `bth submit` time; accumulates all submission metadata
  - **`signal_submit_bypass_rate`** sprint-audit Signal 10 — fraction of campaigns where `bth submit` was bypassed (no matching provenance record)
- **Worktree-aware workspace resolution** (`src/bathos/workspace.py`). New `resolve_workspace(cwd)` returns a `WorkspaceContext` separating stable catalog **identity** (project slug, recorded `[project] root`) from the live **filesystem root** (`fs_root`) used for workspace-relative file operations. When `bth` runs from inside a git worktree, postmortem asset validation/scan now resolve against the live worktree checkout instead of the recorded main-checkout root. `fs_root` precedence: `BTH_WORKSPACE_ROOT` (new env var, must be absolute) → `git rev-parse --show-toplevel` → recorded `[project] root` → `cwd`. No schema change. Spec: `.praxia/docs/specs/260611_worktree-workspace-resolution.md`.
- **`BTH_WORKSPACE_ROOT`** env override, mirroring `BTH_PROJECT_SLUG`/`BTH_CATALOG_DIR`; now exported by the SLURM env helper (`templates/_bth_env.sh`) so cluster jobs in spool dirs resolve deterministically.

### Changed

- The MCP postmortem mirrors (`postmortem_template`, `postmortem_validate`, `postmortem_get`) now honor an explicit `workspace_root` argument as **top precedence**. Previously a discoverable `.bth.toml` recorded root silently overrode the caller-supplied `workspace_root`.

### Notes

- Total suite: 753 tests passing (4 skipped). Controls discipline spec: `.praxia/docs/specs/260612_experimental-controls-discipline-for-in.md`. Workspace resolution spec: `.praxia/docs/specs/260611_worktree-workspace-resolution.md`.

---

## [0.10.0] - 2026-06-08

### Added

- **`bth repair`** — catalog corruption scanner and repairer across all storage tiers. Runs in dry-run mode by default (`--dry-run`); pass `--apply` to execute. Flags: `--tier {cool,warm,archive,all}` (default `all`), `--from-warm` (detect runs present in the warm DB but missing from cool fragments), `--acknowledge-warm-loss` (required gate before a warm-DB rebuild that would destroy postmortem annotations or `output_metadata`).
  - **Sentinel cleanup** — removes stale write-in-progress sentinel files left by interrupted cool-tier writes.
  - **Corrupt-fragment quarantine** — unreadable cool Parquet fragments are moved aside to a quarantine directory instead of blocking compaction.
  - **Warm backup + loss gate** — before a `force_rebuild`, `bathos.db` is backed up to `bathos.db.bak-<timestamp>` (rotation keeps the most recent 3); the rebuild is gated behind `--acknowledge-warm-loss` whenever warm-only data is at risk. An unreadable warm DB is treated as data-at-risk and triggers the gate (`SystemExit(1)`) rather than silently proceeding.
  - **Warm→cool re-export** — `--from-warm` reconstructs missing cool fragments from warm-DB rows.
  - **Archive-tier quarantine** — archive partitions failing SHA256 or row-count verification are quarantined and recorded in the archive `manifest.json`.
- **MCP mirrors** — `repair_scan` (read-only scan) and `repair` (apply) tools in `mcp.py`, mirroring the CLI.
- **Test suite** — `tests/test_repair.py`, `tests/test_gwt1112_review.py`, and `tests/test_repair_archive_quarantine.py` covering all repair tracks (sentinel, quarantine, warm-loss gate, re-export, archive verification).

### Notes

- Supersedes the undocumented `0.9.1` tag, whose commits were an earlier parallel pass of the repair module now folded into this release. Total suite: 620 tests passing.

---

## [0.9.0] - 2026-06-04

### Added

- **`bth outputs list <run_id> [--live]`** — per-file listing of registered output artifacts (path, status, size, sha256) from the compact-time snapshot; `--live` re-stats from filesystem without writing back to catalog
- **`bth outputs summary [--project <slug>] [--since <period>]`** — aggregate output file counts, total bytes, and missing-file rate across all projects (or filtered); requires warm catalog (`bth compact` first)
- **`render_output_list` / `render_outputs_summary`** in `rich_fmt.py` — Rich-formatted output tables for the new commands
- **MCP mirrors** — `list_outputs(run_id, live=False)` and `outputs_summary(project=None, since=None)` in `mcp.py`
- **Scaffold two-phase comment** in `bth new-experiment` template — documents scalar-metrics (stdout JSON) vs. artifact-files (`--out` / `bth outputs`) distinction
- **`docs` optional extra** in `pyproject.toml` — `pip install bathos[docs]` installs Sphinx for building documentation; required by Read the Docs

### Fixed

- **`output_metadata` key inconsistency** in `query.py` — `_filter_runs_by_output_file` was checking `metadata.output_files` as a warm-tier fallback key; corrected to `output_metadata`
- **`.readthedocs.yaml` invalid key** — removed `python.version` (not valid in RTD config v2; version already specified under `build.tools.python`)
- **`docs/source/conf.py` stale release string** — updated from `0.1.0` to `0.9.0`
- **`pyproject.toml` stale version** — bumped from `0.7.0` to `0.9.0` to match CHANGELOG

### Notes

- Output metadata is a point-in-time snapshot captured once at first compact. Use `--live` for current filesystem state. Refresh-on-compact with change history is tracked as debt #71.

---

## [0.8.0] - 2026-06-02

### Added

- **POPPER sequential campaigns** — `mode="sequential"` for `bth campaign create --sequential`; converts Campaign into an anytime-valid sequential test based on e-value products (arXiv 2502.09858)
- **`[popper]` sidecar block** — `null_pass_rate`, `alt_pass_rate`, `stopping_threshold` (all required); optional `[popper.weights]` per-label likelihood-ratio overrides
- **`compute_evalue()`** in `sidecar.py` — likelihood-ratio e-value per run: alt/null for pass-direction, (1-alt)/(1-null) for fail-direction, 1.0 hard default for marginal/error/unknown
- **`campaign_runs` schema extension** — `evalue REAL CHECK (evalue IS NULL OR evalue > 0)`, `seq_position INTEGER`
- **`campaigns` schema extension** — `stopping_threshold REAL`; schema v6
- **Threshold lock** — `stopping_threshold` locks after the first non-error run is added; `CampaignError` on mismatch with restart-via-parent instructions
- **`bth campaign conclude --force` / `--abort-if-below-threshold`** — soft and strict premature-stopping guards
- **`bth campaign review` POPPER table** — per-script E_n product, n_effective, n_excluded, threshold_met via `render_popper_summary()`
- **Sprint-audit signal 8** — `premature_stopping_rate`: fraction of concluded sequential campaigns where final E_n < stopping_threshold
- **`check_popper_adversarial()`** — Tier-2 lint advisory for POPPER sidecars missing `adversarial_check` in all outcome branches
- **`validate_popper_block()`** — structural validation: range checks, null≠alt guard, threshold < 10.0 WARNING, weight key/value constraints

---

## [0.7.0] - 2026-06-01

### Added

- **`bth verify`** — catalog integrity command; `--tier cool/warm/archive/all`
- **`compact` transaction safety** — `BEGIN`/`COMMIT`/`ROLLBACK` wrapping; `PRAGMA integrity_check` on every DuckDB connect
- **`compact force_rebuild`** — removes existing `bathos.db` before compacting (corruption recovery)
- **Pre-migration `.bak` backup** — `bth migrate` writes a `.bak` before in-place rewrite
- **Archive SHA256 checksums** — per-file in `manifest.json`
- **`sync` truncation detection** — post-rsync check via `--itemize-changes`

### Changed

- **`fastmcp` promoted to main dependency**

---

## [0.6.1] - 2026-06-01

### Added

- **Sprint-audit threshold ADR** — domain rationale for all 7 signal thresholds; fixes `schema_overflow_rate` semantics
- **Tier-2 lint: `check_threshold_basis`** — warns for `regression_threshold` without `regression_threshold_basis`
- **`OutcomeSpec.source`** and **`Sidecar.regression_threshold_basis`** fields

---

## [0.6.0] - 2026-05-29

### Added

- **`outcome="error"` first-class** — `GateErrorCode` / `GateErrorPayload` taxonomy (11 codes)
- **Pre-execution manifest** — `.bth.lock.toml` schema v5; content-hashes sidecar + script at run start
- **`adversarial_check` field** — per-outcome text field; Tier-2 lint enforcement in `--agent-mode`
- **`bth cite`** — structured run citations (BibTeX / plain text)
- **`bth lineage --format prov`** — W3C PROV-JSON 1.0 lineage export
- **Sprint-audit 7-signal extension** — `error_rate`, `bypass_explicit`, `bypass_in_agent_mode`, `outcome_entropy`, `unfired_branches`, `schema_overflow_rate`, `post_hoc_bias_flag`
- **Cluster submission** — `bth submit` via myxcel; `slurm_array_task_id` field; `ClusterConfig`
- **Schema v5** — `manifest_sha256`, `manifest_path`, `outcome_error_reason`, `adversarial_check_status`

---

## [0.5.0] - 2026-05-25

### Added

- **Telemetry** — structured JSONL with 9 event surfaces; SLURM-safe per-process files; rides `bth sync`
- **`bth view`** — local FastAPI dashboard (`bathos[viz]`); read-only; 1000-run cap
- **`bth export --html`** — static HTML report from warm catalog
- **`bathos[viz]` optional extra** — FastAPI + Jinja2 + Alpine.js + Pico CSS (vendored MIT)
- **Rich formatters** (`rich_fmt.py`) — `render_runs_table`, `render_run_detail`, `render_campaign_table`, `render_campaign_review`

---

## [0.4.1] - 2026-05-21

### Added

- **Postmortem tracking** — `*.bth.postmortem.toml` format for capturing experiment retrospectives; tracked in git (not gitignored); supports `[postmortem]`, `[decisions]`, `[asset_links]`, and `[anomalies]` sections
- **`bth postmortem validate <file>`** — CLI command to validate a postmortem TOML file; checks refutation consistency, asset path containment, sha256 checksums, and git drift; exits non-zero on violations with structured error output
- **`postmortem_scaffold` MCP tool** — scaffolds a new `*.bth.postmortem.toml` with pre-populated sections from the associated run record
- **`postmortem_validate` MCP tool** — validates a postmortem file, returning structured violations for agentic workflows
- **`postmortem_get` MCP tool** — retrieves postmortem data for a run by run ID or file path
- **Schema v4** — 10 new DuckDB columns for postmortem metadata; `compact` syncs postmortem data via both INSERT and UPDATE paths
- **`script_sha256`** — SHA-256 hash of the script file computed in `runner.py` at experiment launch and stored in the run record

### Fixed

- **`catalog_dir` tilde not expanded** — `load_project_config` now calls `.expanduser()` on `root` and `catalog_dir` paths; previously `Path("~/projects/asr/.bth/catalog")` was treated as a relative path starting with a literal `~`, causing `bth compact` to report "Compacted 0 runs", `bth sql` to report "No warm catalog", and `bth find` to stall — all despite the catalog existing at the correct absolute path
- **`bth sync` indefinite hang** — `sync_catalog()` now passes SSH options (`ConnectTimeout=10`, `BatchMode=yes`) to rsync so unreachable hosts fail in ≤10 s instead of blocking forever; adds `subprocess.run(timeout=120)` as a safety net; raises `RuntimeError` with actionable message on timeout
- **Parquet timestamp timezone-aware** — timestamps loaded from Parquet are now always timezone-aware (UTC) to prevent `TypeError` when comparing with aware datetimes in query functions

---

## [0.4.0] - 2026-05-21

### Added

- **Per-project sync filtering** — `bth sync` now pushes/pulls only the current project's runs; output reports filtered count (e.g., `Pushed 47 runs (filtered 275 from other projects)`)
- **`bth migrate-to-project-subdirs`** — migrates flat cool-tier catalogs to the `runs/<slug>/run_<uuid>.parquet` layout
- **`sync_filter` config knob** — set `sync_filter = "none"` in `.bth.toml` to disable per-project filtering and sync all projects

### Changed

- **Cool-tier layout** — per-run Parquet fragments now stored at `runs/<slug>/run_<uuid>.parquet` instead of flat `runs/run_<uuid>.parquet`; old layout still readable, use `bth migrate-to-project-subdirs` to upgrade

---

## [0.3.0] - 2026-05-20

### Added

- **Agentic integrity gate layer** — `prereg.py` enforces sidecar presence and structural validity before any run in `scripts/experiments/`, `scripts/benchmarks/`, or `scripts/validation/`; structured JSON gate errors returned on failure with `gate_schema_version: 1`, `errors[]`, and `remediation` guidance
- **Run modes: collaborative / autonomous** — `bth run --agent-mode <mode>`; priority chain: CLI flag → sidecar `[experiment] agent_mode` → project `.bth.toml` `[defaults]` → global config → `"collaborative"`; autonomous mode enforces first-of-kind check (blocks re-running the same script at the same git HEAD)
- **Sidecar structural validator** (`validate.py`) — checks `[outcomes.*]` blocks for `condition`, `decision`, `reasoning` fields; validates DuckDB SQL conditions; requires at least one `is_residual = true` fallback branch; requires at least one `result_schema` field referenced in conditions
- **Schema v3** — 8 new fields on `Run`: `sidecar_sha256`, `sidecar_path`, `parent_run_id`, `agent_mode`, `sidecar_mode`, `outcome_is_residual`, `skill_sha256`, `campaign_id`; full migration chain v0→v1→v2→v3
- **Result emission pipeline** — `$BTH_RESULTS_PATH` env var (or `<stem>.bth-results.json` fallback) connects script output to outcome evaluation; `run.outcome` now populated from sidecar conditions at run-end
- **Lineage tracking** — `bth run --derived-from <run-id>` links runs into a DAG; `bth lineage <run-id>` shows ancestor chain via recursive CTE with cycle protection
- **Campaigns** — `bth campaign create/add/conclude/ls/show/review`; two modes: `exploration` (no temporal constraint) and `confirmation` (enforces runs must postdate campaign creation); campaign membership written to cool fragment at run time and auto-populated to warm `campaign_runs` table at compaction
- **Sprint audit** — `bth sprint-audit [--hours N]` cross-project audit across all registered projects; skips projects with incompatible schema version with warning; detects unknown outcomes, bypass spikes, residual rate anomalies
- **Tier-2 lint checks** (`bth lint` extended) — `check_residual_rates` (warn >10% per campaign), `check_bypass_trend` (warn if bypass rate increasing week-over-week), `check_unfired_branches` (warn if all runs in a group map to same outcome)
- **MCP campaign tools** — `campaign_create`, `campaign_list`, `campaign_review`, `campaign_conclude` exposed as MCP tools; `run` tool extended with `agent_mode`, `campaign_id`, `derived_from`, `no_sidecar` parameters; gate failures returned as structured tool results
- **CLI flags** — `bth run --agent-mode`, `--no-sidecar`, `--derived-from`, `--campaign`; `bth ls --outcome`, `--sidecar-mode`
- **SKILL.md agentic integrity section** — three-tier taxonomy (Tier 1: validate, Tier 2: lint, Tier 3: principles) + campaign workflow examples

### Fixed

- `compact.py` — outcome labels from cool fragments now preserved during warm-tier promotion (previously silently set to NULL)
- `prereg.py` — `check_first_of_kind()` SQL query now parameterised (previously used f-string interpolation, SQL injection risk)
- `compact.py` — `_migrate_v1()` now hardcodes target version `"2"` (previously referenced `CURRENT_SCHEMA_VERSION` dynamically, which would cause v1→v3 skip when version bumped)
- `query.py` — `lineage()` CTE now handles NULL `parent_run_id` via `COALESCE` and guards against cycles with `depth < 50` limit
- `campaigns.py` — temporal ordering comparison now uses parsed datetimes with timezone normalisation (previously compared heterogeneous types as strings)

---

## [0.2.1] - 2026-05-19

### Fixed

- **Skill export** — skill is now written as `using-bathos/SKILL.md` (directory format) with proper YAML frontmatter, matching the Claude Code skill loader convention; previously exported as a flat `.md` file with no frontmatter
- **Version stamp placement** — HTML version comment is now inserted after the frontmatter closing `---` rather than before it, so frontmatter parsers see clean YAML
- **Wheel packaging** — `agent_assets/` is now bundled into the wheel via `force-include`, so `bth export` works from an installed (non-editable) copy

### Added

- **Public alpha notice** — README now prominently notes that bathos is experimental, WIP, and should be treated as a public alpha

---

## [0.2.0] - 2026-05-19

### Added

- **`bth remote`** — new subcommand group for managing sync remotes
  - `bth remote add <name> <host:path>` — add a remote, written to `.bth.toml` via `tomlkit` (preserves comments and formatting)
  - `bth remote list` — tabular display of configured remotes
  - `bth remote remove <name>` — remove a remote, cleans up empty `[remotes]` section
  - `bth remote test <name>` — SSH connectivity check with latency measurement
- **`bth sync` optional remote** — remote argument is now optional; auto-selected when exactly one remote is configured, error with names listed when multiple are present
- **`@bth.experiment` decorator** — provenance-capturing decorator for Typer-based scripts; records git state, timing, exit code, and output paths without modifying script behaviour
- **`bth lint`** — naming convention and sidecar enforcement checker across all `scripts/` subdirectories
- **`bth new-experiment`** — scaffolds a new experiment script and companion sidecar in `scripts/experiments/`
- **`bth migrate`** — upgrades cool-tier Parquet fragments to current schema without data loss
- **`bth catalog-version`** — reports current schema version and migration status of cool and warm tiers
- **`bth export`** — exports the `using-bathos` Claude Code / Gemini skill and registers the MCP server in the tool's config file (`~/.claude.json` for Claude Code user level)
- **Schema versioning** — `CURRENT_SCHEMA_VERSION` constant centralised in `schema.py`; `_schema_migrations` audit table written on every `bth compact`

---

## [0.1.0] - 2026-05-18

### Added

#### Core CLI Commands (v0.1 feature-complete)

- **`bth init`** — Initialize experiment tracking in a project directory
  - Creates script subdirectories with required structure
  - Generates `.bth.toml` project configuration
  - Exports `_bth_env.sh` for SLURM integration
  - Sets up `.gitignore` for catalog and cache directories

- **`bth run`** — Execute a tracked script with automatic provenance capture
  - Wraps script execution with subprocess isolation
  - Captures git state (repo, HEAD SHA, dirty flag)
  - Records SLURM job context when available
  - Writes atomic Parquet fragments to cool-tier catalog
  - Supports environment variable overrides

- **`bth ls`** — List recent experiment runs with rich formatting
  - Displays run metadata (timestamp, script, git SHA, outcome)
  - Filters by script directory or project slug
  - Shows active/failed runs with visual indicators
  - Banner displays catalog path and warm DB status

- **`bth show`** — Display detailed metadata for a specific run
  - Prints all provenance fields (git state, SLURM context, timing)
  - Shows result schema fields and outcome label
  - Expands metadata JSON for human-readable inspection

- **`bth find`** — Query runs with SQL-like filtering
  - Filter by script name, git SHA, outcome, or custom fields
  - Output format options: table (default), json, parquet
  - Optional `--output-file` parameter for file-level filtering
  - Uses DuckDB backend (warm DB or cool-tier Parquet scan)

- **`bth sql`** — Execute arbitrary SQL against the catalog
  - Queries both cool-tier (Parquet fragments) and warm-tier (DuckDB)
  - Returns results in json, table, or parquet format
  - Error messaging for missing warm DB with remediation hint

#### Tiered Storage & Compaction

- **Cool tier** — Per-run atomic Parquet files
  - SLURM-safe parallel writes via write-then-rename
  - Minimal schema: 13 provenance fields + result JSON column
  - Files located at `~/.bth/catalog/runs/run_<uuid>.parquet`

- **Warm tier** — DuckDB database for interactive queries
  - **`bth compact`** — Ingest cool→warm with schema migrations
  - Executes in background or foreground
  - Fragment count reporting and caching

- **Schema versioning** — v1→v2 migration with chaining
  - v1: core provenance fields
  - v2: adds hostname field (defaults to `socket.gethostname()`)
  - **`bth check`** — Validate run git-drift and schema freshness
  - Reports stale runs vs current HEAD
  - Supports `--check-outputs` for file-level verification

#### Archive & Cleanup

- **`bth archive`** — Export warm→cold partitioned Parquet
  - Partitions by project, year, month for historical bulk export
  - Supports `--dry-run` for preview
  - Ready for cluster remote archival

#### Extended Metadata

- **Hostname capture** — Tracks execution machine
- **SLURM integration** — Records job ID, partition, node when available
- **Outcome column** — Pre-registration outcome labels at run-end
- **Output metadata** — File-level tracking during `bth compact`

### Architecture

- **Stack**: Python 3.12, Typer, DuckDB, PyArrow, Parquet
- **Entry points**: `bth` (CLI), `bth-mcp` (FastMCP server, optional)
- **Tests**: 44 passing tests covering all CLI commands, schema migrations, and integration

### Documentation

- Comprehensive `pyproject.toml` with classifiers, URLs, and entry points
- Apache 2.0 LICENSE file with copyright notice
- README with quick-start guide and architecture overview

---

## Notes

**What's not in v0.1:**
- FastMCP server (planned for v0.2)
- Sidecar pre-registration enforcement
- Global instruction portability
- Frontmatter support (planned for v0.2)

**Backlog (v0.2 candidates):**
- #128: FastMCP server implementation
- #131: Enhanced SLURM integration
- #132: `bth new-experiment` scaffold command
- #133: PyPI release & RTD setup
- #135–142: Schema versioning, results management, archive tier

See `.praxia/specs/bathos-design.md` and project backlog for full roadmap.
