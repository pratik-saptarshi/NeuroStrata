#!/usr/bin/env python3
"""Model-switch pipeline runner.

Drives the six stages of the model-switch design
(`2026-11-30-neurostrata-model-switch-design.html`) for one switch run:

  0 qualify        (subcommand `qualify`) — spike + pin capture + storage
                   agreement + context-vs-corpus; writes the qualification
                   report. A switch is schedulable only after `approve`
                   records a human approval against that report's hash.
  1 freeze+capture — daemon stop validated by the shutdown-anomaly
                   module; quiescent snapshot (never opened); fresh
                   capture export frozen as the build input.
  2 build          — tool ingest (C2) -> product normalize -> tool
                   declaration replay, all over the frozen export.
  3 gate           — G-a sidecar, G-b export-diff, G-c census, G-d smoke.
  4 flip           — config-only; unattended once gates pass (a human tap
                   is a supported configuration: --flip-tap).
  5 observe        — observation window opened; `observe-checkpoint` and
                   `observe-close` perform the D2 follow-ups.

Every stage records its inputs' hashes, outputs, and verdict in
<run-home>/manifest.json before the next stage begins; the manifest is
the resume source of truth. A stage found complete with unchanged inputs
is not re-run; a stage found half-done restarts from its own beginning
against the same frozen inputs. Stage 4 is never resumed into blindly:
the runner first establishes which side of the flip the configs are on.

Modes: `production` operates on the real $HOME layout; `rehearsal`
operates on a scratch "production home" (--prod-home) and runs every
daemon surface inside a private network namespace, so a rehearsal can
never reach — or be reached by — the production daemon on port 34343.

Hard rules encoded here (from the design):
- relink_edges is never invoked, in any role.
- The serving binary never opens the live old store before the flip;
  all pre-flip store contact is on copies.
- The snapshot is never opened by any binary.
- Abort in stages 1-3 restarts the old daemon on the untouched old
  store: a production no-op.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

MEM_FLOOR_MIB = 1700
SECS_PER_NODE_DEFAULT = 0.23  # reference run: 619 s / 2703 nodes


# --------------------------------------------------------------------------
# small helpers

def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def mem_available_mib() -> int:
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    return 0


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Runner:
    def __init__(self, args):
        self.args = args
        self.mode = args.mode
        self.run_home = Path(args.run_home).expanduser().resolve()
        if args.corpus_export:
            args.corpus_export = str(Path(args.corpus_export).expanduser().resolve())
        self.run_home.mkdir(parents=True, exist_ok=True)
        (self.run_home / "logs").mkdir(exist_ok=True)
        (self.run_home / "scratch").mkdir(exist_ok=True)
        self.manifest_path = self.run_home / "manifest.json"
        self.ledger_path = self.run_home / "progress.md"
        if self.manifest_path.exists():
            self.manifest = json.loads(self.manifest_path.read_text())
        else:
            self.manifest = {
                "run_id": self.run_home.name,
                "mode": self.mode,
                "created": now_iso(),
                "target": {
                    "model": args.target_model,
                    "dims": args.target_dims,
                    "declared_dims": args.declared_dims,
                    "context": args.target_context,
                },
                "stages": {},
            }
            self.save_manifest()
        if not self.ledger_path.exists():
            self.ledger_path.write_text(
                f"# Switch run ledger — {self.run_home.name}\n\n"
                f"Mode: {self.mode}. Target: {args.target_model}.\n"
            )
        self.tool_bin = Path(args.tool_bin).expanduser().resolve() if args.tool_bin else None
        self.daemon_bin = Path(args.daemon_bin).expanduser().resolve() if args.daemon_bin else None
        self.ort_lib = str(Path(args.ort_lib_dir).expanduser()) if args.ort_lib_dir else None
        if self.mode == "production":
            self.prod_home = Path.home()
        else:
            self.prod_home = Path(args.prod_home).expanduser().resolve()
        self.prod_config_dir = self.prod_home / ".config" / "neurostrata"
        self.prod_config = self.prod_config_dir / "config.json"
        self.prod_embedders_path = self.prod_config_dir / "embedders.json"
        self.cache_source = (
            Path(args.cache_source).expanduser().resolve()
            if args.cache_source
            else Path.home() / ".cache" / "neuro" / "models" / "fastembed"
        )

    # -- bookkeeping ------------------------------------------------------

    def save_manifest(self):
        tmp = self.manifest_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.manifest, indent=2, sort_keys=True))
        tmp.replace(self.manifest_path)

    def ledger(self, text: str):
        with open(self.ledger_path, "a") as f:
            f.write(text.rstrip() + "\n")
        print(text, flush=True)

    def stage_begin(self, name: str, inputs: dict):
        st = self.manifest["stages"].get(name, {})
        st.update(
            {
                "status": "in_progress",
                "started": now_iso(),
                "inputs": inputs,
            }
        )
        self.manifest["stages"][name] = st
        self.save_manifest()
        self.ledger(f"\n## Stage {name} — begin {now_iso()}")

    def stage_done(self, name: str, outputs: dict, verdict: str = "PASS"):
        st = self.manifest["stages"][name]
        st.update({"status": "complete", "finished": now_iso(), "verdict": verdict, "outputs": outputs})
        self.save_manifest()
        self.ledger(f"Stage {name}: {verdict} — {json.dumps(outputs)[:600]}")

    def stage_skip_if_done(self, name: str, inputs: dict) -> bool:
        st = self.manifest["stages"].get(name)
        if st and st.get("status") == "complete" and st.get("inputs") == inputs:
            self.ledger(f"Stage {name}: already complete with identical inputs — skipped (resume).")
            return True
        return False

    def fail(self, stage: str, msg: str):
        st = self.manifest["stages"].get(stage, {})
        st.update({"status": "failed", "failed_at": now_iso(), "error": msg})
        self.manifest["stages"][stage] = st
        self.save_manifest()
        self.ledger(f"Stage {stage}: FAIL — {msg}")
        raise SystemExit(f"stage {stage} failed: {msg}")

    # -- environment / subprocess ----------------------------------------

    def base_env(self, home: Path) -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "NEUROSTRATA_TOKEN_DIR": str(home / ".config" / "neurostrata"),
            "ORT_DISABLE_TELEMETRY": "1",
            "HF_HUB_OFFLINE": "1",
            "TMPDIR": "/var/tmp",
        }
        if self.ort_lib:
            env["LD_LIBRARY_PATH"] = self.ort_lib
        return env

    def run_logged(self, name: str, argv: list, env: dict, timeout=None) -> tuple:
        log_path = self.run_home / "logs" / f"{name}.log"
        with open(log_path, "ab") as log:
            log.write(f"\n=== {now_iso()} $ {' '.join(str(a) for a in argv)}\n".encode())
            p = subprocess.run(
                [str(a) for a in argv],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
        return p.returncode, log_path

    def run_capture(self, name: str, argv: list, env: dict, timeout=None) -> tuple:
        log_path = self.run_home / "logs" / f"{name}.log"
        p = subprocess.run(
            [str(a) for a in argv],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        with open(log_path, "ab") as log:
            log.write(f"\n=== {now_iso()} $ {' '.join(str(a) for a in argv)}\n".encode())
            log.write(p.stdout.encode())
            log.write(p.stderr.encode())
        return p.returncode, p.stdout + p.stderr

    def netns_argv(self, argv: list) -> list:
        """Wrap a command in a private network namespace (loopback up), so
        its daemon probe on 127.0.0.1:34343 finds nothing and every CLI
        surface direct-opens the store its HOME's config names.

        -Urn (user + net namespace), not plain -n: this container grants
        no CAP_NET_ADMIN, so in a plain net namespace loopback stays DOWN
        — daemons can bind and listen but nothing can connect to them
        (rehearsal (a) freeze failure, 2026-12-01). Inside a user
        namespace the process owns the net namespace and may raise lo."""
        return [
            "unshare", "-Urn", "sh", "-c",
            "ip link set lo up 2>/dev/null; exec \"$@\"",
            "_",
        ] + [str(a) for a in argv]

    def run_cli(self, name: str, home: Path, cli_args: list, timeout=None) -> tuple:
        """A daemon-binary CLI surface under a scratch HOME, netns-isolated."""
        argv = self.netns_argv([self.daemon_bin] + cli_args)
        return self.run_capture(name, argv, self.base_env(home), timeout=timeout)

    def run_tool(self, name: str, home: Path, tool_args: list, timeout=None) -> tuple:
        """A neurostrata-switch operation; returns (rc, parsed JSON result)."""
        argv = [self.tool_bin] + tool_args + ["--home", str(home)]
        rc, out = self.run_capture(name, argv, self.base_env(home), timeout=timeout)
        result = None
        for line in reversed(out.strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    result = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue
        return rc, result, out

    # -- scratch homes ------------------------------------------------------

    def make_home(self, name: str, embedders_entries: list, db_path: Path = None) -> Path:
        home = self.run_home / "scratch" / name
        if home.exists():
            shutil.rmtree(home)
        (home / ".config" / "neurostrata").mkdir(parents=True)
        (home / ".cache" / "neuro" / "models").mkdir(parents=True)
        if db_path is not None:
            (home / ".config" / "neurostrata" / "config.json").write_text(
                json.dumps({"db_path": str(db_path)}) + "\n"
            )
        (home / ".config" / "neurostrata" / "embedders.json").write_text(
            json.dumps(embedders_entries, indent=2) + "\n"
        )
        shutil.copytree(self.cache_source, home / ".cache" / "neuro" / "models" / "fastembed")
        return home

    def prod_embedders(self) -> list:
        return json.loads(self.prod_embedders_path.read_text())

    def prod_db_path(self) -> Path:
        cfg = json.loads(self.prod_config.read_text())
        return Path(cfg["db_path"])

    def target_entry(self, pin_pair: dict) -> dict:
        return {
            "model_name": self.args.target_model,
            "dimensions": self.args.target_dims,
            "model_sha256": pin_pair["model_sha256"],
            "artifact_pin": pin_pair["artifact_pin"],
            "base_url": None,
            "api_key_env": None,
            "api_model": None,
        }

    def embedders_with_target(self, pin_pair: dict) -> list:
        """Target entry first (with the pin pair); the production list's
        other entries preserved; any older entry for the target or for
        the outgoing primary dropped (the copies-aside are the rollback
        configs — the reference flip's shape)."""
        old = self.prod_embedders()
        old_primary = old[0]["model_name"] if old else None
        rest = [
            e
            for e in old
            if e["model_name"] not in (self.args.target_model, old_primary)
        ]
        return [self.target_entry(pin_pair)] + rest

    # -- interlocks ---------------------------------------------------------

    def check_memory_floor(self, stage: str):
        mib = mem_available_mib()
        self.ledger(f"Memory floor check ({stage}): MemAvailable {mib} MiB (floor {MEM_FLOOR_MIB}).")
        if mib < MEM_FLOOR_MIB:
            self.fail(stage, f"MemAvailable {mib} MiB below the {MEM_FLOOR_MIB} MiB floor")

    def preflight(self):
        """Standing-infrastructure verification (design §7): the tool
        binary runs; the daemon bin path answers --version from a clean
        environment (the F-1 wrapper check); hashes recorded."""
        inputs = {
            "tool_bin": str(self.tool_bin),
            "daemon_bin": str(self.daemon_bin),
        }
        if self.stage_skip_if_done("preflight", inputs):
            return
        self.stage_begin("preflight", inputs)
        outputs = {}
        rc, out = self.run_capture(
            "preflight-tool-help",
            [self.tool_bin, "--help"],
            self.base_env(self.run_home / "scratch"),
        )
        if rc != 0:
            self.fail("preflight", f"tool binary --help rc={rc}")
        outputs["tool_bin_sha256"] = sha256_file(self.tool_bin)
        clean_env = {"PATH": "/usr/bin:/bin", "HOME": str(self.prod_home)}
        rc, out = self.run_capture(
            "preflight-daemon-version", [self.daemon_bin, "--version"], clean_env
        )
        outputs["daemon_version_clean_env"] = out.strip().splitlines()[-1] if out.strip() else ""
        if rc != 0:
            self.fail(
                "preflight",
                "daemon bin path does not answer --version from a clean environment "
                "(the F-1 wrapper is missing or broken)",
            )
        outputs["daemon_bin_sha256"] = sha256_file(self.daemon_bin)
        if self.args.wrapper_sha256:
            ok = outputs["daemon_bin_sha256"] == self.args.wrapper_sha256
            outputs["wrapper_sha_match"] = ok
            if not ok:
                self.fail("preflight", "daemon bin path hash != expected F-1 wrapper hash")
        self.stage_done("preflight", outputs)

    def require_approval(self):
        qual = self.manifest.get("qualification")
        appr = self.manifest.get("approval")
        if not qual or qual.get("verdict") != "qualified":
            self.fail("run", "no passing qualification in the run manifest")
        report = self.run_home / "qualification-report.json"
        if not report.exists() or sha256_file(report) != qual["report_sha256"]:
            self.fail("run", "qualification report missing or changed since qualification")
        if not appr:
            self.fail("run", "no recorded approval — a switch is not schedulable without one")
        if appr.get("report_sha256") != qual["report_sha256"] or appr.get("model") != self.args.target_model:
            self.fail("run", "recorded approval does not cover this qualification report / target model")

    # ------------------------------------------------------------------
    # Stage 0 · Qualify

    def cmd_qualify(self):
        a = self.args
        inputs = {
            "model": a.target_model,
            "dims": a.target_dims,
            "declared_dims": a.declared_dims,
            "context": a.target_context,
            "corpus_export": str(a.corpus_export) if a.corpus_export else None,
            "corpus_sha256": sha256_file(Path(a.corpus_export)) if a.corpus_export else None,
        }
        self.stage_begin("qualify", inputs)
        pin_probe_home = self.make_home(
            "qualify-home",
            [
                {
                    "model_name": a.target_model,
                    "dimensions": a.target_dims,
                    "base_url": None,
                    "api_key_env": None,
                    "api_model": None,
                }
            ],
        )
        spike_args = [
            "spike",
            "--model", a.target_model,
            "--dims", str(a.target_dims),
            "--declared-dims", str(a.declared_dims),
        ]
        if a.corpus_export:
            spike_args += ["--corpus-export", str(a.corpus_export), "--context", str(a.target_context)]
        rc, spike, _ = self.run_tool("qualify-spike", pin_probe_home, spike_args, timeout=1800)
        if rc != 0 or spike is None:
            self.fail("qualify", f"spike failed rc={rc}")
        # Storage-version agreement: the tool (builder) writes a probe
        # store; the serving binary must open a copy of it. A refusal
        # message is the version evidence (design §5).
        probe_dir = self.run_home / "scratch" / "probe-store"
        probe_file = probe_dir / "ladybug.store"
        rc, probe, _ = self.run_tool(
            "qualify-probe-store",
            pin_probe_home,
            ["probe-store", "--model", a.target_model, "--dims", str(a.target_dims),
             "--store-file", str(probe_file)],
            timeout=600,
        )
        if rc != 0 or probe is None:
            self.fail("qualify", f"probe-store failed rc={rc}")
        probe_copy_dir = self.run_home / "scratch" / "probe-copy"
        if probe_copy_dir.exists():
            shutil.rmtree(probe_copy_dir)
        probe_copy_dir.mkdir(parents=True)
        probe_copy = probe_copy_dir / "ladybug.store"
        shutil.copy2(probe_file, probe_copy)
        entries = self.embedders_with_target(spike["pin_pair"]) \
            if self.prod_embedders_path.exists() else [self.target_entry(spike["pin_pair"])]
        probe_home = self.make_home("probe-home", entries, db_path=probe_copy)
        rc, out = self.run_cli("qualify-probe-open", probe_home, ["namespaces"], timeout=600)
        refusal = re.search(r"Database file version: (\d+), Current build storage version: (\d+)", out)
        if refusal:
            agreement = {
                "agree": False,
                "builder_store_version": int(refusal.group(1)),
                "serving_store_version": int(refusal.group(2)),
                "evidence": refusal.group(0),
            }
        elif rc == 0:
            agreement = {"agree": True, "evidence": "serving binary opened the tool-built probe store (namespaces rc=0)"}
        else:
            agreement = {"agree": False, "evidence": f"probe open failed rc={rc} without a version refusal"}
        verdict = "qualified" if (spike["qualified"] and agreement["agree"]) else "not-qualified"
        report = {
            "target": inputs,
            "spike": spike,
            "storage_agreement": agreement,
            "builder": {
                "tool_bin": str(self.tool_bin),
                "tool_bin_sha256": sha256_file(self.tool_bin),
                "lbug_version_pin": a.lbug_version,
            },
            "serving_binary": {
                "daemon_bin": str(self.daemon_bin),
                "daemon_bin_sha256": sha256_file(self.daemon_bin),
            },
            "verdict": verdict,
            "qualified_at": now_iso(),
        }
        report_path = self.run_home / "qualification-report.json"
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True))
        md = self.run_home / "qualification-report.md"
        md.write_text(self.render_qualification_md(report))
        self.manifest["qualification"] = {
            "verdict": verdict,
            "report_sha256": sha256_file(report_path),
            "pin_pair": spike["pin_pair"],
            "at": now_iso(),
        }
        self.save_manifest()
        self.stage_done("qualify", {"verdict": verdict, "report": str(report_path)}, verdict=verdict)
        if verdict != "qualified":
            raise SystemExit(f"qualification verdict: {verdict} — no switch is schedulable")

    def render_qualification_md(self, report: dict) -> str:
        s = report["spike"]
        lines = [
            f"# Qualification report — {report['target']['model']}",
            "",
            f"- Verdict: **{report['verdict']}** ({report['qualified_at']})",
            f"- Loadability class: {s['class']} ({s['loader']['kind']})",
            f"- Declared dims: {s['declared_dims']} · actual dims: {s['actual_dims']} · width match: {s['width_match']}",
            f"- Cosine sanity: identical {s['cos_identical']}, paraphrase {s['cos_paraphrase']}, unrelated {s['cos_unrelated']} · sane: {s['sane']}",
            f"- Long-text embed ok: {s['long_embedded_ok']} · RSS after embeds: {s['rss_after_embeds_mib']} MiB",
            f"- Pin pair: model_sha256 `{s['pin_pair']['model_sha256']}` · artifact_pin `{s['pin_pair']['artifact_pin']}`",
            f"- Storage agreement: {report['storage_agreement']}",
        ]
        if s.get("corpus"):
            c = s["corpus"]
            lines += [
                f"- Corpus: {c['corpus_nodes']} texts · median {c['median_tokens']} tokens · p90 {c['p90_tokens']} · "
                f"max {c['max_tokens']} · over the {c['context']}-token context: {c['over_context_n']} texts ({c['over_context_pct']}%)",
            ]
        lines += [
            "",
            "A switch for this model is schedulable only with a recorded approval",
            "against this report (`approve` subcommand).",
            "",
        ]
        return "\n".join(lines)

    def cmd_approve(self):
        qual = self.manifest.get("qualification")
        if not qual or qual.get("verdict") != "qualified":
            raise SystemExit("no passing qualification to approve")
        self.manifest["approval"] = {
            "model": self.args.target_model,
            "report_sha256": qual["report_sha256"],
            "by": self.args.approve_by,
            "at": now_iso(),
            "note": self.args.approve_note or "",
        }
        self.save_manifest()
        self.ledger(
            f"\n## Approval recorded — {self.args.target_model} by {self.args.approve_by} "
            f"at {now_iso()} (report {qual['report_sha256'][:12]}…)"
        )

    # ------------------------------------------------------------------
    # Stage 1 · Freeze + capture

    def daemon_ctl(self, action: str, timeout=300) -> tuple:
        """Daemon control against the runner's production home. In
        rehearsal mode the daemon surfaces run inside a private net
        namespace (a long-lived namespace is held by the freeze helper);
        in production mode they run on the host network."""
        if self.mode == "rehearsal":
            argv = self.netns_argv([self.daemon_bin, action])
            return self.run_capture(f"daemon-{action}", argv, self.base_env(self.prod_home), timeout=timeout)
        return self.run_capture(
            f"daemon-{action}", [self.daemon_bin, action], self.base_env(self.prod_home), timeout=timeout
        )

    def validate_shutdown(self, store: Path, pre: dict, post: dict, rc: int, output: str,
                          daemon_down: bool, lock_free: bool) -> dict:
        """The shutdown-anomaly module (design §4). A clean rc=0 shutdown
        validates on daemon-down + lock-free. The anomaly signature
        (rc=1, the verbatim contradictory message) validates ONLY on the
        full five-point on-disk pattern; anything else fails closed."""
        wal_live = [
            p.name for p in store.parent.iterdir()
            if p.name in (store.name + ".wal", store.name + "-wal",
                          store.name + ".shm", store.name + "-shm")
        ] if store.parent.exists() else ["<store dir missing>"]
        points = {
            "1_daemon_exited": bool(daemon_down),
            "2_lock_free": bool(lock_free),
            "3_no_live_wal": len(wal_live) == 0,
            "4_mtime_is_shutdown_instant": int(post["mtime"]) == int(post["shutdown_epoch"]),
            "5_size_unchanged": pre["size"] == post["size"],
        }
        anomaly_shape = (
            rc == 1
            and "final checkpoint did not complete" in output
            and "checkpointed" in output
        )
        if rc == 0 and points["1_daemon_exited"] and points["2_lock_free"]:
            verdict, kind = True, "clean"
        elif anomaly_shape:
            verdict, kind = all(points.values()), "anomaly-five-point"
        else:
            verdict, kind = False, "unrecognized"
        return {
            "verdict": "PASS" if verdict else "FAIL",
            "kind": kind,
            "shutdown_rc": rc,
            "points": points,
            "wal_live": wal_live,
        }

    def freeze_rehearsal(self) -> dict:
        """Rehearsal freeze: start the scratch daemon inside one private
        net namespace, shut it down there, and hand the runner the raw
        facts (rc, output, store stats) for the anomaly module. The
        scratch store is a copy the runner placed at the scratch
        production db_path beforehand."""
        store = self.prod_db_path()
        helper = self.run_home / "scratch" / "freeze-helper.sh"
        raw = self.run_home / "scratch" / "freeze-raw"
        if raw.exists():
            shutil.rmtree(raw)
        raw.mkdir(parents=True)
        helper.write_text(f"""#!/usr/bin/env bash
set -u
ip link set lo up 2>/dev/null
export HOME="{self.prod_home}"
export NEUROSTRATA_TOKEN_DIR="{self.prod_home}/.config/neurostrata"
export ORT_DISABLE_TELEMETRY=1 HF_HUB_OFFLINE=1 TMPDIR=/var/tmp
BIN="{self.daemon_bin}"
STORE="{store}"
RAW="{raw}"
"$BIN" daemon > "{self.run_home}/logs/freeze-daemon.log" 2>&1 &
DPID=$!
for i in $(seq 1 120); do
  python3 -c "import socket; socket.create_connection(('127.0.0.1', 34343), 1).close()" 2>/dev/null && break
  sleep 1
done
stat -c %s "$STORE" > "$RAW/pre_size"
stat -c %Y "$STORE" > "$RAW/pre_mtime"
date +%s > "$RAW/epoch"
"$BIN" shutdown > "$RAW/shutdown.out" 2>&1
echo $? > "$RAW/shutdown_rc"
stat -c %s "$STORE" > "$RAW/post_size"
stat -c %Y "$STORE" > "$RAW/post_mtime"
"$BIN" status > "$RAW/status.out" 2>&1
kill $DPID 2>/dev/null
""")
        helper.chmod(0o755)
        rc, _ = self.run_capture("freeze-helper", ["unshare", "-Urn", "bash", str(helper)],
                                 self.base_env(self.prod_home), timeout=900)
        if not (raw / "shutdown_rc").exists():
            self.fail("freeze", f"freeze helper produced no facts (rc={rc})")
        status_out = (raw / "status.out").read_text().lower()
        return {
            "pre": {
                "size": int((raw / "pre_size").read_text()),
                "mtime": int((raw / "pre_mtime").read_text()),
            },
            "post": {
                "size": int((raw / "post_size").read_text()),
                "mtime": int((raw / "post_mtime").read_text()),
                "shutdown_epoch": int((raw / "epoch").read_text()),
            },
            "shutdown_rc": int((raw / "shutdown_rc").read_text()),
            "shutdown_output": (raw / "shutdown.out").read_text(),
            "daemon_down": "not running" in status_out,
            "lock_free": ("lock: free" in status_out) or ("safe to start" in status_out),
        }

    def freeze_production(self) -> dict:
        store = self.prod_db_path()
        pre = {"size": store.stat().st_size, "mtime": store.stat().st_mtime}
        epoch = int(time.time())
        rc, out = self.daemon_ctl("shutdown", timeout=600)
        post_stat = store.stat()
        _, status_out = self.daemon_ctl("status", timeout=120)
        return {
            "pre": pre,
            "post": {"size": post_stat.st_size, "mtime": post_stat.st_mtime, "shutdown_epoch": epoch},
            "shutdown_rc": rc,
            "shutdown_output": out,
            "daemon_down": "not running" in status_out.lower(),
            "lock_free": ("lock: free" in status_out.lower()) or ("safe to start" in status_out.lower()),
        }

    def restart_old_daemon(self, why: str):
        """Abort path: bring the old daemon back on the untouched old
        store (production mode: host network; rehearsal: recorded only —
        the scratch namespace is gone and the scratch store is intact)."""
        self.ledger(f"ABORT path: restarting old daemon ({why}).")
        if self.mode == "production":
            env = self.base_env(self.prod_home)
            subprocess.Popen(
                [str(self.daemon_bin), "daemon"],
                env=env,
                stdout=open(self.run_home / "logs" / "abort-restart.log", "ab"),
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            for _ in range(60):
                _, out = self.daemon_ctl("status", timeout=30)
                if "healthy" in out.lower() or "running" in out.lower():
                    self.ledger("Old daemon back up.")
                    return
                time.sleep(2)
            self.ledger("WARNING: old daemon restart not confirmed healthy — escalate.")
        else:
            self.ledger("Rehearsal: scratch daemon left down; scratch store untouched on disk.")

    def stage_freeze(self):
        a = self.args
        guard = {
            "config.json": sha256_file(self.prod_config),
            "embedders.json": sha256_file(self.prod_embedders_path),
        }
        inputs = {"guard": guard, "db_path": str(self.prod_db_path())}
        if self.stage_skip_if_done("freeze", inputs):
            return
        self.stage_begin("freeze", inputs)
        self.check_memory_floor("freeze")
        store = self.prod_db_path()
        if self.mode == "rehearsal":
            facts = self.freeze_rehearsal()
        else:
            facts = self.freeze_production()
        validation = self.validate_shutdown(
            store, facts["pre"], facts["post"], facts["shutdown_rc"],
            facts["shutdown_output"], facts["daemon_down"], facts["lock_free"],
        )
        self.ledger(f"Shutdown validation: {json.dumps(validation)}")
        if validation["verdict"] != "PASS":
            self.restart_old_daemon("shutdown validation failed")
            self.fail("freeze", f"shutdown validation failed: {validation}")
        # Quiescent snapshot: file copy, hash-verified, never opened.
        snap_dir = self.run_home / "snapshot"
        snap_dir.mkdir(exist_ok=True)
        snap = snap_dir / store.name
        shutil.copy2(store, snap)
        sidecar = store.with_name(store.name + ".embedding")
        if sidecar.exists():
            shutil.copy2(sidecar, snap_dir / sidecar.name)
        snap_sha = sha256_file(snap)
        src_sha = sha256_file(store)
        if snap_sha != src_sha:
            self.restart_old_daemon("snapshot hash mismatch")
            self.fail("freeze", "snapshot copy hash != source hash")
        outputs = {
            "shutdown_validation": validation,
            "snapshot": str(snap),
            "snapshot_sha256": snap_sha,
            "snapshot_bytes": snap.stat().st_size,
        }
        self.stage_done("freeze", outputs)

    # -- capture -----------------------------------------------------------

    def capture_filter(self, exports: dict, doctor: dict) -> dict:
        """The class policy + coherence gates over the export variants
        (ported from the reference run's capture analysis, generalized):
        mig == nosup ∪ (arch − default); doctor total == fullest export;
        freshness sentinels removed pre-build; stub ledger; mentions
        census; class proportions vs anchors."""
        def nodes(g): return g.get("nodes", [])
        def links(g): return g.get("links", [])
        def nid(n): return n.get("id")
        ids = {k: {nid(n) for n in nodes(g)} for k, g in exports.items()}
        if ids["mig"] != (ids["nosup"] | (ids["arch"] - ids["default"])):
            self.fail("capture", "migration set != nosup ∪ (arch − default)")
        fullest = len(ids["arch"])
        doctor_total = sum(doctor.values())
        if doctor_total != fullest:
            self.fail("capture", f"doctor total {doctor_total} != fullest export {fullest}")
        mig = exports["mig"]
        sent = [n for n in nodes(mig) if n.get("memory_type") == "freshness_flag"]
        sent_ids = {nid(n) for n in sent}
        def lend(l):
            return (l.get("source_id") or l.get("source") or l.get("from"),
                    l.get("target_id") or l.get("target") or l.get("to"))
        kept = [n for n in nodes(mig) if nid(n) not in sent_ids]
        kept_links = [l for l in links(mig) if lend(l)[0] not in sent_ids and lend(l)[1] not in sent_ids]
        stubs = [n for n in kept
                 if n.get("memory_type") == "file" and (n.get("metadata") or {}).get("stub") is True]
        cen = [n for n in kept if (n.get("metadata") or {}).get("mentions")]
        census = {
            "nodes": len(cen),
            "entries": sum(len((n.get("metadata") or {}).get("mentions") or []) for n in cen),
        }
        per_ns = {}
        for n in kept:
            per_ns[n.get("namespace", "?")] = per_ns.get(n.get("namespace", "?"), 0) + 1
        link_types = {}
        for l in kept_links:
            t = l.get("type", "?")
            link_types[t] = link_types.get(t, 0) + 1
        proportions = {
            "included": len(ids["mig"]) / fullest,
            "retired": len(ids["arch"] - ids["nosup"]) / fullest,
            "archived": len(ids["arch"] - ids["default"]) / fullest,
        }
        anchors = self.manifest.get("capture_anchors")
        if anchors:
            for k, v in proportions.items():
                if abs(v - anchors[k]) > 0.01:
                    self.fail("capture", f"class proportion {k} diverged: {v:.4f} vs anchor {anchors[k]:.4f}")
        else:
            self.manifest["capture_anchors"] = proportions
            self.save_manifest()
        build_input = dict(mig)
        build_input["nodes"] = kept
        build_input["links"] = kept_links
        out_path = self.run_home / "capture" / "build-input.json"
        out_path.parent.mkdir(exist_ok=True)
        out_path.write_text(json.dumps(build_input))
        return {
            "build_input": str(out_path),
            "build_input_sha256": sha256_file(out_path),
            "nodes": len(kept),
            "links": len(kept_links),
            "per_namespace": per_ns,
            "link_types": link_types,
            "sentinels_removed": len(sent),
            "sentinel_links_touched": len(links(mig)) - len(kept_links),
            "stubs": [nid(s) for s in stubs],
            "stub_count": len(stubs),
            "mentions_census": census,
            "doctor_totals": doctor,
            "fullest_export_nodes": fullest,
            "proportions": proportions,
        }

    def stage_capture(self):
        snap = Path(self.manifest["stages"]["freeze"]["outputs"]["snapshot"])
        inputs = {"snapshot_sha256": sha256_file(snap)}
        if self.stage_skip_if_done("capture", inputs):
            return
        self.stage_begin("capture", inputs)
        work_dir = self.run_home / "capture" / "work"
        if work_dir.exists():
            shutil.rmtree(work_dir)
        work_dir.mkdir(parents=True)
        work_store = work_dir / snap.name
        shutil.copy2(snap, work_store)
        sidecar = snap.with_name(snap.name + ".embedding")
        if sidecar.exists():
            shutil.copy2(sidecar, work_dir / sidecar.name)
        cap_home = self.make_home("capture-home", self.prod_embedders(), db_path=work_store)
        variants = {
            "default": [],
            "nosup": ["--exclude-superseded"],
            "arch": ["--include-archived"],
            "mig": ["--exclude-superseded", "--include-archived"],
        }
        exports = {}
        exp_dir = self.run_home / "capture" / "exports"
        exp_dir.mkdir(exist_ok=True)
        # The fullest variant runs FIRST with --clear: a frozen store
        # whose last export is behind its mutations carries dirty
        # per-namespace freshness flags, and a plain export-graph
        # refuses on them. --clear is the product's flush path — the
        # export is taken and the flags are cleared on the disposable
        # working copy (the snapshot and the frozen store are never
        # opened, let alone mutated). The remaining variants then run
        # on the flushed copy. Flag state does not affect content: the
        # sentinel rows are removed by capture_filter either way.
        order = ["arch", "default", "nosup", "mig"]
        for name in order:
            flags = list(variants[name])
            if name == "arch":
                flags.append("--clear")
            out_p = exp_dir / f"export-{name}.json"
            rc, out = self.run_cli(
                f"capture-export-{name}", cap_home,
                ["export-graph", str(out_p)] + flags, timeout=1200,
            )
            if rc != 0 or not out_p.exists():
                self.fail("capture", f"export variant {name} failed rc={rc}")
            exports[name] = json.loads(out_p.read_text())
        rc, out = self.run_cli("capture-doctor", cap_home, ["doctor"], timeout=600)
        if rc != 0:
            self.fail("capture", f"doctor failed rc={rc}")
        doctor = {}
        for m in re.finditer(r"^\[(.+)\] (\d+) memories", out, re.M):
            doctor[m.group(1)] = int(m.group(2))
        if not doctor:
            self.fail("capture", "doctor output carried no namespace counts")
        outputs = self.capture_filter(exports, doctor)
        outputs["export_files"] = {k: str(exp_dir / f"export-{k}.json") for k in variants}
        self.stage_done("capture", outputs)

    # ------------------------------------------------------------------
    # Stage 2 · Build

    def stage_build(self):
        cap = self.manifest["stages"]["capture"]["outputs"]
        build_input = Path(cap["build_input"])
        inputs = {"build_input_sha256": cap["build_input_sha256"]}
        if self.stage_skip_if_done("build", inputs):
            return
        self.stage_begin("build", inputs)
        if sha256_file(build_input) != cap["build_input_sha256"]:
            self.fail("build", "frozen build input hash changed since capture")
        # Downtime projection (design §7): computed from the capture's
        # node count; refuse BEFORE the build if the projection cannot
        # finish inside the window with rollback-verification time.
        secs_per_node = self.args.secs_per_node or SECS_PER_NODE_DEFAULT
        namespaces = list(cap["per_namespace"].keys())
        projected = (
            cap["nodes"] * secs_per_node
            + 60 * len(namespaces) + 120   # normalize allowance
            + 60                            # replay allowance
            + 600                           # gates allowance
            + 300                           # flip + rollback-verification reserve
        )
        window_s = self.args.window_minutes * 60
        self.ledger(
            f"Downtime projection: {projected:.0f}s "
            f"({cap['nodes']} nodes × {secs_per_node}s + allowances) vs window {window_s}s."
        )
        if projected > window_s:
            self.fail("build", f"projected downtime {projected:.0f}s exceeds the {window_s}s window — refusing to start the build")
        self.check_memory_floor("build")
        pin_pair = self.manifest["qualification"]["pin_pair"]
        entries = self.embedders_with_target(pin_pair)
        build_home = self.make_home("build-home", entries)
        store_dir = self.run_home / "staging" / "store"
        staged_file = store_dir / "ladybug.store"
        # Pass-level resume: a build interrupted between passes (memory
        # floor, host restart) resumes at the next pass instead of
        # redoing a long ingest. Substeps are keyed to the frozen
        # build-input hash and the staged store's presence; a mismatch
        # discards them and rebuilds from a clean store dir.
        st = self.manifest["stages"]["build"]
        sub = st.get("substeps") or {}
        if sub.get("for_sha") != cap["build_input_sha256"] or not staged_file.exists():
            sub = {"for_sha": cap["build_input_sha256"]}
            if store_dir.exists():
                shutil.rmtree(store_dir)
            store_dir.mkdir(parents=True)
        st["substeps"] = sub
        self.save_manifest()

        def record_sub():
            st["substeps"] = sub
            self.save_manifest()

        if "ingest" in sub:
            ingest = sub["ingest"]
            self.ledger("Build pass ingest: already complete for this input — skipped (resume).")
        else:
            rc, ingest, _ = self.run_tool(
                "build-ingest", build_home,
                ["ingest", "--model", self.args.target_model, "--dims", str(self.args.target_dims),
                 "--export", str(build_input), "--store-dir", str(store_dir)],
                timeout=14400,
            )
            if rc != 0 or ingest is None:
                self.fail("build", f"ingest failed rc={rc}")
            problems = []
            if ingest["inserted"] != cap["nodes"]:
                problems.append(f"inserted {ingest['inserted']} != build-input nodes {cap['nodes']}")
            if ingest["stubs_ingested"] != cap["stub_count"]:
                problems.append(f"stubs {ingest['stubs_ingested']} != stub ledger {cap['stub_count']}")
            if ingest["skipped_embed_failed"]:
                problems.append(f"embed failures: {ingest['skipped_embed_failed'][:5]}")
            if problems:
                self.fail("build", "; ".join(problems))
            sub["ingest"] = ingest
            record_sub()
        # Normalize: the product CLI step, part of the ingest flow —
        # never a repair stage.
        cli_home = self.make_home("build-cli-home", entries, db_path=staged_file)
        normalize = dict(sub.get("normalize") or {})
        for ns in namespaces:
            if ns in normalize:
                continue
            rc, out = self.run_cli(f"build-normalize-{ns}", cli_home, ["normalize-metadata", ns], timeout=3600)
            if rc != 0:
                self.fail("build", f"normalize-metadata {ns} failed rc={rc}")
            m = re.search(r"Scanned (\d+) memories, updated (\d+)", out)
            if not m:
                self.fail("build", f"normalize-metadata {ns}: output not parseable")
            normalize[ns] = {"scanned": int(m.group(1)), "updated": int(m.group(2))}
            sub["normalize"] = normalize
            record_sub()
        self.check_memory_floor("build/replay")
        details_path = self.run_home / "staging" / "declreplay-details.json"
        rc, replay, _ = self.run_tool(
            "build-replay", build_home,
            ["replay", "--model", self.args.target_model, "--dims", str(self.args.target_dims),
             "--export", str(build_input), "--store-dir", str(store_dir),
             "--out", str(details_path)],
            timeout=3600,
        )
        if rc != 0 or replay is None:
            self.fail("build", f"declaration replay failed rc={rc}")
        if replay["unresolved_count"] != 0 or replay["create_errors_count"] != 0:
            self.fail("build", f"replay unresolved={replay['unresolved_count']} errors={replay['create_errors_count']}")
        outputs = {
            "ingest": ingest,
            "normalize": normalize,
            "normalize_updated_total": sum(v["updated"] for v in normalize.values()),
            "replay": replay,
            "staged_store": str(staged_file),
            "projected_downtime_s": round(projected),
        }
        self.stage_done("build", outputs)

    # ------------------------------------------------------------------
    # Stage 3 · Gate

    @staticmethod
    def link_key(l: dict):
        src = l.get("source_id") or l.get("source") or l.get("from")
        dst = l.get("target_id") or l.get("target") or l.get("to")
        return (src, dst, l.get("type"))

    def stage_gate(self):
        cap = self.manifest["stages"]["capture"]["outputs"]
        build = self.manifest["stages"]["build"]["outputs"]
        staged_file = Path(build["staged_store"])
        inputs = {"build_input_sha256": cap["build_input_sha256"], "staged_store": str(staged_file)}
        if self.stage_skip_if_done("gate", inputs):
            return
        self.stage_begin("gate", inputs)
        self.check_memory_floor("gate")
        pin_pair = self.manifest["qualification"]["pin_pair"]
        entries = self.embedders_with_target(pin_pair)
        gate_home = self.make_home("gate-home", entries)
        verdicts = {}
        # G-a · sidecar identity.
        sidecar_path = staged_file.with_name(staged_file.name + ".store-state.json")
        ga = {"sidecar": str(sidecar_path)}
        try:
            sidecar = json.loads(sidecar_path.read_text())
            def find_desc(o):
                if isinstance(o, dict):
                    if o.get("model") == self.args.target_model and o.get("dims") == self.args.target_dims:
                        return o
                    for v in o.values():
                        r = find_desc(v)
                        if r: return r
                if isinstance(o, list):
                    for v in o:
                        r = find_desc(v)
                        if r: return r
                return None
            desc = find_desc(sidecar)
            ga["pass"] = desc is not None and desc.get("provider", "fastembed") == "fastembed"
            ga["descriptor"] = desc
        except Exception as e:
            ga["pass"] = False
            ga["error"] = str(e)
        verdicts["G-a"] = ga
        # G-b · export-diff: two independent exports agree; diff vs the
        # frozen capture.
        proc_out = self.run_home / "staging" / "export-proc.json"
        rc, proc_exp, _ = self.run_tool(
            "gate-export-proc", gate_home,
            ["export", "--model", self.args.target_model, "--dims", str(self.args.target_dims),
             "--store-file", str(staged_file), "--out", str(proc_out)],
            timeout=3600,
        )
        if rc != 0 or proc_exp is None:
            self.fail("gate", f"in-process verify-export failed rc={rc}")
        cli_home = self.make_home("gate-cli-home", entries, db_path=staged_file)
        cli_out = self.run_home / "staging" / "export-cli.json"
        rc, out = self.run_cli(
            "gate-export-cli", cli_home,
            ["export-graph", str(cli_out), "--include-archived", "--clear"], timeout=3600,
        )
        if rc != 0 or not cli_out.exists():
            self.fail("gate", f"CLI export failed rc={rc}")
        frozen = json.loads(Path(cap["build_input"]).read_text())
        def sets(g):
            return (
                {n["id"] for n in g.get("nodes", [])},
                {self.link_key(l) for l in g.get("links", [])},
                {n.get("namespace", "?") for n in g.get("nodes", [])},
            )
        def per_ns(g):
            d = {}
            for n in g.get("nodes", []):
                d[n.get("namespace", "?")] = d.get(n.get("namespace", "?"), 0) + 1
            return d
        in_n, in_l, _ = sets(frozen)
        proc = json.loads(proc_out.read_text())
        cli = json.loads(cli_out.read_text())
        proc_n, proc_l, _ = sets(proc)
        cli_n, cli_l, _ = sets(cli)
        stub_ids = set(cap["stubs"])
        def diff(name, got_n, got_l):
            missing_links = in_l - got_l
            extras = got_l - in_l
            bad_extras = [e for e in extras if not (e[2] == "RELATES_TO" and e[1] in stub_ids)]
            return {
                "nodes_identical": got_n == in_n,
                "links_missing": len(missing_links),
                "extras": sorted([list(e) for e in extras]),
                "extras_all_accounted": len(bad_extras) == 0,
            }
        gb_proc = diff("proc", proc_n, proc_l)
        gb_cli = diff("cli", cli_n, cli_l)
        gb = {
            "exports_agree": proc_n == cli_n and proc_l == cli_l,
            "proc": gb_proc,
            "cli": gb_cli,
        }
        gb["pass"] = (
            gb["exports_agree"]
            and gb_proc["nodes_identical"] and gb_cli["nodes_identical"]
            and per_ns(proc) == cap["per_namespace"] and per_ns(cli) == cap["per_namespace"]
            and gb_proc["links_missing"] == 0 and gb_cli["links_missing"] == 0
            and gb_proc["extras_all_accounted"] and gb_cli["extras_all_accounted"]
        )
        verdicts["G-b"] = gb
        # G-c · metadata census: the staged store's census reconciles to
        # the capture census with every delta attributed to normalize.
        rc, census, _ = self.run_tool(
            "gate-census", gate_home,
            ["census", "--model", self.args.target_model, "--dims", str(self.args.target_dims),
             "--store-file", str(staged_file)],
            timeout=1800,
        )
        if rc != 0 or census is None:
            self.fail("gate", f"census failed rc={rc}")
        cap_census = cap["mentions_census"]
        delta_nodes = census["mentions_nodes"] - cap_census["nodes"]
        delta_entries = census["mentions_entries"] - cap_census["entries"]
        upd = build["normalize_updated_total"]
        verdicts["G-c"] = {
            "capture_census": cap_census,
            "staged_census": {"nodes": census["mentions_nodes"], "entries": census["mentions_entries"]},
            "delta_nodes": delta_nodes,
            "delta_entries": delta_entries,
            "normalize_updated_total": upd,
            "pass": delta_nodes == delta_entries == upd,
        }
        # G-d · daemon-served smoke with one recorded add.
        add_ns = min(cap["per_namespace"], key=lambda k: cap["per_namespace"][k])
        add_content = (
            f"Model-switch gate add ({self.run_home.name}): staged store served by the "
            f"product daemon; this artefact is the recorded gate add and is excluded "
            f"from equality accounting by id."
        )
        rc, smoke, _ = self.run_tool(
            "gate-smoke", gate_home,
            ["smoke", "--model", self.args.target_model, "--dims", str(self.args.target_dims),
             "--store-file", str(staged_file),
             "--add-namespace", add_ns, "--add-content", add_content,
             "--query", "embedding model switch migration",
             "--query-namespace", "global"],
            timeout=1800,
        )
        if rc != 0 or smoke is None:
            self.fail("gate", f"G-d smoke failed rc={rc}")
        verdicts["G-d"] = {
            "namespaces": smoke["namespaces"],
            "counts": smoke["counts"],
            "search_sane": smoke["search_sane"],
            "added_id": smoke["added_id"],
            "shutdown": smoke["shutdown"],
            "pass": (
                smoke["namespaces"] == sorted(cap["per_namespace"].keys())
                and smoke["counts"] == cap["per_namespace"]
                and smoke["search_sane"]
                and smoke["added_id"] is not None
            ),
        }
        outputs = {"verdicts": verdicts, "gate_add_id": verdicts["G-d"]["added_id"]}
        all_pass = all(v.get("pass") for v in verdicts.values())
        self.stage_done("gate", outputs, verdict="PASS" if all_pass else "FAIL")
        if not all_pass:
            self.restart_old_daemon("a Stage 3 gate failed")
            self.fail("gate", f"gate verdicts: {json.dumps({k: v.get('pass') for k, v in verdicts.items()})}")

    # ------------------------------------------------------------------
    # Stage 4 · Flip

    def flip_config_edits(self, staged_file: Path) -> dict:
        """Copies-aside first (the rollback configs), then the config-only
        flip. Returns the pre/post hashes and the new store path."""
        aside = self.run_home / "config-aside"
        aside.mkdir(exist_ok=True)
        for f in (self.prod_config, self.prod_embedders_path):
            shutil.copy2(f, aside / f.name)
        aside_hashes = {f.name: sha256_file(aside / f.name) for f in (self.prod_config, self.prod_embedders_path)}
        slug = self.args.store_slug or re.sub(r"[^a-z0-9]+", "", self.args.target_model.lower())
        current_store = self.prod_db_path()
        new_store = current_store.parent / f"ladybug-{slug}.db"
        if new_store.resolve() == current_store.resolve():
            # NEVER overwrite the serving store file: it is the rollback
            # store. An identity switch (or any slug colliding with the
            # current filename) places the staged store under a distinct
            # name instead. (Found by rehearsal (a): slug "arctic" ==
            # the current ladybug-arctic.db, and the first flip attempt
            # overwrote the scratch old store; rollback restored the
            # configs but could not un-overwrite the file.)
            new_store = current_store.parent / f"ladybug-{slug}-switched.db"
        for src in (staged_file,
                    staged_file.with_name(staged_file.name + ".store-state.json")):
            if src.exists():
                dst = new_store if src == staged_file else new_store.with_name(new_store.name + ".store-state.json")
                shutil.copy2(src, dst)
        tantivy = staged_file.with_name(staged_file.name + ".tantivy")
        if tantivy.exists():
            shutil.copytree(tantivy, new_store.with_name(new_store.name + ".tantivy"), dirs_exist_ok=True)
        cfg = json.loads(self.prod_config.read_text())
        cfg["db_path"] = str(new_store)
        self.prod_config.write_text(json.dumps(cfg, indent=2) + "\n")
        pin_pair = self.manifest["qualification"]["pin_pair"]
        self.prod_embedders_path.write_text(json.dumps(self.embedders_with_target(pin_pair), indent=2) + "\n")
        return {
            "aside_hashes": aside_hashes,
            "new_store": str(new_store),
            "config.json_sha256": sha256_file(self.prod_config),
            "embedders.json_sha256": sha256_file(self.prod_embedders_path),
        }

    def live_smoke(self) -> dict:
        """Post-flip live-path smoke. Production: CLI surfaces on the
        host network against the real daemon (started by the caller).
        Rehearsal: a netns helper starts the scratch daemon on the
        flipped config and runs the same surfaces inside the namespace."""
        gate_add = self.manifest["stages"]["gate"]["outputs"]["gate_add_id"]
        cap = self.manifest["stages"]["capture"]["outputs"]
        if self.mode == "production":
            rc1, ns_out = self.daemon_ctl("namespaces", timeout=300)
            rc2, doc_out = self.daemon_ctl("doctor", timeout=300)
            doctor = {}
            for m in re.finditer(r"^\[(.+)\] (\d+) memories", doc_out, re.M):
                doctor[m.group(1)] = int(m.group(2))
            return {
                "namespaces_rc": rc1,
                "doctor": doctor,
                "raw_namespaces_head": ns_out[:300],
            }
        # rehearsal: helper script inside one namespace
        helper = self.run_home / "scratch" / "flip-smoke-helper.sh"
        result = self.run_home / "scratch" / "flip-smoke.json"
        helper.write_text(f"""#!/usr/bin/env bash
set -u
ip link set lo up 2>/dev/null
export HOME="{self.prod_home}"
export NEUROSTRATA_TOKEN_DIR="{self.prod_home}/.config/neurostrata"
export ORT_DISABLE_TELEMETRY=1 HF_HUB_OFFLINE=1 TMPDIR=/var/tmp
BIN="{self.daemon_bin}"
"$BIN" daemon > "{self.run_home}/logs/flip-daemon.log" 2>&1 &
DPID=$!
for i in $(seq 1 120); do
  python3 -c "import socket; socket.create_connection(('127.0.0.1', 34343), 1).close()" 2>/dev/null && break
  sleep 1
done
NS=""
for i in $(seq 1 90); do
  NS=$("$BIN" namespaces 2>&1)
  case "$NS" in *"did not answer"*) sleep 2 ;; *) break ;; esac
done
DOC=$("$BIN" doctor 2>&1)
python3 - "{result}" "$NS" "$DOC" <<'PYEOF'
import json, re, sys
doc = {{}}
for m in re.finditer(r"^\\[(.+)\\] (\\d+) memories", sys.argv[3], re.M):
    doc[m.group(1)] = int(m.group(2))
json.dump({{"namespaces_out": sys.argv[2][:500], "doctor": doc}}, open(sys.argv[1], "w"), indent=2)
PYEOF
"$BIN" shutdown > "{self.run_home}/logs/flip-shutdown.log" 2>&1
kill $DPID 2>/dev/null
""")
        helper.chmod(0o755)
        rc, _ = self.run_capture("flip-smoke-helper", ["unshare", "-Urn", "bash", str(helper)],
                                 self.base_env(self.prod_home), timeout=900)
        if not result.exists():
            return {"error": f"flip smoke helper produced no result (rc={rc})"}
        return json.loads(result.read_text())

    def rollback_flip(self, flip_outputs: dict, why: str):
        self.ledger(f"ROLLBACK ({why}): restoring copies-aside configs; old store untouched.")
        aside = self.run_home / "config-aside"
        for name in ("config.json", "embedders.json"):
            shutil.copy2(aside / name, self.prod_config_dir / name)
        flip_st = self.manifest["stages"]["flip"]
        flip_st["rolled_back"] = True
        # The recorded edits no longer describe the on-disk configs
        # (they were just restored); a resume must redo the edits, not
        # reuse the stale outputs.
        flip_st.pop("outputs", None)
        self.save_manifest()
        if self.mode == "production":
            self.restart_old_daemon("post-rollback restart on the restored config")

    def stage_flip(self):
        gate = self.manifest["stages"]["gate"]["outputs"]
        build = self.manifest["stages"]["build"]["outputs"]
        cap = self.manifest["stages"]["capture"]["outputs"]
        staged_file = Path(build["staged_store"])
        # Resume discipline: establish which side of the flip the
        # configs are on before doing anything.
        current_db = str(self.prod_db_path())
        st = self.manifest["stages"].get("flip", {})
        if st.get("status") == "complete":
            self.ledger("Stage flip: already complete — skipped (resume).")
            return
        if st.get("status") == "in_progress" and st.get("outputs", {}).get("new_store") == current_db:
            self.ledger("Stage flip found half-done with configs already flipped; verifying by live smoke instead of re-flipping.")
        inputs = {"staged_store": str(staged_file), "gate_add_id": gate["gate_add_id"]}
        self.stage_begin("flip", inputs)
        if self.args.flip_tap and not st.get("tap_approved"):
            self.manifest["stages"]["flip"]["awaiting_tap"] = True
            self.save_manifest()
            self.ledger("Stage flip: PARKED at the flip gate (--flip-tap). All four gates PASS. "
                        "Re-run with `stage flip --tap-approved` to proceed.")
            raise SystemExit(10)
        recorded = st.get("outputs") or {}
        edits_in_place = (
            bool(recorded.get("new_store"))
            and not st.get("rolled_back")
            and recorded.get("new_store") == current_db
            and recorded.get("config.json_sha256") == sha256_file(self.prod_config)
            and recorded.get("embedders.json_sha256") == sha256_file(self.prod_embedders_path)
        )
        if edits_in_place:
            # A previous attempt performed the config edits and they are
            # VERIFIED still in place on disk (db_path + both config
            # hashes match the record, and no rollback intervened);
            # never re-edit (a second copies-aside would capture the
            # FLIPPED configs and destroy the rollback set).
            flip_outputs = recorded
            self.ledger("Stage flip: recorded config edits verified in place — reusing them.")
        else:
            flip_outputs = self.flip_config_edits(staged_file)
            self.manifest["stages"]["flip"]["rolled_back"] = False
        self.manifest["stages"]["flip"]["outputs"] = flip_outputs
        self.save_manifest()
        if self.mode == "production":
            env = self.base_env(self.prod_home)
            subprocess.Popen(
                [str(self.daemon_bin), "daemon"],
                env=env,
                stdout=open(self.run_home / "logs" / "flip-daemon.log", "ab"),
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            time.sleep(5)
        smoke = self.live_smoke()
        self.ledger(f"Live smoke: {json.dumps(smoke)[:500]}")
        # The expected doctor counts are MEASURED from the staged
        # artefact, not derived from the capture counts: doctor counts
        # raw rows, including freshness-flag sentinels — and the G-d
        # smoke's own daemon created one in the add namespace when it
        # recorded the gate add (rehearsal (a): doctor mcp-verify-test
        # 5 = 3 build + 1 gate add + 1 sentinel, against a derived
        # expectation of 4; the artefact was right, the derivation was
        # wrong). A fresh export of the staged store counts rows the
        # same way doctor does.
        pin_pair = self.manifest["qualification"]["pin_pair"]
        flip_home = self.make_home("flip-home", self.embedders_with_target(pin_pair))
        exp_out = self.run_home / "staging" / "flip-expect-export.json"
        rc, exp, _ = self.run_tool(
            "flip-expect-export", flip_home,
            ["export", "--model", self.args.target_model, "--dims", str(self.args.target_dims),
             "--store-file", str(staged_file), "--out", str(exp_out)],
            timeout=1200,
        )
        if rc != 0 or exp is None:
            self.rollback_flip(flip_outputs, "could not measure the staged store for the smoke expectation")
            self.fail("flip", f"staged-store export for smoke expectation failed rc={rc}")
        expected = dict(exp["per_namespace"])
        doctor = smoke.get("doctor", {})
        ok = doctor == expected
        flip_outputs["live_smoke"] = smoke
        flip_outputs["doctor_expected"] = expected
        if not ok:
            self.rollback_flip(flip_outputs, "live-path smoke failed")
            self.stage_done("flip", flip_outputs, verdict="FAIL-ROLLED-BACK")
            self.fail("flip", f"live smoke doctor {doctor} != expected {expected}; rolled back")
        self.stage_done("flip", flip_outputs)

    # ------------------------------------------------------------------
    # Stage 5 · Observe

    def stage_observe(self):
        flip = self.manifest["stages"]["flip"]["outputs"]
        inputs = {"new_store": flip["new_store"]}
        if self.stage_skip_if_done("observe", inputs):
            return
        self.stage_begin("observe", inputs)
        opened = now_iso()
        outputs = {
            "observation_opens": opened,
            "checkpoint_due": "flip + 24h",
            "closing_export_due": "flip + 72h",
            "note": "Run `observe-checkpoint` at +24h and `observe-close` at +72h "
                    "(scheduled jobs in production; immediate in rehearsal).",
        }
        if self.mode == "rehearsal":
            chk = self.observe_checkpoint()
            outputs["rehearsal_checkpoint"] = chk
        self.stage_done("observe", outputs)

    def observe_checkpoint(self) -> dict:
        cap = self.manifest["stages"]["capture"]["outputs"]
        flip = self.manifest["stages"]["flip"]["outputs"]
        result = {"at": now_iso(), "mode": self.mode}
        if self.mode == "rehearsal":
            smoke = self.live_smoke()
            result["doctor"] = smoke.get("doctor")
            result["namespaces_out"] = smoke.get("namespaces_out", "")[:200]
        else:
            rc, out = self.daemon_ctl("status", timeout=120)
            result["status_head"] = out[:300]
            rc, doc = self.daemon_ctl("doctor", timeout=300)
            doctor = {}
            for m in re.finditer(r"^\[(.+)\] (\d+) memories", doc, re.M):
                doctor[m.group(1)] = int(m.group(2))
            result["doctor"] = doctor
        result["flip_baseline"] = cap["per_namespace"]
        result["new_store"] = flip["new_store"]
        self.ledger(f"Observation checkpoint: {json.dumps(result)[:500]}")
        return result

    def observe_close(self) -> dict:
        """Closing export: a file copy of the new store, exported with
        the tool — the rollback-decision record. The live store is
        copied, never opened."""
        flip = self.manifest["stages"]["flip"]["outputs"]
        new_store = Path(flip["new_store"])
        close_dir = self.run_home / "closing"
        close_dir.mkdir(exist_ok=True)
        copy_file = close_dir / new_store.name
        shutil.copy2(new_store, copy_file)
        sidecar = new_store.with_name(new_store.name + ".store-state.json")
        if sidecar.exists():
            shutil.copy2(sidecar, close_dir / sidecar.name)
        pin_pair = self.manifest["qualification"]["pin_pair"]
        entries = self.embedders_with_target(pin_pair)
        home = self.make_home("closing-home", entries)
        out_p = close_dir / "closing-export.json"
        rc, exp, _ = self.run_tool(
            "observe-close-export", home,
            ["export", "--model", self.args.target_model, "--dims", str(self.args.target_dims),
             "--store-file", str(copy_file), "--out", str(out_p)],
            timeout=3600,
        )
        if rc != 0 or exp is None:
            self.fail("observe-close", f"closing export failed rc={rc}")
        result = {"export": exp, "store_copy_sha256": sha256_file(copy_file), "at": now_iso()}
        self.manifest["observation_close"] = result
        self.save_manifest()
        self.ledger(f"Observation closed: {json.dumps(result)[:400]}")
        return result

    # ------------------------------------------------------------------
    # Orchestration

    def cmd_run(self):
        self.require_approval()
        if self.manifest["stages"].get("flip", {}).get("status") == "complete":
            raise SystemExit(
                "this run has already flipped; a switch run is single-use — "
                "start a fresh run home for another switch"
            )
        self.preflight()
        try:
            self.stage_freeze()
            self.stage_capture()
            self.stage_build()
            self.stage_gate()
            self.stage_flip()
            self.stage_observe()
        except SystemExit:
            raise
        except Exception as e:
            self.ledger(f"Run aborted with unexpected error: {e!r}")
            raise

    def cmd_stage(self):
        name = self.args.stage_name
        if name == "flip" and self.args.tap_approved:
            self.manifest["stages"].setdefault("flip", {})["tap_approved"] = True
            self.save_manifest()
        fn = {
            "freeze": self.stage_freeze,
            "capture": self.stage_capture,
            "build": self.stage_build,
            "gate": self.stage_gate,
            "flip": self.stage_flip,
            "observe": self.stage_observe,
        }[name]
        fn()

    def cmd_status(self):
        print(json.dumps(self.manifest, indent=2, sort_keys=True))


def main():
    p = argparse.ArgumentParser(description="Model-switch pipeline runner")
    p.add_argument("--mode", choices=["production", "rehearsal"], required=True)
    p.add_argument("--run-home", required=True)
    p.add_argument("--tool-bin")
    p.add_argument("--daemon-bin")
    p.add_argument("--ort-lib-dir")
    p.add_argument("--prod-home", help="rehearsal mode: the scratch production home")
    p.add_argument("--cache-source", help="fastembed cache dir copied into scratch homes")
    p.add_argument("--target-model", required=True)
    p.add_argument("--target-dims", type=int, required=True)
    p.add_argument("--declared-dims", type=int, required=True)
    p.add_argument("--target-context", type=int, required=True)
    p.add_argument("--corpus-export")
    p.add_argument("--window-minutes", type=int, default=180)
    p.add_argument("--secs-per-node", type=float, default=None)
    p.add_argument("--flip-tap", action="store_true",
                   help="park at the flip gate for a human tap (supported configuration)")
    p.add_argument("--wrapper-sha256", help="expected sha256 of the daemon bin path (F-1 wrapper)")
    p.add_argument("--lbug-version", default="0.23.0")
    p.add_argument("--store-slug", help="staged store name: ladybug-<slug>.db")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("qualify")
    ap = sub.add_parser("approve")
    ap.add_argument("--by", dest="approve_by", required=True)
    ap.add_argument("--note", dest="approve_note")
    sub.add_parser("run")
    st = sub.add_parser("stage")
    st.add_argument("stage_name", choices=["freeze", "capture", "build", "gate", "flip", "observe"])
    st.add_argument("--tap-approved", action="store_true")
    sub.add_parser("observe-checkpoint")
    sub.add_parser("observe-close")
    sub.add_parser("status")
    args = p.parse_args()
    r = Runner(args)
    if args.cmd == "qualify":
        r.cmd_qualify()
    elif args.cmd == "approve":
        r.cmd_approve()
    elif args.cmd == "run":
        r.cmd_run()
    elif args.cmd == "stage":
        r.cmd_stage()
    elif args.cmd == "observe-checkpoint":
        print(json.dumps(r.observe_checkpoint(), indent=2))
    elif args.cmd == "observe-close":
        print(json.dumps(r.observe_close(), indent=2))
    elif args.cmd == "status":
        r.cmd_status()


if __name__ == "__main__":
    main()
