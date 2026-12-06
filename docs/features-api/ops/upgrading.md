# Upgrading NeuroStrata — Lifecycle & Schema Migration

Schema and config defaults are upgraded automatically. **Upgrading from ≤1.17.x is not zero-touch for the index:** parser logic version 3 forces one full reparse/re-embed so pre-fix rows pass through the secret scanner and the type-change logic.

## Upgrade from ≤1.17.x (one-time reparse)

- **Disk:** the old generation stays active while the new one stages, so plan for about **2× the store size** in free space. The ingest preflight refuses to start when the filesystem cannot hold the projection.
- **Time:** one full walk of every ingested directory, plus embedding and relink. Large stores take proportionally longer.
- **Pool:** the default buffer-pool cap is 384 MB (`storage_hygiene.buffer_pool_mb`); a reparse stages roughly twice the rows. Raise it or set `NEUROSTRATA_BUFFER_POOL_MB=0` to let the engine size it if a large store hits a pool-full error.
- **Rollback:** keep a store backup before the upgrade. The previous generation remains readable until the new one publishes; a failed reparse aborts staging and leaves the old generation active.
- **Secrets:** rows indexed before the fix are re-scanned. A file that trips the scanner is skipped and reported; check `files_skipped` after the first post-upgrade ingest.

After this one-time reparse, later upgrades return to the automatic path below.

## How automatic upgrades work

## How Zero-Touch Upgrades Work

1. **Replace or rebuild the binary:**
   ```bash
   scripts/build.sh
   systemctl --user restart neurostrata.service
   ```
2. **Start your agent session as usual:**
   On the very first `neurostrata_get_snapshot` call after an upgrade, NeuroStrata automatically:
   - **Backfills Database Schema & Metadata Defaults:** Any new tables, columns, or task/procedure metadata fields are backfilled in-place on startup (`src/store/ladybug.rs`).
   - **Self-Heals Git Hooks:** `hook_hygiene` checks `.git/hooks/pre-commit` and `.git/hooks/pre-push` against the new binary version, backs up stale NeuroStrata hooks to `.bak`, and writes the current scripts automatically.
   - **Refreshes Embedded Harness Plugins:** Extracts the updated zero-dependency plugin bundles into `.NeuroStrata/plugins/<harness>/dist/index.js` and verifies your harness configuration (`opencode.json`, `.claude/settings.local.json`, `.hermes/`, `.codex/`, `.openclaw/`, Copilot CLI).
   - **Applies Lifecycle Wire Deltas:** `compute_lifecycle_delta` compares the project's registered `doctor_state` against the new version's `AUTOMATIC_WIRES`, `REMINDER_WIRES`, and `VALID_FIRES_ON` triggers. If new wires exist, the snapshot instructs the agent to run `neurostrata_task_setup` to register the delta automatically.

## Storage-engine upgrades (lbug)

An engine bump — the `lbug` pin in `Cargo.toml` / `Cargo.lock` — is not a
routine binary swap. A new engine can change the row API the store layer is
written against, and a store it checkpoints may not stay readable by the
previous engine, so the upgrade is gated:

1. **Prove on a copy.** Build the new binary, then open a *copy* of the
   production store with it — never the live store first. Take the copy
   from a stopped, checkpointed store (or a coordinated backup) with the
   WAL and sidecar files included; a file copy of a live, writing store
   can be torn and proves nothing. Verify: opens cleanly, memory counts
   exactly match the current binary on an identical copy, `doctor` output
   unchanged, an add/read/delete smoke passes, and a checkpoint + reopen
   keeps the counts — then open the copy the new engine checkpointed with
   the *previous* binary and verify the same counts there, so rollback
   compatibility is proven before cutover, not discovered during it. One
   trap governs the whole proof, writes included: with the daemon running,
   the CLI proxies requests to it over HTTP regardless of the configured
   store, so a proxied delete can delete a production memory and a proxied
   read silently answers from the live store. Stop the daemon or isolate
   the proof before trusting any of it.
2. **Stage the rollback parts before cutover.** Keep the previous binary
   intact, and snapshot the store while the daemon is stopped and
   checkpointed. Verify the snapshot opens under the previous binary.
3. **Flip and verify.** Stop the daemon, point the launcher at the new
   binary, and restart it — a running daemon keeps executing the binary it
   loaded, so a launcher change alone switches nothing. Verify the running
   build is the new binary, then verify `doctor`, live counts against the
   snapshot baseline, and a write smoke that exercises the embedder (a
   search returning a vector match).
4. **Observe.** Hold an observation window before treating the upgrade as
   settled. Rollback is re-pointing the launcher at the preserved binary
   and restarting the daemon; verify it with a vector-match search under
   the preserved binary, so a runtime mismatch that leaves the embedder
   down is caught. If the previous binary cannot reopen the checkpointed
   store (step 1 proves whether it can), restore the staged pre-cutover
   snapshot instead — the re-point alone is not the fallback for that
   case.

### Record: 0.23.0 → 0.23.1 (2026-12-05)

Production moved from lbug 0.23.0 to 0.23.1; the pin bump and the fallible-row
adaptation landed in PR #184. The install proof showed exact parity between
the two engines on identical store copies (3,230 memories; exports of 3,197
nodes / 449 links with identical id sets), and the cutover matched its
pre-cutover snapshot exactly (3,395 memories, `doctor` unchanged, write smoke
with a vector match). The 0.23.0 binary was verified to reopen a store the
0.23.1 engine had checkpointed, so rollback for this upgrade is the launcher
re-point alone; the previous binary and the pre-cutover snapshot are retained
regardless.