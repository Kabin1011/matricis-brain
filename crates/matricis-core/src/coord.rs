//! Coordination engine. Port of spec/reference/coord_model.py. STUB: owner M2-A.
use serde_json::Value;

/// In-memory coordination state. The daemon keeps one instance and persists events in the store.
#[derive(Debug, Default)]
pub struct Coordinator {}

impl Coordinator {
    pub fn new() -> Self {
        Self::default()
    }

    /// Apply one event (same JSON shape as the reference model) and return its result.
    pub fn apply(&mut self, _event: &Value) -> Value {
        todo!("M2-A")
    }
}
