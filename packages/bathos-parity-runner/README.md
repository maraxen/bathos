# bathos-parity-runner

Standalone, zero-numpy, zero-bathos parity evidence runner (`parity-run`).

- Core runtime depends strictly on the Python standard library and `cisternal-core`.
- Optional `[compare]` extra installs `cisternal-core[numpy]` for local numeric
  preview comparisons (always labelled `"preview, not a graded result"`).
- Produces verifiable `cisternal-core` unit-pack evidence bundles that `bathos`
  imports and grades via `bth parity ingest <bundle>`.
