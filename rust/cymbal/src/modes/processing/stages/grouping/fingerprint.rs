use std::collections::HashMap;

use serde_json::Value;
use sha2::{Digest, Sha512};
use uuid::Uuid;

use crate::{
    error::{contain_failure, UnhandledError},
    fingerprinting::{Fingerprint, FingerprintVersion},
    issue_resolution::IssueFingerprintOverride,
    metric_consts::{FINGERPRINT_GENERATOR_OPERATOR, FINGERPRINT_LEGACY_VERSION_USED},
    modes::processing::normalization::legacy_wire_order,
    modes::processing::rules::grouping::evaluate_grouping_rules,
    stages::grouping::GroupingStage,
    types::{
        exception_event::{
            ExceptionEvent, Fingerprinted, PipelineItem, Resolved, SelectedFingerprint,
        },
        ExceptionList,
    },
};

#[derive(Clone, Default)]
pub struct FingerprintGenerator;

impl FingerprintGenerator {
    pub async fn execute(
        &self,
        item: PipelineItem<Resolved>,
        ctx: GroupingStage,
    ) -> Result<PipelineItem<Fingerprinted>, UnhandledError> {
        match item {
            Err(error) => Ok(Err(error)),
            Ok(event) => contain_failure(self.name(), self.generate(event, ctx).await),
        }
    }

    async fn generate(
        &self,
        mut input: ExceptionEvent<Resolved>,
        ctx: GroupingStage,
    ) -> Result<ExceptionEvent<Fingerprinted>, UnhandledError> {
        // Selection order:
        // 1. Existing input fingerprint wins and is marked manual.
        // 2. Matching grouping rule wins and is marked custom.
        // 3. Automatic versions use the newest already-saved fingerprint, or the newest version.
        // Manual and rule fingerprints intentionally do not set a fingerprint version.
        if let Some(client_fingerprint) = input.client_fingerprint() {
            let fingerprint = manual_fingerprint(client_fingerprint);
            return Ok(input.into_fingerprinted(fingerprint));
        }

        // Serializing the event to JSON is only needed when the team has grouping rules, so
        // defer it: `evaluate_grouping_rules` invokes this closure only when rules exist.
        let matched_rule =
            evaluate_grouping_rules(&ctx.connection, input.team_id(), &ctx.team_manager, || {
                Ok(input.grouping_rule_properties())
            })
            .await?;

        if let Some(rule) = matched_rule {
            return Ok(input.into_fingerprinted(SelectedFingerprint::custom(rule.id)));
        }

        // Legacy fingerprint versions keep issues keyed before wire-order
        // normalization addressable. They hash the event's pre-flip order:
        // the re-resolved snapshot while normalization still reorders this
        // SDK's payloads (byte-exact, covers resolution reshaping), or a
        // reconstruction by re-applying the SDK's reversal once the SDK has
        // flipped and only the canonical order arrives.
        let lib = input
            .properties()
            .get("$lib")
            .and_then(Value::as_str)
            .map(str::to_string);
        let legacy_list = input
            .take_legacy_order_resolved()
            .or_else(|| legacy_wire_order(lib.as_deref(), input.exception_list()));
        let (version, fingerprint) =
            select_automatic_fingerprint(&input, legacy_list.as_ref(), &ctx).await?;
        if version.is_legacy() {
            metrics::counter!(FINGERPRINT_LEGACY_VERSION_USED, "version" => version.as_str())
                .increment(1);
        }

        Ok(input.into_fingerprinted(SelectedFingerprint::automatic(version, fingerprint)))
    }

    pub fn name(&self) -> &'static str {
        FINGERPRINT_GENERATOR_OPERATOR
    }
}

fn manual_fingerprint(value: &str) -> SelectedFingerprint {
    // Hash the raw value so a long fingerprint keeps the key of its existing issue. A short
    // fingerprint is bound as Postgres text, which rejects NUL, so only that branch replaces it.
    let value = if value.len() > 64 {
        let mut hasher = Sha512::default();
        hasher.update(value);
        format!("{:x}", hasher.finalize())
    } else {
        value.replace('\u{0000}', "\u{FFFD}")
    };
    SelectedFingerprint::manual(value)
}

// Walks versions newest-first and keeps the first fingerprint that already maps to an issue,
// falling back to the newest (canonical) version for new issues. Legacy versions hash the
// pre-flip order and participate only in matching: `all()` orders them below the canonical
// versions, so they can never be the fallback that creates a new issue.
async fn select_automatic_fingerprint(
    input: &ExceptionEvent<Resolved>,
    legacy_list: Option<&ExceptionList>,
    ctx: &GroupingStage,
) -> Result<(FingerprintVersion, Fingerprint), UnhandledError> {
    let lib = input.properties().get("$lib").and_then(Value::as_str);
    let fingerprints = FingerprintVersion::all()
        .iter()
        .filter_map(|version| {
            let list = if version.is_legacy() {
                legacy_list?
            } else {
                input.exception_list()
            };
            Some((*version, version.compute_for_lib(list, lib)))
        })
        .collect::<Vec<_>>();
    let newest = fingerprints
        .last()
        .cloned()
        .ok_or_else(|| UnhandledError::Other("No fingerprint algorithms registered".into()))?;

    // Cache pass: collect known hits without short-circuiting — a cached hit
    // for an older version must not outrank a newer version whose row exists
    // in Postgres but is not in this worker's cache.
    // Never look up or match an existing issue through a fingerprint derived
    // from exception type(s) alone.
    let mut known: HashMap<String, Uuid> = HashMap::new();
    let mut uncached: Vec<String> = Vec::new();
    for (_, fingerprint) in fingerprints.iter() {
        if fingerprint.is_exception_type_only() {
            continue;
        }
        let cache_key = (input.team_id(), fingerprint.value.clone());
        match ctx.issue_cache.get(&cache_key).await {
            Some(issue_id) => {
                known.insert(fingerprint.value.clone(), issue_id);
            }
            None => uncached.push(fingerprint.value.clone()),
        }
    }

    // Hot path: the newest version is a known hit, so nothing can outrank it.
    if !newest.1.is_exception_type_only() && known.contains_key(&newest.1.value) {
        return Ok(newest);
    }

    // One round-trip for every candidate value the cache didn't know, instead
    // of one sequential lookup per version. Preference order is applied to the
    // merged cache + DB result set below.
    if !uncached.is_empty() {
        for record in
            IssueFingerprintOverride::load_many(&ctx.connection, input.team_id(), &uncached).await?
        {
            ctx.issue_cache
                .insert(
                    (input.team_id(), record.fingerprint.clone()),
                    record.issue_id,
                )
                .await;
            known.insert(record.fingerprint, record.issue_id);
        }
    }

    for (version, fingerprint) in fingerprints.into_iter().rev() {
        if !fingerprint.is_exception_type_only() && known.contains_key(&fingerprint.value) {
            return Ok((version, fingerprint));
        }
    }

    Ok(newest)
}

#[cfg(test)]
mod tests {
    use sqlx::postgres::PgPoolOptions;

    use super::*;
    use crate::{
        teams::TeamManager,
        types::{exception_event::ResolvedMetadata, Exception, Stacktrace},
    };

    fn test_grouping_stage() -> GroupingStage {
        GroupingStage {
            connection: PgPoolOptions::new()
                .connect_lazy("postgres://postgres:postgres@127.0.0.1:1/posthog")
                .expect("lazy pool should parse"),
            team_manager: TeamManager {
                token_cache: moka::sync::Cache::new(1),
                assignment_rules: moka::sync::Cache::new(1),
                severity_rules: moka::sync::Cache::new(1),
                grouping_rules: moka::sync::Cache::new(1),
                suppression_rules: moka::sync::Cache::new(1),
                bypass_rules: moka::sync::Cache::new(1),
                group_type_indices: moka::sync::Cache::new(1),
                spike_detection_configs: moka::sync::Cache::new(1),
                rate_limit_settings: moka::sync::Cache::new(1),
            },
            issue_cache: moka::future::Cache::new(16),
        }
    }

    #[test]
    fn hashes_long_client_fingerprints_before_replacing_null_bytes() {
        let raw = format!("{}\u{0000}", "a".repeat(64));
        let expected = format!("{:x}", Sha512::digest(raw.as_bytes()));

        assert_eq!(manual_fingerprint(&raw).value(), expected);
    }

    #[tokio::test]
    async fn does_not_match_existing_issue_for_exception_type_only_fingerprint() {
        let ctx = test_grouping_stage();
        let exception_list: ExceptionList = vec![Exception {
            exception_id: None,
            exception_type: "TypeError".to_string(),
            exception_message: String::new(),
            mechanism: Default::default(),
            module: Default::default(),
            thread_id: None,
            stack: Some(Stacktrace::Resolved { frames: vec![] }),
        }]
        .into();

        let input = ExceptionEvent {
            uuid: Uuid::new_v4(),
            team_id: 1,
            timestamp: "2026-01-01T00:00:00Z".to_string(),
            exception_list: exception_list.clone(),
            debug_images: vec![],
            props: HashMap::new(),
            proposed_issue_name: None,
            proposed_issue_description: None,
            proposed_issue_severity: None,
            state: Resolved {
                metadata: ResolvedMetadata {
                    sources: exception_list.get_unique_sources(),
                    types: exception_list.get_unique_types(),
                    messages: exception_list.get_unique_messages(),
                    functions: exception_list.get_unique_functions(),
                    handled: exception_list.get_is_handled(),
                    release: None,
                },
                client_fingerprint: None,
                legacy_order_resolved: None,
            },
        };

        let result = select_automatic_fingerprint(&input, None, &ctx).await;
        let (version, _fp) = result.expect(
            "exception-type-only fingerprint must not query/match existing issues in Postgres",
        );
        assert_eq!(version, FingerprintVersion::V2);
    }
}
