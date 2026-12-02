//! Shared types for Matricis MVP-1.
//!
//! Status: scaffold. MVP-1 work starts only after the week 0 stop rule passes
//! (docs/week0-runbook.md). Do not add features here before that.

/// Version of the Handoff/Report protocol (spec, section 6.3).
pub const PROTOCOL_VERSION: u32 = 0;

/// Data model v0 (spec, section 5). Applied in one transaction at daemon start.
pub const MIGRATION_0001: &str = include_str!("../migrations/0001_init.sql");

/// Overlap level returned by declare_intent and the PreToolUse hook (spec, section 6.1).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OverlapLevel {
    Info,
    Warn,
    Block,
}

#[cfg(test)]
mod tests {
    #[test]
    fn migration_creates_core_tables() {
        for table in ["repo", "unit", "session", "intent", "claim", "event", "message"] {
            assert!(super::MIGRATION_0001.contains(&format!("CREATE TABLE {table} ")));
        }
    }
}
