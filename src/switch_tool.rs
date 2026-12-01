//! Model-switch tool operations (`neurostrata-switch`).
//!
//! The stage operations behind the model-switch pipeline (design:
//! `2026-11-30-neurostrata-model-switch-design.html`). Each operation is a
//! real subcommand of the `neurostrata-switch` binary and speaks the
//! design's narrow stage interface: an export goes in, a store comes out,
//! and gates read JSON results. Every operation prints exactly one JSON
//! result object on stdout and exits non-zero on failure.
//!
//! Provenance: `ingest` and `replay` carry the Part B Phase 0 harness
//! passes (`part0_probe_b_build` with the C2 provenance fix, and
//! `part0_declreplay`) faithfully, converted from test-only harness modes
//! into maintained subcommands. `relink_edges` is deliberately NOT carried
//! in any form: on this store class it deletes mention-detector edges and
//! `metadata.mentions` (upstream #487), and the design bans it outright.
//!
//! Safety contract shared by every operation: the process runs under a
//! scratch `HOME` supplied by the operator (`--home` must equal the
//! process HOME), all store paths are operator-supplied, and nothing here
//! knows where the production store lives.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{Context, Result};
use clap::{Args, Subcommand};
use fastembed::TextEmbedding;
use sha2::{Digest, Sha256};

use crate::config::Config;
use crate::daemon;
use crate::embed;
use crate::store::LadybugStore;
use crate::traits::{Embedder, VectorStore};

#[derive(Subcommand, Debug)]
pub enum SwitchCommands {
    /// Stage 0 spike: loadability, declared-vs-actual dims, cosine sanity,
    /// pin-pair capture, and (with --corpus-export) the context-vs-corpus
    /// token distribution for the candidate.
    Spike(SpikeArgs),
    /// Stage 2 pass 1: ingest a frozen capture export into a staged store
    /// (C2 provenance rule; mentioners re-upserted after the main loop).
    Ingest(IngestArgs),
    /// Stage 2 pass 3: stored-declaration replay — restore
    /// `metadata.mentions` verbatim from the frozen export and materialize
    /// one edge per declaration through the store layer.
    Replay(ReplayArgs),
    /// Fullest export (retired + archived included) of an existing store,
    /// written to --out. The daemon-free cross-check surface for gates.
    Export(ExportArgs),
    /// `metadata.mentions` census of an existing store.
    Census(StoreArgs),
    /// Create a one-memory probe store (storage-version pre-flight: the
    /// runner probes this store with the serving binary).
    ProbeStore(ProbeStoreArgs),
    /// Stage 3 G-d / Stage 4 smoke: serve a store with the product daemon
    /// on an ephemeral port, run an MCP search round-trip, and perform one
    /// recorded add whose id the result carries.
    Smoke(SmokeArgs),
}

#[derive(Args, Debug)]
pub struct CommonArgs {
    /// Scratch HOME the process must be running under (asserted).
    #[arg(long)]
    pub home: PathBuf,
    /// Target embedding model name (configured model of the scratch HOME).
    #[arg(long)]
    pub model: String,
    /// Configured embedding dimensions for the target model.
    #[arg(long)]
    pub dims: usize,
    /// Optional embedders.json to materialize into the scratch HOME's
    /// config directory before resolving the configured model.
    #[arg(long)]
    pub embedders_json: Option<PathBuf>,
}

#[derive(Args, Debug)]
pub struct SpikeArgs {
    #[command(flatten)]
    pub common: CommonArgs,
    /// The model's declared output dimension (model card / registry).
    /// Compared against the actual output width — the leaf-ir check.
    #[arg(long)]
    pub declared_dims: usize,
    /// Candidate context length in tokens; required with --corpus-export.
    #[arg(long)]
    pub context: Option<usize>,
    /// Corpus export JSON whose node contents are token-counted with the
    /// candidate's own tokenizer (the Part 0 Task 0e method).
    #[arg(long)]
    pub corpus_export: Option<PathBuf>,
}

#[derive(Args, Debug)]
pub struct IngestArgs {
    #[command(flatten)]
    pub common: CommonArgs,
    /// Frozen capture export (the build input).
    #[arg(long)]
    pub export: PathBuf,
    /// Directory the staged store is built in (`ladybug.store` inside).
    #[arg(long)]
    pub store_dir: PathBuf,
}

#[derive(Args, Debug)]
pub struct ReplayArgs {
    #[command(flatten)]
    pub common: CommonArgs,
    /// The same frozen capture export the ingest read.
    #[arg(long)]
    pub export: PathBuf,
    /// Directory holding the staged store from the ingest pass.
    #[arg(long)]
    pub store_dir: PathBuf,
    /// Where the full replay details JSON (censuses, per-edge record) goes.
    #[arg(long)]
    pub out: PathBuf,
}

#[derive(Args, Debug)]
pub struct ExportArgs {
    #[command(flatten)]
    pub common: CommonArgs,
    /// Existing store file to export.
    #[arg(long)]
    pub store_file: PathBuf,
    /// Output path for the export JSON.
    #[arg(long)]
    pub out: PathBuf,
}

#[derive(Args, Debug)]
pub struct StoreArgs {
    #[command(flatten)]
    pub common: CommonArgs,
    /// Existing store file.
    #[arg(long)]
    pub store_file: PathBuf,
}

#[derive(Args, Debug)]
pub struct ProbeStoreArgs {
    #[command(flatten)]
    pub common: CommonArgs,
    /// Store file to create.
    #[arg(long)]
    pub store_file: PathBuf,
}

#[derive(Args, Debug)]
pub struct SmokeArgs {
    #[command(flatten)]
    pub common: CommonArgs,
    /// Existing store file to serve.
    #[arg(long)]
    pub store_file: PathBuf,
    /// Namespace the recorded add lands in.
    #[arg(long)]
    pub add_namespace: String,
    /// Content of the recorded add.
    #[arg(long)]
    pub add_content: String,
    /// Search query for the round-trip.
    #[arg(long)]
    pub query: String,
    /// Namespace the search runs against.
    #[arg(long, default_value = "global")]
    pub query_namespace: String,
}

// ---------------------------------------------------------------------------
// Shared construction (adapted from the harness's `build_arm` pre-flight).

fn build_switch_embedder(
    common: &CommonArgs,
    pin_pair: Option<(&str, &str)>,
) -> Result<Arc<dyn Embedder>> {
    let home = dirs::home_dir().context("home directory resolvable")?;
    anyhow::ensure!(
        home == common.home,
        "process HOME {} must equal --home {}",
        home.display(),
        common.home.display()
    );

    if let Some(src) = &common.embedders_json {
        let config_dir = home.join(".config").join("neurostrata");
        std::fs::create_dir_all(&config_dir).context("create scratch config dir")?;
        std::fs::copy(src, config_dir.join("embedders.json")).context("copy embedders.json")?;
    }

    // The product's pin gate fails closed on a local entry without a
    // pinned SHA-256. When the caller supplies the pin pair (the spike
    // computes it from the cache set before any load), record it into
    // the scratch HOME's embedders.json first — the product's own
    // adoption flow (compute pin over the artifact set, record it, then
    // load). Scratch config only; nothing outside --home is written.
    if let Some((model_sha256, artifact_pin)) = pin_pair {
        let embedders_path = home.join(".config/neurostrata/embedders.json");
        let text = std::fs::read_to_string(&embedders_path)
            .context("embedders.json must exist to record the pin pair")?;
        let mut entries: Vec<serde_json::Value> =
            serde_json::from_str(&text).context("embedders.json parses")?;
        let entry = entries
            .iter_mut()
            .find(|e| e.get("model_name").and_then(|v| v.as_str()) == Some(common.model.as_str()))
            .context("target entry present in embedders.json")?;
        entry["model_sha256"] = serde_json::json!(model_sha256);
        entry["artifact_pin"] = serde_json::json!(artifact_pin);
        std::fs::write(
            &embedders_path,
            serde_json::to_string_pretty(&entries).context("serialize embedders.json")?,
        )
        .context("write embedders.json with pin pair")?;
    }

    if std::env::var_os("NEUROSTRATA_SWITCH_UD_DIR").is_some() {
        let ud_dir = PathBuf::from(std::env::var("NEUROSTRATA_SWITCH_UD_DIR").unwrap());
        for f in [
            "model_quantized.onnx",
            "model_quantized.onnx_data",
            "tokenizer.json",
            "config.json",
            "special_tokens_map.json",
            "tokenizer_config.json",
        ] {
            anyhow::ensure!(
                ud_dir.join(f).is_file(),
                "pre-flight: UD file {f} missing under {}",
                ud_dir.display()
            );
        }
    } else {
        let primary_cache = home.join(".cache/neuro/models/fastembed");
        anyhow::ensure!(
            primary_cache.is_dir()
                && std::fs::read_dir(&primary_cache)
                    .map(|mut i| i.next().is_some())
                    .unwrap_or(false),
            "pre-seeded fastembed cache missing or empty under scratch home: {}",
            primary_cache.display()
        );
    }

    let config_dir = home.join(".config").join("neurostrata");
    let configured = embed::configured_model_in(&config_dir).context("configured model resolves")?;
    anyhow::ensure!(
        configured.model_name == common.model,
        "pre-flight: configured model {} must be the target model {}",
        configured.model_name,
        common.model
    );

    let embedders_path = config_dir.join("embedders.json");
    let embedders_text =
        std::fs::read_to_string(&embedders_path).context("materialized embedders.json exists")?;
    let entries: Vec<serde_json::Value> =
        serde_json::from_str(&embedders_text).context("embedders.json parses")?;
    anyhow::ensure!(
        entries
            .first()
            .and_then(|e| e.get("model_name"))
            .and_then(|v| v.as_str())
            == Some(common.model.as_str()),
        "pre-flight: materialized embedders.json must name the target model first"
    );

    let embedder: Arc<dyn Embedder> = embed::build_embedder().context("build embedder")?;
    anyhow::ensure!(
        embedder.embedder_id() == common.model,
        "pre-flight: embedder identity the store will record"
    );
    anyhow::ensure!(
        embedder.dimensions() == common.dims,
        "pre-flight: embedder dimensions {} != --dims {}",
        embedder.dimensions(),
        common.dims
    );
    let descriptor = embedder.embedding_descriptor();
    anyhow::ensure!(
        descriptor.provider == "fastembed"
            && descriptor.model == common.model
            && descriptor.dims == common.dims,
        "pre-flight: serving descriptor mismatch"
    );
    Ok(embedder)
}

fn open_store(path: &Path, embedder: &Arc<dyn Embedder>) -> Result<Arc<dyn VectorStore>> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).context("store parent dir")?;
    }
    let store = LadybugStore::new(path.to_path_buf(), embedder.dimensions())
        .context("open store")?
        .with_serving_descriptor(Some(embedder.embedding_descriptor()));
    Ok(Arc::new(store))
}

fn open_concrete(path: &Path, embedder: &Arc<dyn Embedder>) -> Result<LadybugStore> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).context("store parent dir")?;
    }
    Ok(LadybugStore::new(path.to_path_buf(), embedder.dimensions())
        .context("open store")?
        .with_serving_descriptor(Some(embedder.embedding_descriptor())))
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    digest.iter().map(|b| format!("{b:02x}")).collect()
}

fn sha256_hex_of_file(path: &Path) -> Result<String> {
    let bytes = std::fs::read(path).with_context(|| format!("read {}", path.display()))?;
    Ok(sha256_hex(&bytes))
}

fn vmrss_mib() -> u64 {
    let status = std::fs::read_to_string("/proc/self/status").unwrap_or_default();
    for line in status.lines() {
        if let Some(rest) = line.strip_prefix("VmRSS:") {
            if let Ok(kb) = rest.trim().trim_end_matches("kB").trim().parse::<u64>() {
                return kb / 1024;
            }
        }
    }
    0
}

// ---------------------------------------------------------------------------
// Pin capture (design §3 Stage 0): the pin pair, in full, from the cache
// set. `model_sha256` is the hash of the exact file fastembed loads,
// located through fastembed's own registry entry — the same discipline as
// embed.rs `verify_model_checksum`. `artifact_pin` is the historical
// embed-layer algorithm (recovered from the fork's git history, where the
// since-removed enforcement lived): sha256 over the sorted listing of
// per-file digests for the whole snapshot artifact set.

fn resolve_snapshot_dir(model_dir: &Path) -> Result<PathBuf> {
    let snapshots_dir = model_dir.join("snapshots");
    if let Ok(rev) = std::fs::read_to_string(model_dir.join("refs").join("main")) {
        let named = snapshots_dir.join(rev.trim());
        if named.is_dir() {
            return Ok(named);
        }
    }
    let mut snapshots: Vec<PathBuf> = std::fs::read_dir(&snapshots_dir)
        .with_context(|| format!("read {}", snapshots_dir.display()))?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.is_dir())
        .collect();
    snapshots.sort();
    anyhow::ensure!(
        snapshots.len() == 1,
        "snapshot selection ambiguous under {} ({} snapshots, no usable refs/main)",
        model_dir.display(),
        snapshots.len()
    );
    Ok(snapshots.pop().unwrap())
}

fn collect_artifact_files(root: &Path, dir: &Path, out: &mut Vec<String>) -> Result<()> {
    for entry in std::fs::read_dir(dir)
        .with_context(|| format!("failed to read model cache directory {}", dir.display()))?
    {
        let path = entry?.path();
        if path.is_dir() {
            collect_artifact_files(root, &path, out)?;
        } else if path.is_file() {
            let rel = path
                .strip_prefix(root)
                .map_err(|_| {
                    anyhow::anyhow!("model cache walk escaped its root at {}", path.display())
                })?
                .components()
                .map(|c| c.as_os_str().to_string_lossy().into_owned())
                .collect::<Vec<_>>()
                .join("/");
            if rel != "PIN-CANDIDATE" {
                out.push(rel);
            }
        }
    }
    Ok(())
}

fn compute_artifact_pin(model_dir: &Path) -> Result<String> {
    let mut rel_paths: Vec<String> = Vec::new();
    collect_artifact_files(model_dir, model_dir, &mut rel_paths)?;
    anyhow::ensure!(
        !rel_paths.is_empty(),
        "no embedder artifacts found in {} — the model cache is empty or incomplete",
        model_dir.display()
    );
    rel_paths.sort();
    let mut listing = String::new();
    for rel in &rel_paths {
        let digest = sha256_hex_of_file(&model_dir.join(rel))
            .with_context(|| format!("failed to read embedder artifact {rel}"))?;
        listing.push_str(&format!("{digest}  {rel}\n"));
    }
    Ok(sha256_hex(listing.as_bytes()))
}

/// (snapshot_dir, model_file_path) for a registry model under a cache dir.
fn registry_model_files(cache_dir: &Path, model_name: &str) -> Result<(PathBuf, PathBuf)> {
    use std::str::FromStr;
    let model_enum = fastembed::EmbeddingModel::from_str(model_name)
        .map_err(|e| anyhow::anyhow!("no fastembed registry entry for '{model_name}': {e}"))?;
    let info = TextEmbedding::get_model_info(&model_enum)
        .map_err(|e| anyhow::anyhow!("no fastembed model info for '{model_name}': {e}"))?;
    let model_dir = cache_dir.join(format!("models--{}", info.model_code.replace('/', "--")));
    let snapshot = resolve_snapshot_dir(&model_dir)?;
    let file = snapshot.join(&info.model_file);
    Ok((snapshot, file))
}

// ---------------------------------------------------------------------------
// Stage 0 · Spike.

fn cosine(a: &[f32], b: &[f32]) -> f64 {
    let dot: f64 = a
        .iter()
        .zip(b.iter())
        .map(|(x, y)| (*x as f64) * (*y as f64))
        .sum();
    let na: f64 = a.iter().map(|x| (*x as f64) * (*x as f64)).sum::<f64>().sqrt();
    let nb: f64 = b.iter().map(|y| (*y as f64) * (*y as f64)).sum::<f64>().sqrt();
    if na == 0.0 || nb == 0.0 {
        return f64::NAN;
    }
    dot / (na * nb)
}

/// Token-length distribution of an export's node contents under the
/// candidate's tokenizer — the Part 0 Task 0e statistics (median: mean of
/// the two middle elements for even n; p90: nearest-rank, ceil(0.90 * n)).
fn corpus_token_stats(
    tokenizer_path: &Path,
    export_path: &Path,
    context: usize,
) -> Result<serde_json::Value> {
    let tokenizer = tokenizers::Tokenizer::from_file(tokenizer_path)
        .map_err(|e| anyhow::anyhow!("load tokenizer {}: {e}", tokenizer_path.display()))?;
    let export: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(export_path).context("read corpus export")?)
            .context("parse corpus export")?;
    let nodes = export["nodes"].as_array().context("export nodes array")?;
    let mut counts: Vec<usize> = Vec::with_capacity(nodes.len());
    for n in nodes {
        let content = n["content"].as_str().unwrap_or("");
        let enc = tokenizer
            .encode(content, true)
            .map_err(|e| anyhow::anyhow!("tokenize node content: {e}"))?;
        counts.push(enc.len());
    }
    anyhow::ensure!(!counts.is_empty(), "corpus export holds no nodes");
    counts.sort_unstable();
    let n = counts.len();
    let median = if n % 2 == 1 {
        counts[n / 2] as f64
    } else {
        (counts[n / 2 - 1] + counts[n / 2]) as f64 / 2.0
    };
    let rank = (0.90 * n as f64).ceil() as usize;
    let p90 = counts[rank - 1];
    let over = counts.iter().filter(|&&c| c > context).count();
    Ok(serde_json::json!({
        "corpus_nodes": n,
        "tokenizer": tokenizer_path.display().to_string(),
        "min_tokens": counts[0],
        "max_tokens": counts[n - 1],
        "median_tokens": median,
        "p90_tokens": p90,
        "context": context,
        "over_context_n": over,
        "over_context_pct": (100.0 * over as f64 / n as f64 * 100.0).round() / 100.0,
    }))
}

async fn spike(args: SpikeArgs) -> Result<serde_json::Value> {
    let ud_dir = std::env::var_os("NEUROSTRATA_SWITCH_UD_DIR").map(PathBuf::from);
    let class = if ud_dir.is_some() { "U" } else { "R" };

    // Pin pair first: computed from the cache set before any load (the
    // product's pin gate fails closed until it is recorded).
    let cache_dir = args.common.home.join(".cache/neuro/models/fastembed");
    let (snapshot_dir, model_sha256, tokenizer_path) = if let Some(ud) = &ud_dir {
        let graph_sha = sha256_hex_of_file(&ud.join("model_quantized.onnx"))?;
        (ud.clone(), graph_sha, ud.join("tokenizer.json"))
    } else {
        let (snapshot, file) = registry_model_files(&cache_dir, &args.common.model)?;
        anyhow::ensure!(
            file.is_file(),
            "model file not found in cache for pin capture: {}",
            file.display()
        );
        let sha = sha256_hex_of_file(&file)?;
        let tok = snapshot.join("tokenizer.json");
        (snapshot, sha, tok)
    };
    let artifact_pin = compute_artifact_pin(&snapshot_dir)?;

    let embedder = build_switch_embedder(&args.common, Some((&model_sha256, &artifact_pin)))?;

    let x = "the daemon shuts down after an idle timeout";
    let paraphrase =
        "the background server process terminates itself when it has been idle for too long";
    let unrelated = "sourdough bread requires a healthy starter and a long slow fermentation";
    let long_text = "The quick brown fox jumps over the lazy dog near the riverbank \
                     while the morning sun climbs over the quiet hills. "
        .repeat(80);

    let v_x = embedder.embed(x).await.context("embed X")?;
    let v_x2 = embedder.embed(x).await.context("embed X again")?;
    let v_p = embedder.embed(paraphrase).await.context("embed paraphrase")?;
    let v_u = embedder.embed(unrelated).await.context("embed unrelated")?;
    let long_result = embedder.embed(&long_text).await;
    let (long_dims, long_ok) = match &long_result {
        Ok(v) => (v.len(), true),
        Err(_) => (0, false),
    };

    let actual_dims = v_x.len();
    let cos_identical = cosine(&v_x, &v_x2);
    let cos_paraphrase = cosine(&v_x, &v_p);
    let cos_unrelated = cosine(&v_x, &v_u);
    let dims_consistent = actual_dims == args.common.dims
        && v_x2.len() == args.common.dims
        && v_p.len() == args.common.dims
        && v_u.len() == args.common.dims;
    let sane = dims_consistent && cos_identical > 0.999 && cos_paraphrase > cos_unrelated;
    let width_match = actual_dims == args.declared_dims;

    let corpus = match (&args.corpus_export, args.context) {
        (Some(export), Some(context)) => {
            Some(corpus_token_stats(&tokenizer_path, export, context)?)
        }
        (Some(_), None) => {
            anyhow::bail!("--context is required with --corpus-export");
        }
        _ => None,
    };

    Ok(serde_json::json!({
        "op": "spike",
        "model": args.common.model,
        "class": class,
        "loader": if class == "U" {
            serde_json::json!({
                "kind": "user-defined",
                "ud_dir": ud_dir.as_ref().map(|d| d.display().to_string()),
                "binary": std::env::current_exe().map(|p| p.display().to_string()).unwrap_or_default(),
                "binary_version": env!("CARGO_PKG_VERSION"),
            })
        } else {
            serde_json::json!({ "kind": "fastembed-registry" })
        },
        "declared_dims": args.declared_dims,
        "actual_dims": actual_dims,
        "width_match": width_match,
        "dims_consistent": dims_consistent,
        "dims_long_text": long_dims,
        "long_embedded_ok": long_ok,
        "cos_identical": (cos_identical * 1e6).round() / 1e6,
        "cos_paraphrase": (cos_paraphrase * 1e6).round() / 1e6,
        "cos_unrelated": (cos_unrelated * 1e6).round() / 1e6,
        "sane": sane,
        "qualified": sane && width_match,
        "rss_after_embeds_mib": vmrss_mib(),
        "snapshot_dir": snapshot_dir.display().to_string(),
        "pin_pair": {
            "model_sha256": model_sha256,
            "artifact_pin": artifact_pin,
        },
        "corpus": corpus,
    }))
}

// ---------------------------------------------------------------------------
// Stage 2 pass 1 · Ingest (the C2 fix, carried faithfully from
// `part0_probe_b_build`): stub nodes (memory_type "file" with
// metadata.stub == true) are upserted with user_id "auto-ingestor" — the
// export shape carries no provenance field, and upserting them as
// "system" empties the candidate set the product's provenance-sensitive
// passes resolve against. After the main loop, every successfully
// inserted node carrying metadata.mentions is re-upserted so mentions
// re-detection runs against the complete stub set.

async fn ingest(args: IngestArgs) -> Result<serde_json::Value> {
    let embedder = build_switch_embedder(&args.common, None)?;
    let db_file = args.store_dir.join("ladybug.store");
    let store = open_store(&db_file, &embedder)?;
    store.init("global").await.context("store init")?;

    let export: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&args.export).context("read export")?)
            .context("parse export")?;
    let nodes = export["nodes"]
        .as_array()
        .context("export nodes array")?
        .clone();

    let provenance_user_id = |node: &serde_json::Value| -> String {
        let is_stub = node["memory_type"].as_str() == Some("file")
            && node["metadata"]["stub"].as_bool() == Some(true);
        if is_stub {
            "auto-ingestor".to_string()
        } else {
            "system".to_string()
        }
    };
    let build_payload = |node: &serde_json::Value| -> crate::traits::MemoryPayload {
        crate::traits::MemoryPayload {
            content: node["content"].as_str().unwrap_or("").to_string(),
            memory_type: node["memory_type"].as_str().unwrap_or("text").to_string(),
            location: node["location"].as_str().unwrap_or("").to_string(),
            user_id: provenance_user_id(node),
            agent_name: Some("NeuroStrata".to_string()),
            location_lines: "".to_string(),
            metadata: node["metadata"].clone(),
        }
    };

    let mut per_ns: std::collections::BTreeMap<String, usize> = std::collections::BTreeMap::new();
    let mut inserted = 0usize;
    let mut stubs_ingested = 0usize;
    let mut skipped_superseded = 0usize;
    let mut skipped_embed_failed: Vec<String> = Vec::new();
    let mut inited: std::collections::HashSet<String> = std::collections::HashSet::new();
    let mut mentioners: Vec<serde_json::Value> = Vec::new();
    for node in &nodes {
        if node["superseded"].as_bool() == Some(true) {
            skipped_superseded += 1;
            continue;
        }
        let ns = node["namespace"].as_str().unwrap_or("global").to_string();
        let id = node["id"].as_str().context("node id")?.to_string();
        let content = node["content"].as_str().unwrap_or("").to_string();
        if inited.insert(ns.clone()) {
            store.init(&ns).await.context("init namespace")?;
        }
        let vector = match embedder.embed(&content).await {
            Ok(v) => v,
            Err(e) => {
                eprintln!("ingest: skipping node {id}: embed failed: {e}");
                skipped_embed_failed.push(id);
                continue;
            }
        };
        if provenance_user_id(node) == "auto-ingestor" {
            stubs_ingested += 1;
        }
        store
            .upsert(&ns, &id, vector, build_payload(node))
            .await
            .context("upsert exported memory")?;
        if node["metadata"]["mentions"]
            .as_array()
            .map(|a| !a.is_empty())
            .unwrap_or(false)
        {
            mentioners.push(node.clone());
        }
        *per_ns.entry(ns).or_insert(0) += 1;
        inserted += 1;
    }

    // Mentions re-derivation: re-upsert every mentioning memory now that
    // the full stub set is present with auto-ingestor provenance.
    let mut mentioners_reupserted = 0usize;
    for node in &mentioners {
        let ns = node["namespace"].as_str().unwrap_or("global").to_string();
        let id = node["id"].as_str().context("node id")?.to_string();
        let content = node["content"].as_str().unwrap_or("").to_string();
        let vector = embedder
            .embed(&content)
            .await
            .context("re-embed mentioning memory")?;
        store
            .upsert(&ns, &id, vector, build_payload(node))
            .await
            .context("re-upsert mentioning memory")?;
        mentioners_reupserted += 1;
    }
    store.checkpoint().await.context("checkpoint staged store")?;

    Ok(serde_json::json!({
        "op": "ingest",
        "model": args.common.model,
        "export": args.export.display().to_string(),
        "export_nodes": nodes.len(),
        "inserted": inserted,
        "stubs_ingested": stubs_ingested,
        "mentioners_reupserted": mentioners_reupserted,
        "per_namespace": per_ns,
        "skipped_superseded": skipped_superseded,
        "skipped_embed_failed": skipped_embed_failed,
        "store_dir": args.store_dir.display().to_string(),
    }))
}

// ---------------------------------------------------------------------------
// Stage 2 pass 3 · Stored-declaration replay (carried faithfully from
// `part0_declreplay`): restore `metadata.mentions` verbatim from the
// frozen export onto the store's nodes, then materialize one RELATES_TO
// edge per declaration through the store layer's own connection path,
// using the upsert path's own creation statement and property shape
// (source = namespace, valid_from = write time, valid_to = 0,
// generation = 0, extractor = 'mention-detector', evidence_id = source
// id). Unresolvable targets are counted and reported, never dropped.

fn replay_escape(s: &str) -> String {
    // Identical to the store layer's escape_ladybug_string.
    s.replace('\\', "\\\\").replace('\'', "\\'")
}

fn replay_str(v: &lbug::Value) -> String {
    if let lbug::Value::String(s) = v {
        s.clone()
    } else {
        format!("{v}")
    }
}

fn replay_edge_json(row: &[lbug::Value]) -> serde_json::Value {
    serde_json::json!({
        "from": replay_str(&row[0]),
        "to": replay_str(&row[1]),
        "source": replay_str(&row[2]),
        "valid_from": format!("{}", row[3]),
        "valid_to": format!("{}", row[4]),
        "generation": format!("{}", row[5]),
        "extractor": replay_str(&row[6]),
        "confidence": format!("{}", row[7]),
        "evidence_id": replay_str(&row[8]),
        "origin": replay_str(&row[9]),
    })
}

const REPLAY_EDGE_Q: &str = "MATCH (a:Memory)-[r:RELATES_TO]->(b:Memory) RETURN a.id, b.id, r.source, r.valid_from, r.valid_to, r.generation, r.extractor, r.confidence, r.evidence_id, r.origin";

fn mentions_census(
    metadata_by_key: &std::collections::HashMap<(String, String), String>,
) -> (usize, usize) {
    let mut nodes = 0usize;
    let mut entries = 0usize;
    for meta_str in metadata_by_key.values() {
        if let Ok(meta) = serde_json::from_str::<serde_json::Value>(meta_str) {
            if let Some(arr) = meta["mentions"].as_array() {
                if !arr.is_empty() {
                    nodes += 1;
                    entries += arr.len();
                }
            }
        }
    }
    (nodes, entries)
}

async fn replay(args: ReplayArgs) -> Result<serde_json::Value> {
    let embedder = build_switch_embedder(&args.common, None)?;
    let db_file = args.store_dir.join("ladybug.store");
    anyhow::ensure!(
        db_file.is_file(),
        "replay store must exist: {}",
        db_file.display()
    );
    let concrete = open_concrete(&db_file, &embedder)?;
    let t_start = std::time::Instant::now();

    // Declarations from the frozen export: (namespace, id, declared targets).
    let export_text = std::fs::read_to_string(&args.export).context("read frozen export")?;
    let export: serde_json::Value =
        serde_json::from_str(&export_text).context("parse frozen export")?;
    let mut declarations: Vec<(String, String, Vec<String>)> = Vec::new();
    let mut declaration_entries = 0usize;
    for n in export["nodes"].as_array().context("export nodes array")? {
        if let Some(arr) = n["metadata"]["mentions"].as_array() {
            if arr.is_empty() {
                continue;
            }
            let targets: Vec<String> = arr
                .iter()
                .filter_map(|v| v.as_str().map(|s| s.to_string()))
                .collect();
            anyhow::ensure!(
                targets.len() == arr.len(),
                "every mentions entry is a string"
            );
            declaration_entries += targets.len();
            declarations.push((
                n["namespace"].as_str().context("node namespace")?.to_string(),
                n["id"].as_str().context("node id")?.to_string(),
                targets,
            ));
        }
    }

    // BEFORE census.
    let (node_ids, metadata_by_key, before_edges) = concrete
        .with_conn(move |conn| {
            let mut ids = std::collections::HashSet::new();
            let mut metadata_by_key: std::collections::HashMap<(String, String), String> =
                std::collections::HashMap::new();
            for row in conn.query("MATCH (m:Memory) RETURN m.namespace, m.id, m.metadata")? {
                let ns = replay_str(&row[0]);
                let id = replay_str(&row[1]);
                ids.insert(id.clone());
                metadata_by_key.insert((ns, id), replay_str(&row[2]));
            }
            let mut edges: Vec<serde_json::Value> = Vec::new();
            for row in conn.query(REPLAY_EDGE_Q)? {
                edges.push(replay_edge_json(&row));
            }
            Ok((ids, metadata_by_key, edges))
        })
        .await
        .context("before census")?;
    let (before_mentions_nodes, before_mentions_entries) = mentions_census(&metadata_by_key);

    // Plan the metadata restoration.
    let mut metadata_updates: Vec<(String, String, String)> = Vec::new();
    let mut metadata_already = 0usize;
    let mut declaring_nodes_missing = 0usize;
    for (ns, id, targets) in &declarations {
        match metadata_by_key.get(&(ns.clone(), id.clone())) {
            None => declaring_nodes_missing += 1,
            Some(meta_str) => {
                let mut meta: serde_json::Value =
                    serde_json::from_str(meta_str).context("stored metadata parses")?;
                let declared = serde_json::json!(targets);
                if meta["mentions"] == declared {
                    metadata_already += 1;
                } else {
                    meta["mentions"] = declared;
                    metadata_updates.push((
                        ns.clone(),
                        id.clone(),
                        serde_json::to_string(&meta).context("serialize restored metadata")?,
                    ));
                }
            }
        }
    }

    let present_pairs: std::collections::HashSet<(String, String)> = before_edges
        .iter()
        .map(|e| {
            (
                e["from"].as_str().unwrap_or("").to_string(),
                e["to"].as_str().unwrap_or("").to_string(),
            )
        })
        .collect();

    // WRITE pass: metadata SETs, then one CREATE per declaration.
    let now_ts = chrono::Utc::now().timestamp();
    let write_declarations = declarations.clone();
    let (metadata_set, edges_created, edges_skipped_existing, unresolved, create_errors) = concrete
        .with_conn(move |conn| {
            let mut metadata_set = 0usize;
            for (ns, id, meta_json) in &metadata_updates {
                let q = format!(
                    "MATCH (m:Memory) WHERE m.id = '{}' AND m.namespace = '{}' SET m.metadata = '{}'",
                    replay_escape(id),
                    replay_escape(ns),
                    replay_escape(meta_json),
                );
                conn.query(&q)?;
                metadata_set += 1;
            }
            let mut created = 0usize;
            let mut skipped = 0usize;
            let mut unresolved: Vec<String> = Vec::new();
            let mut errors: Vec<String> = Vec::new();
            for (ns, id, targets) in &write_declarations {
                for target in targets {
                    if !node_ids.contains(target) {
                        unresolved.push(format!("{id} -> {target}"));
                        continue;
                    }
                    if present_pairs.contains(&(id.clone(), target.clone())) {
                        skipped += 1;
                        continue;
                    }
                    let q = format!(
                        "MATCH (a:Memory {{id: '{}'}}), (b:Memory {{id: '{}'}}) CREATE (a)-[:RELATES_TO {{source: '{}', valid_from: {}, valid_to: 0, generation: 0, extractor: 'mention-detector', evidence_id: '{}'}}]->(b)",
                        replay_escape(id),
                        replay_escape(target),
                        replay_escape(ns),
                        now_ts,
                        replay_escape(id),
                    );
                    match conn.query(&q) {
                        Ok(_) => created += 1,
                        Err(e) => errors.push(format!("{id} -> {target}: {e}")),
                    }
                }
            }
            Ok((metadata_set, created, skipped, unresolved, errors))
        })
        .await
        .context("replay write pass")?;

    // AFTER census.
    let (after_metadata_by_key, after_edges) = concrete
        .with_conn(move |conn| {
            let mut metadata_by_key: std::collections::HashMap<(String, String), String> =
                std::collections::HashMap::new();
            for row in conn.query("MATCH (m:Memory) RETURN m.namespace, m.id, m.metadata")? {
                let ns = replay_str(&row[0]);
                let id = replay_str(&row[1]);
                metadata_by_key.insert((ns, id), replay_str(&row[2]));
            }
            let mut edges: Vec<serde_json::Value> = Vec::new();
            for row in conn.query(REPLAY_EDGE_Q)? {
                edges.push(replay_edge_json(&row));
            }
            Ok((metadata_by_key, edges))
        })
        .await
        .context("after census")?;
    let (after_mentions_nodes, after_mentions_entries) = mentions_census(&after_metadata_by_key);

    let store: Arc<dyn VectorStore> = Arc::new(concrete);
    store.checkpoint().await.context("checkpoint after replay")?;
    let wall_s = t_start.elapsed().as_secs();

    let details = serde_json::json!({
        "declarations_nodes": declarations.len(),
        "declarations_entries": declaration_entries,
        "declaring_nodes_missing_in_store": declaring_nodes_missing,
        "metadata_restored": metadata_set,
        "metadata_already_present": metadata_already,
        "edges_created": edges_created,
        "edges_skipped_existing": edges_skipped_existing,
        "unresolved": unresolved,
        "create_errors": create_errors,
        "before_mentions_census": {"nodes": before_mentions_nodes, "entries": before_mentions_entries},
        "after_mentions_census": {"nodes": after_mentions_nodes, "entries": after_mentions_entries},
        "before_relates_to_edges": before_edges.len(),
        "after_relates_to_edges": after_edges.len(),
        "before_edges": before_edges,
        "after_edges": after_edges,
        "wall_s": wall_s,
    });
    if let Some(parent) = args.out.parent() {
        std::fs::create_dir_all(parent).context("details parent dir")?;
    }
    std::fs::write(
        &args.out,
        serde_json::to_string_pretty(&details).context("serialize details")?,
    )
    .context("write replay details")?;

    Ok(serde_json::json!({
        "op": "replay",
        "model": args.common.model,
        "declarations_nodes": declarations.len(),
        "declarations_entries": declaration_entries,
        "declaring_nodes_missing_in_store": declaring_nodes_missing,
        "metadata_restored": metadata_set,
        "metadata_already_present": metadata_already,
        "edges_created": edges_created,
        "edges_skipped_existing": edges_skipped_existing,
        "unresolved_count": details["unresolved"].as_array().map(|a| a.len()).unwrap_or(0),
        "create_errors_count": details["create_errors"].as_array().map(|a| a.len()).unwrap_or(0),
        "before_mentions_census": {"nodes": before_mentions_nodes, "entries": before_mentions_entries},
        "after_mentions_census": {"nodes": after_mentions_nodes, "entries": after_mentions_entries},
        "before_relates_to_edges": details["before_relates_to_edges"],
        "after_relates_to_edges": details["after_relates_to_edges"],
        "wall_s": wall_s,
        "details": args.out.display().to_string(),
    }))
}

// ---------------------------------------------------------------------------
// Export + census + probe-store.

async fn export_op(args: ExportArgs) -> Result<serde_json::Value> {
    let embedder = build_switch_embedder(&args.common, None)?;
    anyhow::ensure!(
        args.store_file.is_file(),
        "export store must exist: {}",
        args.store_file.display()
    );
    let store = open_store(&args.store_file, &embedder)?;
    let export = store
        .export_graph(true, true, &std::collections::HashMap::new(), None)
        .await
        .context("export graph")?;
    let nodes = export["nodes"].as_array().context("export nodes array")?;
    let links = export["links"].as_array().context("export links array")?;
    let mut per_ns: std::collections::BTreeMap<String, usize> = std::collections::BTreeMap::new();
    for n in nodes {
        *per_ns
            .entry(n["namespace"].as_str().unwrap_or("?").to_string())
            .or_insert(0) += 1;
    }
    if let Some(parent) = args.out.parent() {
        std::fs::create_dir_all(parent).context("out parent dir")?;
    }
    let text = serde_json::to_string(&export).context("serialize export")?;
    std::fs::write(&args.out, &text).context("write export")?;
    Ok(serde_json::json!({
        "op": "export",
        "nodes": nodes.len(),
        "links": links.len(),
        "per_namespace": per_ns,
        "out": args.out.display().to_string(),
        "out_sha256": sha256_hex(text.as_bytes()),
    }))
}

async fn census_op(args: StoreArgs) -> Result<serde_json::Value> {
    let embedder = build_switch_embedder(&args.common, None)?;
    anyhow::ensure!(
        args.store_file.is_file(),
        "census store must exist: {}",
        args.store_file.display()
    );
    let concrete = open_concrete(&args.store_file, &embedder)?;
    let (total_nodes, metadata_by_key) = concrete
        .with_conn(move |conn| {
            let mut total = 0usize;
            let mut metadata_by_key: std::collections::HashMap<(String, String), String> =
                std::collections::HashMap::new();
            for row in conn.query("MATCH (m:Memory) RETURN m.namespace, m.id, m.metadata")? {
                total += 1;
                let ns = replay_str(&row[0]);
                let id = replay_str(&row[1]);
                metadata_by_key.insert((ns, id), replay_str(&row[2]));
            }
            Ok((total, metadata_by_key))
        })
        .await
        .context("census query")?;
    let (nodes, entries) = mentions_census(&metadata_by_key);
    Ok(serde_json::json!({
        "op": "census",
        "total_nodes": total_nodes,
        "mentions_nodes": nodes,
        "mentions_entries": entries,
    }))
}

async fn probe_store(args: ProbeStoreArgs) -> Result<serde_json::Value> {
    let embedder = build_switch_embedder(&args.common, None)?;
    let store = open_store(&args.store_file, &embedder)?;
    store.init("global").await.context("store init")?;
    let vector = embedder
        .embed("model-switch storage-version probe")
        .await
        .context("embed probe text")?;
    let payload = crate::traits::MemoryPayload {
        content: "model-switch storage-version probe".to_string(),
        memory_type: "text".to_string(),
        location: "".to_string(),
        user_id: "system".to_string(),
        agent_name: Some("NeuroStrata".to_string()),
        location_lines: "".to_string(),
        metadata: serde_json::json!({}),
    };
    store
        .upsert("global", "model-switch-probe", vector, payload)
        .await
        .context("upsert probe memory")?;
    store.checkpoint().await.context("checkpoint probe store")?;
    Ok(serde_json::json!({
        "op": "probe-store",
        "store_file": args.store_file.display().to_string(),
        "model": args.common.model,
        "dims": args.common.dims,
    }))
}

// ---------------------------------------------------------------------------
// Smoke (G-d shape): the product daemon, started in-process on an
// OS-assigned ephemeral port (never 34343) against the given store — the
// Part 0 harness's daemon surface. MCP search round-trip + one recorded
// add through the daemon's own MCP tools; the daemon is shut down
// explicitly and the shutdown outcome is reported, not assumed.

async fn ephemeral_addr() -> Result<(String, u16)> {
    let probe = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .context("probe bind")?;
    let port = probe.local_addr().context("probe local addr")?.port();
    drop(probe);
    anyhow::ensure!(port != 34343, "smoke must never bind the production port");
    Ok((format!("127.0.0.1:{port}"), port))
}

async fn wait_serving(addr: &str) -> Result<()> {
    let client = reqwest::Client::new();
    for _ in 0..600 {
        if client
            .get(format!("http://{addr}/health"))
            .send()
            .await
            .map(|r| r.status().is_success())
            .unwrap_or(false)
        {
            return Ok(());
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    anyhow::bail!("smoke daemon never started serving on {addr}")
}

/// First UUID-shaped token in a text (the MCP add result carries the new
/// memory's id).
fn first_uuid(text: &str) -> Option<String> {
    let bytes = text.as_bytes();
    if bytes.len() < 36 {
        return None;
    }
    for i in 0..=(bytes.len() - 36) {
        let cand = &text[i..i + 36];
        let b = cand.as_bytes();
        if b[8] == b'-' && b[13] == b'-' && b[18] == b'-' && b[23] == b'-'
            && cand
                .chars()
                .all(|c| c.is_ascii_hexdigit() || c == '-')
        {
            return Some(cand.to_string());
        }
    }
    None
}

fn parse_mcp_search_text(text: &str) -> Vec<String> {
    // The harness's parser for the daemon's rendered search text: blocks
    // begin at "--- Memory ID: <id> ---"; expansion blocks carry a
    // "\nPath [...]" suffix and primaries never do.
    let marker = "--- Memory ID: ";
    let mut starts: Vec<usize> = Vec::new();
    let mut scan = 0usize;
    while let Some(p) = text[scan..].find(marker) {
        let abs = scan + p;
        if abs == 0 || text[..abs].ends_with("\n\n") {
            starts.push(abs);
        }
        scan = abs + marker.len();
    }
    let mut primaries = Vec::new();
    for (bi, &start) in starts.iter().enumerate() {
        let end = starts.get(bi + 1).copied().unwrap_or(text.len());
        let block = &text[start..end];
        let after = &block[marker.len()..];
        let id = match after.find(" ---") {
            Some(e) if e <= 64 => after[..e].to_string(),
            _ => continue,
        };
        if !block.contains("\nPath [") {
            primaries.push(id);
        }
    }
    primaries.truncate(5);
    primaries
}

async fn smoke(args: SmokeArgs) -> Result<serde_json::Value> {
    let embedder = build_switch_embedder(&args.common, None)?;
    anyhow::ensure!(
        args.store_file.is_file(),
        "smoke store must exist: {}",
        args.store_file.display()
    );
    let store = open_store(&args.store_file, &embedder)?;

    let mut namespaces = store.list_namespaces().await.context("list namespaces")?;
    namespaces.sort();
    let mut counts: std::collections::BTreeMap<String, usize> = std::collections::BTreeMap::new();
    for ns in &namespaces {
        let rows = store.list(ns, None, None).await.context("list namespace")?;
        counts.insert(ns.clone(), rows.len());
    }

    let config = Config::from_default_path().context("config from scratch home")?;
    let (addr, port) = ephemeral_addr().await?;
    let daemon = tokio::spawn(daemon::start_daemon_on(
        addr.clone(),
        embedder.clone(),
        store.clone(),
        Some(config.deduplication.clone()),
    ));
    wait_serving(&addr).await?;

    let token_dir = args.common.home.join(".config").join("neurostrata");
    let mut daemon_token = String::new();
    for _ in 0..120 {
        if let Ok(t) = std::fs::read_to_string(token_dir.join("daemon.token")) {
            if !t.trim().is_empty() {
                daemon_token = t.trim().to_string();
                break;
            }
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    anyhow::ensure!(
        !daemon_token.is_empty(),
        "daemon.token never appeared in the scratch config"
    );

    let client = reqwest::Client::new();
    let mcp_call = |id: usize, name: &'static str, arguments: serde_json::Value| {
        let client = client.clone();
        let addr = addr.clone();
        let token = daemon_token.clone();
        async move {
            let body = serde_json::json!({
                "jsonrpc": "2.0",
                "id": id,
                "method": "tools/call",
                "params": { "name": name, "arguments": arguments }
            });
            let resp = client
                .post(format!("http://{addr}/mcp"))
                .header("Authorization", format!("Bearer {token}"))
                .json(&body)
                .send()
                .await
                .context("mcp request")?;
            anyhow::ensure!(resp.status().is_success(), "mcp HTTP status {}", resp.status());
            let rpc: serde_json::Value = resp.json().await.context("mcp response json")?;
            anyhow::ensure!(rpc.get("error").is_none(), "mcp error: {rpc}");
            let mut text = String::new();
            if let Some(parts) = rpc["result"]["content"].as_array() {
                for p in parts {
                    if let Some(t) = p["text"].as_str() {
                        text.push_str(t);
                    }
                }
            }
            Ok::<String, anyhow::Error>(text)
        }
    };

    let search_text = mcp_call(
        1,
        "neurostrata_search_memory",
        serde_json::json!({ "query": args.query, "namespace": args.query_namespace }),
    )
    .await
    .context("mcp search")?;
    let top_ids = parse_mcp_search_text(&search_text);

    let add_text = mcp_call(
        2,
        "neurostrata_add_memory",
        serde_json::json!({ "namespace": args.add_namespace, "content": args.add_content }),
    )
    .await
    .context("mcp add")?;
    let added_id = first_uuid(&add_text);

    // Explicit shutdown through the daemon's own surface.
    let mut headers = reqwest::header::HeaderMap::new();
    if let Ok(val) = reqwest::header::HeaderValue::from_str(&format!("Bearer {daemon_token}")) {
        headers.insert(reqwest::header::AUTHORIZATION, val);
    }
    if let Ok(operator) = std::fs::read_to_string(token_dir.join("operator.token")) {
        let trimmed = operator.trim();
        if !trimmed.is_empty() {
            if let Ok(val) = reqwest::header::HeaderValue::from_str(trimmed) {
                headers.insert("x-neurostrata-operator", val);
            }
        }
    }
    let authed = reqwest::Client::builder()
        .default_headers(headers)
        .build()
        .unwrap_or_else(|_| reqwest::Client::new());
    let _ = authed.post(format!("http://{addr}/shutdown")).send().await;
    let shutdown = match tokio::time::timeout(Duration::from_secs(120), daemon).await {
        Ok(Ok(Ok(()))) => "clean",
        Ok(Ok(Err(_))) => "daemon-error",
        Ok(Err(_)) => "join-error",
        Err(_) => "timeout-120s",
    };

    Ok(serde_json::json!({
        "op": "smoke",
        "model": args.common.model,
        "daemon_port": port,
        "namespaces": namespaces,
        "counts": counts,
        "search_top_ids": top_ids,
        "search_sane": !top_ids.is_empty(),
        "added_id": added_id,
        "add_result_head": add_text.chars().take(300).collect::<String>(),
        "shutdown": shutdown,
    }))
}

// ---------------------------------------------------------------------------

pub async fn run(command: SwitchCommands) -> Result<serde_json::Value> {
    match command {
        SwitchCommands::Spike(a) => spike(a).await,
        SwitchCommands::Ingest(a) => ingest(a).await,
        SwitchCommands::Replay(a) => replay(a).await,
        SwitchCommands::Export(a) => export_op(a).await,
        SwitchCommands::Census(a) => census_op(a).await,
        SwitchCommands::ProbeStore(a) => probe_store(a).await,
        SwitchCommands::Smoke(a) => smoke(a).await,
    }
}
