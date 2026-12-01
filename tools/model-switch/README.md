# Model-switch tool

A standing tool that executes an embedding-model change for the
NeuroStrata memory store as a scheduled, restart-driven operation:
qualify → freeze+capture → build → gate → flip → observe. The design
(`2026-11-30-neurostrata-model-switch-design.html`) governs; this README
is the operator surface.

The tool **executes** switches. It does not choose models: choosing a
model — and accepting its context-length and dimension trade-offs — is a
human decision made from the qualification report, and a switch is
schedulable only with a recorded approval against that report.

## Pieces

- **`neurostrata-switch`** (bin target `src/switch_main.rs`, operations
  in `src/switch_tool.rs`) — the stage operations behind a narrow
  interface: an export goes in, a store comes out, gates read JSON
  results. Subcommands: `spike` (Stage 0), `ingest` and `replay`
  (Stage 2 passes 1 and 3), `export`, `census`, `probe-store`
  (storage-version pre-flight), `smoke` (G-d shape). Every operation
  prints exactly one JSON result object and runs under an operator-
  supplied scratch `HOME` (`--home`, asserted against the process HOME).
  The interface is the seam where upstream #486's product path can
  later replace the local implementation (harness home: hybrid).
- **`neurostrata_switch_run.py`** (this directory) — the pipeline
  runner: run manifest + ledger, the shutdown-anomaly validation
  module, the memory floor, the downtime projection, the recorded-
  approval interlock, config copies-aside, rollback, and the
  observation follow-ups.

## Hard rules (encoded, not advisory)

- `relink_edges` is never invoked, in any role (upstream #487).
- The serving binary never opens the live old store before the flip;
  all pre-flip store contact is on copies. The snapshot is never
  opened by any binary.
- The daemon shutdown validates clean, or on the anomaly signature
  only on the full five-point on-disk pattern; anything else aborts
  with the old daemon restarted on the untouched store.
- A binary change is a separate re-pin + re-qualification event; this
  tool switches models on the current binary lineage only.
- Every process that loads the dynamic ONNX Runtime runs with
  `ORT_DISABLE_TELEMETRY=1`; the daemon bin path must answer
  `--version` from a clean environment (the F-1 wrapper) before a run
  starts.

## Operator flow (production)

```sh
RUN=~/.superpowers/sdd/<date>-switch-<model>
ARGS="--mode production --run-home $RUN \
  --tool-bin ~/workspace/neurostrata/bin/neurostrata-switch \
  --daemon-bin ~/workspace/neurostrata/bin/neurostrata-mcp \
  --ort-lib-dir ~/workspace/neurostrata/lib/ort-1.31.1 \
  --target-model <Model> --target-dims <D> --declared-dims <D> \
  --target-context <C> --corpus-export <latest-export.json> \
  --window-minutes 180 --store-slug <slug>"

python3 neurostrata_switch_run.py $ARGS qualify     # writes qualification-report.{json,md}
# a human reads the report (context exposure is priced there) and approves:
python3 neurostrata_switch_run.py $ARGS approve --by <name>
# in the named window:
python3 neurostrata_switch_run.py $ARGS run
# +24h / +72h:
python3 neurostrata_switch_run.py $ARGS observe-checkpoint
python3 neurostrata_switch_run.py $ARGS observe-close
```

`--flip-tap` parks the run at the flip gate with all four verdicts
recorded; `stage flip --tap-approved` releases it. Unattended is the
ruled default; the tap is a supported configuration.

## Rehearsal mode

`--mode rehearsal --prod-home <scratch home>` runs the identical
pipeline against a scratch "production home" (its own config, cache
copy, and store copy). Every daemon surface runs inside a private
network namespace, so a rehearsal can never reach — or be reached by —
the production daemon. Rehearsal approvals are recorded by the operator
running the rehearsal, under the authority that commissioned it; they
are not production approvals.

## Builds

The tool binary is built from this branch with the daemon's pin
discipline: `LBUG_VERSION=0.23.0`, `ORT_LIB_LOCATION` pointing at the
staged ORT 1.31.1 lib, `ORT_PREFER_DYNAMIC_LINK=1`, in a verified quiet
window (no concurrent cargo/rustc, MemAvailable ≥ ~1,800 MiB). The
installed artefact is pinned by sha256 in the build run's manifest.
