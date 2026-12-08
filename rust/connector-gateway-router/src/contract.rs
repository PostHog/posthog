//! The router's copy of the retry policy in the connector gateway contract
//! (`ACTIONS` in
//! `products/warehouse_sources/backend/connector_gateway/contract.py`).
//!
//! Only the actions listed here as idempotent may run twice. An action that
//! is not listed is never resent after a worker may have started it, so a new
//! action in the contract is safe in a router that does not know it yet.

/// The Flight action that a token must name to authorize `ListActions`.
/// Django mints no such token today, so production callers cannot list
/// actions.
pub const LIST_ACTIONS_SCOPE: &str = "flight.list_actions";

/// Every action of the contract, and whether it is idempotent.
pub const ACTIONS: [(&str, bool); 23] = [
    ("source.validate_credentials", true),
    ("source.get_schemas", true),
    ("source.describe_pinned_schema", true),
    ("source.get_endpoint_permissions", true),
    ("source.get_connection_metadata", true),
    ("source.host_checks", true),
    ("source.list_oauth_accounts", true),
    ("source.list_credential_accounts", true),
    ("source.preview_resource", true),
    ("webhook.get_info", true),
    ("webhook.create", false),
    ("webhook.sync_events", false),
    ("webhook.delete", false),
    ("webhook.inputs_updated", false),
    ("cdc.check_prerequisites", true),
    ("cdc.get_status", true),
    ("cdc.setup_resources", false),
    ("cdc.cleanup_resources", false),
    ("cdc.recreate_stream", false),
    ("cdc.alter_tables", false),
    ("destination.check_postgres", true),
    ("destination.check_motherduck", true),
    ("destination.run_test_step", true),
];

/// Whether the contract marks `action` as idempotent. `false` for an action
/// the contract does not list.
pub fn is_idempotent(action: &str) -> bool {
    ACTIONS
        .iter()
        .any(|(name, idempotent)| *name == action && *idempotent)
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use super::*;
    use crate::metrics::KNOWN_ACTIONS;

    #[test]
    fn test_is_idempotent() {
        let cases = [
            ("source.get_schemas", true),
            ("cdc.get_status", true),
            ("destination.run_test_step", true),
            ("webhook.create", false),
            ("webhook.sync_events", false),
            ("webhook.delete", false),
            ("webhook.inputs_updated", false),
            ("cdc.setup_resources", false),
            ("cdc.cleanup_resources", false),
            ("cdc.recreate_stream", false),
            ("cdc.alter_tables", false),
            ("source.a_future_action", false),
            ("health", false),
            ("", false),
            (LIST_ACTIONS_SCOPE, false),
        ];
        for (action, expected) in cases {
            assert_eq!(is_idempotent(action), expected, "{action}");
        }
    }

    #[test]
    fn test_every_contract_action_has_a_metric_label() {
        for (action, _) in ACTIONS {
            assert!(KNOWN_ACTIONS.contains(&action), "{action}");
        }
    }

    /// The idempotency of each action in `contract.py`, read from lines such
    /// as `ConnectorAction.WEBHOOK_CREATE: _spec(20, idempotent=False),` and
    /// `WEBHOOK_CREATE = "webhook.create"`.
    fn python_contract(source: &str) -> HashMap<String, bool> {
        let mut names = HashMap::new();
        for line in source.lines().map(str::trim) {
            if let Some((constant, value)) = line.split_once(" = \"") {
                if let Some(value) = value.strip_suffix('"') {
                    names.insert(constant.to_string(), value.to_string());
                }
            }
        }
        let mut actions = HashMap::new();
        for line in source.lines().map(str::trim) {
            let Some(rest) = line.strip_prefix("ConnectorAction.") else {
                continue;
            };
            let Some((constant, spec)) = rest.split_once(':') else {
                continue;
            };
            let idempotent = if spec.contains("idempotent=True") {
                true
            } else if spec.contains("idempotent=False") {
                false
            } else {
                continue;
            };
            let name = names
                .get(constant)
                .unwrap_or_else(|| panic!("no value for ConnectorAction.{constant}"));
            actions.insert(name.clone(), idempotent);
        }
        actions
    }

    #[test]
    fn test_python_contract_parser() {
        let source = r#"
    WEBHOOK_CREATE = "webhook.create"
    CDC_GET_STATUS = "cdc.get_status"
        ConnectorAction.WEBHOOK_CREATE: _spec(20, idempotent=False),
        ConnectorAction.CDC_GET_STATUS: _spec(20, idempotent=True),
"#;
        assert_eq!(
            python_contract(source),
            HashMap::from([
                ("webhook.create".to_string(), false),
                ("cdc.get_status".to_string(), true),
            ])
        );
    }

    /// Fails when this table and `contract.py` disagree. The contract is not
    /// on every branch yet, so the check runs only where the file exists.
    #[test]
    fn test_matches_the_python_contract() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../products/warehouse_sources/backend/connector_gateway/contract.py"
        );
        let Ok(source) = std::fs::read_to_string(path) else {
            eprintln!("skipped: {path} does not exist on this branch");
            return;
        };
        let expected: HashMap<String, bool> = ACTIONS
            .iter()
            .map(|(name, idempotent)| (name.to_string(), *idempotent))
            .collect();
        assert_eq!(python_contract(&source), expected);
    }
}
