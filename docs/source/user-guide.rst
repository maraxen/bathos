User Guide
==========

This guide covers installing bathos, running your first experiment, and using the CLI commands to manage your research catalog.

Installation
------------

Install bathos with ``uv tool``:

.. code-block:: bash

    uv tool install bathos

This installs the ``bth`` command-line tool globally. Verify installation:

.. code-block:: bash

    bth --version
    bth --help

Quick Start
-----------

Initialize a new project:

.. code-block:: bash

    bth init --slug my-project

This creates a `.bth.toml` file in your project root, initializing the experiment catalog.

Run an experiment:

.. code-block:: bash

    bth run scripts/experiments/test_nvt.py --arg1 value1

The CLI captures provenance (timestamp, git state, script path, arguments) and records a run in the local catalog at ``~/.bth/catalog/runs/``.

List all runs:

.. code-block:: bash

    bth ls

Show details of a specific run:

.. code-block:: bash

    bth show <run_id>

Query runs by project or status:

.. code-block:: bash

    bth find --project my-project --status pass

CLI Reference
-------------

**bth init**

Initialize a project catalog.

.. code-block:: bash

    bth init --slug <PROJECT_SLUG> [--root <PATH>]

- ``--slug``: Unique project identifier (required)
- ``--root``: Project root directory (default: current directory)

Creates ``.bth.toml`` with default configuration.

**bth run**

Execute a script and capture provenance.

.. code-block:: bash

    bth run <SCRIPT_PATH> [--arg1 value1] [--output-paths <PATH>] [--tags <TAG>] [--campaign-id <ID>]

- ``SCRIPT_PATH``: Path to Python script to run
- ``--arg*``: Arguments passed to the script
- ``--output-paths``: Register an output file produced by this run (repeatable)
- ``--tags``: Attach a search tag to this run (repeatable)
- ``--campaign-id``: Associate this run with a campaign

Returns: run ID, exit code, and metadata.

**bth ls**

List all runs in the catalog.

.. code-block:: bash

    bth ls [--limit 10] [--format json|table]

- ``--limit``: Number of runs to return (default: 10)
- ``--format``: Output format (default: table)

**bth show**

Display full details of a run.

.. code-block:: bash

    bth show <RUN_ID> [--format json|table]

- ``RUN_ID``: Run identifier
- ``--format``: Output format (default: json)

**bth find**

Query runs by pattern and status.

.. code-block:: bash

    bth find [--project <SLUG>] [--tags <TAG>] [--status pass|fail|stale] [--since <DURATION>]

- ``--project``: Filter by project slug (exact match)
- ``--tags``: Filter to runs with any of these tags (repeatable)
- ``--status``: Filter by outcome (pass, fail, stale)
- ``--since``: Relative time filter, e.g. ``7d`` or ``24h``

**bth sql**

Execute raw SQL queries against the catalog.

.. code-block:: bash

    bth sql "SELECT run_id, status FROM runs WHERE status='pass' LIMIT 10"

Direct database access for advanced filtering.

**bth compact**

Compact cool-tier Parquet fragments into warm-tier DuckDB.

.. code-block:: bash

    bth compact [--dry-run]

- ``--dry-run``: Preview compaction without making changes

Moves data from ``~/.bth/catalog/runs/`` (cool) to ``~/.bth/catalog/bathos.db`` (warm).

**bth archive**

Export warm-tier DuckDB to cold-tier partitioned Parquet.

.. code-block:: bash

    bth archive [--project <SLUG>] [--dry-run]

- ``--project``: Limit export to one project (optional)
- ``--dry-run``: Preview export without making changes

Exports to ``~/.bth/catalog/archive/project=<SLUG>/year=<YYYY>/month=<MM>/``.

**bth check**

Validate run freshness and git state.

.. code-block:: bash

    bth check [--status-filter <STATUS>] [--check-outputs]

- ``--status-filter``: Filter runs by status (e.g., ``STALE``)
- ``--check-outputs``: Verify recorded output files and SHA256 hashes

Checks if runs are still valid against current git HEAD. Flags stale runs.

**bth sync**

Synchronize catalog between local machine and cluster.

.. code-block:: bash

    bth sync [<remote-name>] [--pull]

- ``<remote-name>``/``--remote-name``: Remote name configured via ``bth remote add`` (auto-selected if only one is configured)
- ``--pull``: Download from cluster (default: upload)

.. code-block:: bash

    bth sync --machine <name> [--run <id>]
    bth sync --status

- ``--machine``: Pull every project's run log from one machine (a myxcel profile name that is also an ssh host). Needs no project or configured remote, but the run log must be on (``bth migrate --to-log``). Afterwards, an older ``bth`` on the same catalog reports ``log_watermark_shrunk`` in ``bth verify`` and refuses to rebuild the index. Nothing is lost; upgrade it.
- ``--status``: Show what has been received from each machine, without the network. Exits 1 if a log file is missing, incomplete or not indexed yet, or the last sync did not finish.

**bth postmortem**

Validate a postmortem file for a completed experiment.

.. code-block:: bash

    bth postmortem validate <FILE>

- ``FILE``: Path to a ``*.bth.postmortem.toml`` file

Postmortem files are plain TOML tracked in git alongside experiment scripts. They capture retrospective notes, decisions, asset checksums, and anomalies. The validator checks refutation consistency, asset path containment, sha256 checksums, and git drift, exiting non-zero if violations are found.

Example postmortem file:

.. code-block:: toml

    [postmortem]
    run_id = "run_abc123"
    summary = "NVT equilibration stable at 300K ± 2K over 50ps"
    outcome = "pass"

    [decisions]
    dt_choice = "0.5 fs chosen for SETTLE+Langevin stability"

    [asset_links]
    trajectory = "outputs/run_abc123/traj.dcd"
    log = "outputs/run_abc123/md.log"

    [anomalies]
    # none observed

Script Directory Convention
---------------------------

Bathos recognizes script directories with specific naming conventions:

.. list-table::
   :header-rows: 1
   :widths: 20 30 20 20

   * - Directory
     - Purpose
     - Schema enforced
     - Tracked
   * - ``scripts/experiments/``
     - Hypothesis-driven experiments
     - hypothesis + outcomes
     - Yes
   * - ``scripts/benchmarks/``
     - Performance benchmarks
     - baseline + metric
     - Yes
   * - ``scripts/validation/``
     - Property validation
     - property + reference
     - Optional
   * - ``scripts/analysis/``
     - Data analysis
     - none
     - Optional
   * - ``scripts/data/``
     - Data prep and utilities
     - none
     - No
   * - ``scripts/debug/``
     - Debugging and investigation
     - symptom + suspected_cause
     - No

Output Formats
--------------

The ``--format`` flag controls CLI output:

**Table format (default)**

Human-readable ASCII table:

.. code-block:: text

    run_id                              script                    status      created_at
    ----                                ------                    ------      ----------
    run_abc123                          experiments/test_nvt.py   pass        2026-05-18
    run_def456                          experiments/test_nvt.py   fail        2026-05-17

**JSON format**

Structured JSON for scripting:

.. code-block:: json

    [
      {
        "run_id": "run_abc123",
        "script": "experiments/test_nvt.py",
        "status": "pass",
        "created_at": "2026-05-18T12:00:00Z"
      }
    ]

Tips & Troubleshooting
----------------------

**Runs not appearing in catalog**

Verify ``bth init`` was run and ``.bth.toml`` exists:

.. code-block:: bash

    cat .bth.toml

**Slow bth ls / find queries**

Run ``bth compact`` to move cool-tier data to warm-tier DuckDB:

.. code-block:: bash

    bth compact

**Can't run scripts on cluster**

Ensure ``BTH_PROJECT_SLUG`` environment variable is set in your job script:

.. code-block:: bash

    source scripts/slurm/_bth_env.sh
    bth run scripts/experiments/run.py

See :doc:`slurm-integration` for details.

Next Steps
----------

- Read the :doc:`architecture` guide to understand tiered storage
- Configure SLURM integration: :doc:`slurm-integration`
- Explore the :doc:`api` reference
- Contribute to bathos: :doc:`contributing`

Reading a parity headline
-------------------------

A passing parity result says what is missing beside the pass word. The stored clause value stays as graded; the badge, report, history, claim messages, readiness and ``bth parity grade`` show:

.. list-table::
   :header-rows: 1

   * - Headline
     - Meaning
   * - ``PASSES (PARTIAL: 2 not run)``
     - 2 required cells have no verdict because they never ran. A bare number means cells.
   * - ``PASSES (PARTIAL: 2 inputs not run)``
     - No run wrote a result for 2 inputs of a counted per-input cell.
   * - ``PASSES (PARTIAL: 1 not run in base chain-a-v1)``
     - A record further down the ``chained_record`` chain is partial; the name says which.
   * - ``PASSES (base chain-a-v1 coverage unknown: regrade)``
     - A chained record graded before 0.24.1 did not keep what its base missed. Regrade it. Where the base result cannot be read from this store the text says ``restore its base result, then regrade``.
   * - ``PASSES (coverage unknown: regrade)``
     - A result of 0.24.0 or earlier that can be read two ways about which cells it counted, or the ``as registered`` side of any dual display graded before 0.24.1. Regrade it.
   * - ``PASSES (2 inputs refused by the port)``
     - A passing per-input use tolerated port refusals (``refused by one side`` when a 0.24.0 result cannot say which).

In a dual display each side counts its own gaps: the ``as registered`` text names what the registered declaration's run missed, even where an amendment dropped those inputs or cells.

Only what the verdict counts is named: exploratory cells and cells below ``badge_min_tier`` are not, and waived or not-covered cells are not "not run". A partial record, or one whose coverage (its own or a base's) is unknown, does not satisfy a claim binding or readiness criterion C10. The ``PARTIAL`` verdict of ``bathos-literature-parity`` is a different thing (accepted deviations in a literature reproduction).
