//! Builds capture's Kafka output, including capture-analytics' emergency
//! fallback. The idle fallback's topics are checked on every boot, so a broken
//! fallback shows up on an ordinary deploy rather than in the emergency.

mod checks;
mod fallback;
mod settings;
mod tables;

use std::collections::{HashMap, HashSet};

use anyhow::Context;
use tracing::info;

use crate::config::{Config, EnvelopeCompression};
use crate::outputs::{record_active_target, Output};
use crate::producers::{ProducerConfig, ProducerName, ProducerRegistry};
use crate::sinks::kafka::KafkaSink;
use crate::sinks::registry::OutputTable;
use checks::run_boot_checks;
use fallback::Fallback;

pub use settings::{ARMING_VALUE, ARMING_VAR, CHECK_VAR, FALLBACK_BROKERS_VAR};

pub async fn build(
    config: &Config,
    producer_configs: &HashMap<ProducerName, ProducerConfig>,
    liveness: Option<lifecycle::Handle>,
) -> anyhow::Result<(Output, ProducerRegistry)> {
    let primary = primary_table(config)?;
    let fallback = Fallback::resolve(config, producer_configs)?;
    let producers = start_producers(&primary, &fallback, producer_configs, liveness)?;
    run_boot_checks(&fallback, &primary, |name| producers.get(*name)).await?;
    let output = select_output(
        &primary,
        &fallback,
        &producers,
        config.replay_envelope_compression,
    );
    Ok((output, producers))
}

/// Runs before any producer connects, so a blank topic refuses boot
/// immediately instead of after a broker connect attempt.
fn primary_table(config: &Config) -> anyhow::Result<OutputTable> {
    let primary = OutputTable::new(&config.outputs, config.capture_mode.has_ai_overflow_lane());
    if config.outputs_completeness_check_enabled {
        primary.check_complete()?;
    } else {
        info!("outputs completeness check disabled; a blank output topic will fail at first produce instead of at boot");
    }
    Ok(primary)
}

fn start_producers(
    primary: &OutputTable,
    fallback: &Fallback,
    producer_configs: &HashMap<ProducerName, ProducerConfig>,
    liveness: Option<lifecycle::Handle>,
) -> anyhow::Result<ProducerRegistry> {
    let used: HashSet<ProducerName> = std::iter::once(primary)
        .chain(fallback.table())
        .flat_map(OutputTable::producers)
        .collect();
    for name in &used {
        anyhow::ensure!(
            producer_configs.contains_key(name),
            "an output publishes through producer {}, which is not configured",
            name.as_str()
        );
    }
    let producer_configs: HashMap<ProducerName, ProducerConfig> = producer_configs
        .iter()
        .filter(|(name, _)| used.contains(name))
        .map(|(name, config)| (*name, config.clone()))
        .collect();

    let active_producers = match fallback {
        Fallback::Active { table } => table.producers(),
        Fallback::NotApplicable | Fallback::NotConfigured | Fallback::Standby { .. } => {
            primary.producers()
        }
    };
    let liveness = liveness
        .map(|handle| {
            active_producers
                .iter()
                .map(|&name| (name, handle.clone()))
                .collect()
        })
        .unwrap_or_default();
    ProducerRegistry::build(&producer_configs, liveness).context("failed to start Kafka producers")
}

fn select_output(
    primary: &OutputTable,
    fallback: &Fallback,
    producers: &ProducerRegistry,
    compression: EnvelopeCompression,
) -> Output {
    let sink = |table: &OutputTable| {
        Output::single(KafkaSink::new(
            table.map_producers(|name| producers.get(*name)),
            compression,
        ))
    };
    let active = fallback.active_target();
    let output = match fallback.table() {
        None => sink(primary),
        Some(table) => Output::select(sink(primary), sink(table), active),
    };
    record_active_target(active);
    output
}

#[cfg(test)]
mod test_support {
    use std::collections::HashMap;

    use crate::config::FallbackOutputsConfig;

    pub fn env(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    pub fn fallback_config(pairs: &[(&str, &str)]) -> FallbackOutputsConfig {
        envconfig::Envconfig::init_from_hashmap(&env(pairs)).unwrap()
    }
}

#[cfg(test)]
mod tests {
    use super::tables::fallback_table;
    use super::test_support::{env, fallback_config};
    use super::*;
    use crate::ordering::OrderingGuarantee;
    use crate::outputs::{PreparedEvent, PublishPrepared, Target};
    use crate::pipeline::Address;
    use crate::sinks::kafka::KafkaSinkBase;
    use crate::sinks::producer::MockKafkaProducer;
    use crate::sinks::registry::test_outputs;
    use rstest::rstest;

    const MOCK_CLUSTER: &str = "<mock cluster>";

    fn config(mode: &str, arming: &str, check: &str) -> Config {
        envconfig::Envconfig::init_from_hashmap(&env(&[
            ("REDIS_URL", "redis://localhost:6379/"),
            ("CAPTURE_MODE", mode),
            (ARMING_VAR, arming),
            (CHECK_VAR, check),
        ]))
        .unwrap()
    }

    #[rstest]
    #[case::armed_without_a_cluster(&[(ARMING_VAR, ARMING_VALUE)], &[], FALLBACK_BROKERS_VAR)]
    #[case::strict_without_a_cluster(
        &[(CHECK_VAR, "strict")],
        &[],
        FALLBACK_BROKERS_VAR
    )]
    #[case::an_output_on_an_unconfigured_fallback(
        &[("CAPTURE_OUTPUT_HEATMAPS_PRODUCER", "FALLBACK")],
        &[],
        "producer FALLBACK, which is not configured"
    )]
    #[case::a_fallback_that_can_create_topics(
        &[],
        &[(FALLBACK_BROKERS_VAR, MOCK_CLUSTER), ("KAFKA_FALLBACK_PRODUCER_ALLOW_AUTO_CREATE_TOPICS", "true")],
        "ALLOW_AUTO_CREATE_TOPICS=false"
    )]
    #[tokio::test]
    async fn build_refuses_boot(
        #[case] config_vars: &[(&str, &str)],
        #[case] producer_vars: &[(&str, &str)],
        #[case] expected: &str,
    ) {
        let cluster = rdkafka::mocking::MockCluster::new(1).unwrap();
        let brokers = cluster.bootstrap_servers();
        let producer_env: HashMap<String, String> = producer_vars
            .iter()
            .map(|(k, v)| (k.to_string(), v.replace(MOCK_CLUSTER, &brokers)))
            .collect();
        let producer_configs = crate::producers::load_all(&producer_env).unwrap();
        let mut config_env = env(&[
            ("REDIS_URL", "redis://localhost:6379/"),
            ("CAPTURE_MODE", "events"),
        ]);
        config_env.extend(env(config_vars));
        let config: Config = envconfig::Envconfig::init_from_hashmap(&config_env).unwrap();

        let err = build(&config, &producer_configs, None)
            .await
            .err()
            .expect("boot must be refused");

        assert!(format!("{err:#}").contains(expected), "{err:#}");
    }

    #[rstest]
    #[case("recordings")]
    #[case("ai")]
    #[case("import")]
    #[tokio::test]
    async fn other_modes_never_build_the_fallback_producer(#[case] mode: &str) {
        let producer_configs =
            crate::producers::load_all(&env(&[(FALLBACK_BROKERS_VAR, "127.0.0.1:1")])).unwrap();

        let config = config(mode, "not-the-sentinel", "bogus");
        let (_, producers) = build(&config, &producer_configs, None)
            .await
            .expect("other modes must boot whatever the fallback settings say");

        assert!(producers.contains(ProducerName::Ingestion));
        assert!(!producers.contains(ProducerName::Fallback));
    }

    struct RouteCase {
        address: Address,
        primary_topic: &'static str,
        fallback_topic: &'static str,
    }

    fn analytics_family_routes() -> Vec<RouteCase> {
        use crate::pipeline::{AiLane, AnalyticsLane, BasicLane, PipelineLane};
        let route = |address, primary_topic, fallback_topic| RouteCase {
            address,
            primary_topic,
            fallback_topic,
        };
        vec![
            route(
                Address::Lane(PipelineLane::Analytics(AnalyticsLane::Main)),
                "events_plugin_ingestion",
                "ws_events",
            ),
            route(
                Address::Lane(PipelineLane::Analytics(AnalyticsLane::Overflow)),
                "events_plugin_ingestion_overflow",
                "events_plugin_ingestion_overflow",
            ),
            route(
                Address::Lane(PipelineLane::Analytics(AnalyticsLane::Historical)),
                "events_plugin_ingestion_historical",
                "events_plugin_ingestion_historical",
            ),
            route(
                Address::Lane(PipelineLane::Heatmaps(BasicLane::Main)),
                "heatmaps",
                "heatmaps_ingestion",
            ),
            route(
                Address::Lane(PipelineLane::Warnings(BasicLane::Main)),
                "client_ingestion_warning",
                "ingestion-clientwarnings-main-1",
            ),
            route(
                Address::Lane(PipelineLane::ErrorTracking(BasicLane::Main)),
                "error_tracking_events",
                "ingestion-errortracking-main",
            ),
            route(
                Address::Lane(PipelineLane::Ai(AiLane::Main)),
                "ai_events",
                "ws_ai",
            ),
            route(
                Address::Lane(PipelineLane::Ai(AiLane::Overflow)),
                "ai_events_overflow",
                "events_plugin_ingestion_ai_overflow",
            ),
            route(Address::Dlq, "events_plugin_ingestion_dlq", "ws_dlq"),
            route(
                Address::Custom("admin_topic".to_string()),
                "admin_topic",
                "admin_topic",
            ),
        ]
    }

    #[rstest]
    #[case::normal(Target::Primary)]
    #[case::armed(Target::Fallback)]
    #[tokio::test]
    async fn every_address_publishes_to_the_active_targets_topic(#[case] active: Target) {
        let primary_table = test_outputs();
        let fallback_table = fallback_table(
            &fallback_config(&[
                ("CAPTURE_OUTPUT_ANALYTICS_MAIN_FALLBACK_TOPIC", "ws_events"),
                ("CAPTURE_OUTPUT_AI_MAIN_FALLBACK_TOPIC", "ws_ai"),
                ("CAPTURE_OUTPUT_DLQ_FALLBACK_TOPIC", "ws_dlq"),
            ]),
            true,
        );
        let (primary, fallback) = (MockKafkaProducer::new(), MockKafkaProducer::new());
        let output = Output::select(
            Output::single(KafkaSinkBase::with_producer(primary.clone(), primary_table)),
            Output::single(KafkaSinkBase::with_producer(
                fallback.clone(),
                fallback_table,
            )),
            active,
        );
        let cases = analytics_family_routes();
        let events = cases
            .iter()
            .map(|case| PreparedEvent {
                uuid: uuid::Uuid::now_v7(),
                address: case.address.clone(),
                partition_key: "token:user".to_string(),
                ordering: OrderingGuarantee::PerDistinctId,
                payload: bytes::Bytes::from_static(b"{}"),
                headers: common_types::CapturedEventHeaders {
                    token: Some("token".to_string()),
                    distinct_id: Some("user".to_string()),
                    session_id: None,
                    timestamp: None,
                    event: Some("event".to_string()),
                    uuid: None,
                    now: None,
                    force_disable_person_processing: None,
                    historical_migration: None,
                    skip_heatmap_processing: None,
                    dlq_reason: None,
                    dlq_step: None,
                    dlq_timestamp: None,
                    content_encoding: None,
                    legacy_property_splice: None,
                },
            })
            .collect();

        output.publish_prepared(events).await;

        let (active_producer, idle_producer) = match active {
            Target::Primary => (&primary, &fallback),
            Target::Fallback => (&fallback, &primary),
        };
        let topics: Vec<String> = active_producer
            .get_records()
            .iter()
            .map(|record| record.topic.to_string())
            .collect();
        let expected: Vec<&str> = cases
            .iter()
            .map(|case| match active {
                Target::Primary => case.primary_topic,
                Target::Fallback => case.fallback_topic,
            })
            .collect();
        assert_eq!(topics, expected);
        assert!(idle_producer.get_records().is_empty());
    }
}
