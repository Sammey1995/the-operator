//! Module wiring for the extraction crate (the ONLY transforms wiring
//! written for this build — the module files themselves are verbatim
//! upstream copies). Upstream's transforms/mod.rs declares twenty
//! modules; the SmartCrusher lossless path reaches exactly these three:
//! the crusher itself, the adaptive sizer its planner consults, and the
//! anchor selector its planning layer uses. The other transforms
//! (kompress, code/log/search crushers, content detection, ...) are
//! separate pipeline stages the Python SmartCrusher call never enters.

pub mod adaptive_sizer;
pub mod anchor_selector;
pub mod smart_crusher;
