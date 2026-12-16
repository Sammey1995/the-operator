//! TokenCrunch crusher component (extraction route) — module wiring
//! plus the wasm-bindgen binding. This crate is the Phase 2 home of
//! the Phase 0(a) spike build; it moved here unchanged in substance.
//!
//! Every module under this crate is a VERBATIM copy of headroom-core
//! v0.45.0 source (Apache-2.0, headroomlabs-ai/headroom), except:
//!   * this file (wiring + binding),
//!   * `transforms/mod.rs` (declares only the three modules the
//!     SmartCrusher lossless path reaches),
//!   * `ccr/backends/mod.rs` (SQLite backend wiring removed — it links
//!     a C library and the browser build has no filesystem for it; the
//!     crusher's store here is in-memory or None, and selecting SQLite
//!     is a loud error, not a fallback).
//! No logic file was edited: parity, if the gate proves it, is parity
//! of the upstream code itself, not of a re-implementation.

pub mod ccr;
pub mod relevance;
pub mod transforms;

use transforms::smart_crusher::{SmartCrusher, SmartCrusherConfig};
use wasm_bindgen::prelude::*;

/// Crush one JSON document string with EXACTLY the configuration the
/// Android app runs, and return a JSON string of
/// `{compressed, strategy, was_modified}`.
///
/// Configuration parity (app_engine.py `_safe_crusher` -> Python
/// `SmartCrusher(config=SmartCrusherConfig(lossless_only=True),
/// ccr_config=CCRConfig(enabled=False, inject_retrieval_marker=False))`):
/// the Python shim copies its dataclass defaults into the Rust config
/// and flips two fields for this call shape — `lossless_only = true`,
/// and `enable_ccr_marker = ccr.enabled && ccr.inject_retrieval_marker`
/// = false. Every other field keeps the Rust `Default`, which upstream
/// maintains identical to the Python dataclass defaults.
/// `SmartCrusher::new` is the same constructor the Python default path
/// uses (compaction on, csv-schema format).
///
/// The Python layer's pre-step (`normalize_concatenated_json`) is
/// pipeline glue owned by the JS pipeline layer, not reproduced here;
/// the spike corpus feeds single documents, as the app hands them to
/// the crusher after that step.
#[wasm_bindgen]
pub fn crush(content: &str) -> String {
    let mut config = SmartCrusherConfig::default();
    config.lossless_only = true;
    config.enable_ccr_marker = false;
    let crusher = SmartCrusher::new(config);
    // Python: rust.crush(content, query="", bias=1.0).
    let result = crusher.crush(content, "", 1.0);
    serde_json::json!({
        "compressed": result.compressed,
        "strategy": result.strategy,
        "was_modified": result.was_modified,
    })
    .to_string()
}

/// Port patch 001: wasm-safe timer for observer telemetry (see
/// timer.rs for why the upstream `Instant::now()` cannot be used on
/// wasm32-unknown-unknown).
pub mod timer;
