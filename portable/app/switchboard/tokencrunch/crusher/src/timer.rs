//! Elapsed-time source for crush observer events — PORT PATCH 001.
//!
//! Upstream calls `std::time::Instant::now()` unconditionally at the
//! top of `SmartCrusher::crush` (and `crush_with_prose_hook`). On
//! wasm32-unknown-unknown the standard library has no clock and
//! `Instant::now()` PANICS — which would trap every crush in the
//! browser build before any work happens.
//!
//! Why a zero is honest here: the measured value flows into exactly
//! one field, `CrushEvent::elapsed_ns`, delivered to telemetry
//! observers. It never influences the compressed output, the strategy
//! string, or any decision the crusher makes (verified at both call
//! sites). Reporting 0 on wasm therefore loses timing telemetry and
//! nothing else; the alternative — letting the clock panic — loses the
//! entire compression. Native builds keep the real clock.

/// Timer handle. Native: wraps `std::time::Instant`. Wasm: a unit
/// struct whose elapsed is always 0 (see module docs).
#[cfg(not(target_arch = "wasm32"))]
pub struct CrushTimer(std::time::Instant);

#[cfg(not(target_arch = "wasm32"))]
impl CrushTimer {
    pub fn start() -> Self {
        Self(std::time::Instant::now())
    }
    pub fn elapsed_ns(&self) -> u64 {
        self.0.elapsed().as_nanos() as u64
    }
}

#[cfg(target_arch = "wasm32")]
pub struct CrushTimer;

#[cfg(target_arch = "wasm32")]
impl CrushTimer {
    pub fn start() -> Self {
        Self
    }
    pub fn elapsed_ns(&self) -> u64 {
        0
    }
}
