//! `neurostrata-switch` — the model-switch tool binary.
//!
//! A second bin target over the same module tree as `neurostrata-mcp`
//! (the crate ships binary targets only, so this root declares the same
//! modules and adds `switch_tool`). The daemon binary is untouched: this
//! target exists so the switch pipeline's stage operations are real,
//! documented subcommands of a small, separately pinned tool binary
//! instead of test-only harness modes in an uncommitted worktree
//! (design §6, harness home = hybrid: a maintained local tool build
//! behind the stage interface, replaceable by upstream #486's product
//! path behind the same contracts).
//!
//! Every subcommand prints exactly one JSON result object on stdout and
//! exits non-zero on failure. See `switch_tool` for the operations and
//! `tools/model-switch/` for the pipeline runner that drives them.

// Increase recursion limit for large JSON literals in tools/list
#![recursion_limit = "512"]

mod attempt;
mod bench;
mod buffer;
mod community;
// The context DTOs are shipped ahead of the service that builds plans
// (plan Task 2 of the agent-adoption plan). Nothing constructs them yet,
// so the dead-code lint has no honest answer to give.
mod compression;
mod config;
mod connectors;
#[allow(dead_code)]
mod context;
mod crash;
mod daemon;
mod diagnostic;
mod did;
mod digital_twin;
mod doc_gate;
mod domain;
mod embed;
mod events;
mod formal_kernel;
mod fts;
mod gliner;
mod graph_read;
mod graphql;
mod guard;
mod handlers;
mod ingest_jobs;
mod ingest_watch;
mod judgment;
mod kernel;
mod kge;
mod learning;
mod lexical;
mod mention;
mod model_choice;
mod model_downloader;
mod multimodal;
mod ontology_grounding;
mod parser;
mod paths;
mod procmem;
mod rag_chat;
mod rdf;
mod rebac;
mod recall_metrics;
mod receipts;
mod registry;
mod retention;
mod search;
mod secrets;
mod semantic_eval;
mod server;
mod setup;
mod source_context;
mod storage;
mod store;
mod streaming;
mod switch_tool;
mod synaptic_mesh;
mod task;

#[cfg(test)]
mod test_support;
mod telemetry;
mod time_series;
mod tools;
mod traits;
mod vault_ld;
mod workflow;

mod util;

use clap::Parser;

#[derive(Parser, Debug)]
#[command(name = "neurostrata-switch")]
#[command(
    about = "Model-switch tool — stage operations for a scheduled embedding-model change",
    version
)]
struct Cli {
    #[command(subcommand)]
    command: switch_tool::SwitchCommands,
}

#[tokio::main]
async fn main() {
    let cli = Cli::parse();
    match switch_tool::run(cli.command).await {
        Ok(result) => {
            println!(
                "{}",
                serde_json::to_string(&result).expect("serialize result")
            );
        }
        Err(e) => {
            eprintln!("neurostrata-switch: error: {e:#}");
            std::process::exit(1);
        }
    }
}
