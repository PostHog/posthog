//! capture-analytics' emergency Kafka fallback. The idle fallback's topics
//! are checked on every boot, so a broken fallback shows up on an ordinary
//! deploy rather than in the emergency.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;

use metrics::gauge;
use tracing::{error, info, warn};

use crate::config::{CaptureMode, Config, FallbackOutputsConfig};
use crate::outputs::{record_active_target, Output, Target};
use crate::producers::{ProducerConfig, ProducerName, ProducerRegistry};
use crate::sinks::kafka::KafkaSink;
use crate::sinks::producer::KafkaProducer;
use crate::sinks::registry::{OutputTable, OutputTarget};

pub const CHECK_VAR: &str = "CAPTURE_ANALYTICS_KAFKA_EMERGENCY_FALLBACK_CHECK";
pub const FALLBACK_BROKERS_VAR: &str = "KAFKA_FALLBACK_PRODUCER_METADATA_BROKER_LIST";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum CheckMode {
    Warn,
    Strict,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct FallbackSettings {
    check: CheckMode,
}

impl FallbackSettings {
    fn from_config(config: &Config) -> anyhow::Result<Option<Self>> {
        let check = config.kafka_emergency_fallback_check.as_deref();
        if config.capture_mode != CaptureMode::Events {
            if check.is_some_and(|v| !v.is_empty()) {
                warn!(
                    capture_mode = config.capture_mode.as_tag(),
                    "{CHECK_VAR} applies only to CAPTURE_MODE=events; ignored"
                );
            }
            return Ok(None);
        }
        Ok(Some(Self {
            check: parse_check(check)?,
        }))
    }
}

fn parse_check(raw: Option<&str>) -> anyhow::Result<CheckMode> {
    match raw {
        None | Some("") | Some("warn") => Ok(CheckMode::Warn),
        Some("strict") => Ok(CheckMode::Strict),
        Some(other) => {
            anyhow::bail!(
                "invalid {CHECK_VAR}={other:?}: expected \"warn\" (default) or \"strict\""
            )
        }
    }
}

fn fallback_table(topics: &FallbackOutputsConfig, has_ai_overflow_lane: bool) -> OutputTable {
    let target = |topic: &String| OutputTarget {
        topic: Arc::from(topic.as_str()),
        producer: ProducerName::Fallback,
    };
    OutputTable {
        analytics_main: target(&topics.analytics_main_topic),
        analytics_overflow: target(&topics.analytics_overflow_topic),
        analytics_historical: target(&topics.analytics_historical_topic),
        session_replay_main: target(&topics.session_replay_main_topic),
        session_replay_overflow: target(&topics.session_replay_overflow_topic),
        client_warnings: target(&topics.client_warnings_topic),
        heatmaps: target(&topics.heatmaps_topic),
        dlq: target(&topics.dlq_topic),
        error_tracking: target(&topics.error_tracking_topic),
        ai_main: target(&topics.ai_main_topic),
        ai_overflow: target(&topics.ai_overflow_topic),
        has_ai_overflow_lane,
        custom_producer: ProducerName::Fallback,
    }
}

enum Fallback {
    NotApplicable,
    NotConfigured,
    Configured {
        settings: FallbackSettings,
        table: Box<OutputTable>,
    },
}

impl Fallback {
    fn resolve(
        config: &Config,
        producer_configs: &HashMap<ProducerName, ProducerConfig>,
    ) -> anyhow::Result<Self> {
        let Some(settings) = FallbackSettings::from_config(config)? else {
            return Ok(Self::NotApplicable);
        };
        let Some(producer) = producer_configs.get(&ProducerName::Fallback) else {
            anyhow::ensure!(
                settings.check == CheckMode::Warn,
                "{CHECK_VAR}=strict but {FALLBACK_BROKERS_VAR} is not set"
            );
            return Ok(Self::NotConfigured);
        };
        // A topic check names its topic, so a producer that may auto-create
        // topics would create a missing one and then pass.
        anyhow::ensure!(
            !producer.allow_auto_create_topics,
            "the fallback topic checks could create missing topics; set \
             KAFKA_FALLBACK_PRODUCER_ALLOW_AUTO_CREATE_TOPICS=false"
        );
        let table = fallback_table(
            &config.fallback_outputs,
            config.capture_mode.has_ai_overflow_lane(),
        );
        table.check_complete().context("fallback outputs")?;
        Ok(Self::Configured {
            settings,
            table: Box::new(table),
        })
    }

    fn producers(&self) -> HashSet<ProducerName> {
        match self {
            Self::Configured { table, .. } => table.producers(),
            Self::NotApplicable | Self::NotConfigured => HashSet::new(),
        }
    }

    async fn check_at_boot(&self, producers: &ProducerRegistry) -> anyhow::Result<()> {
        let Self::Configured { settings, table } = self else {
            return Ok(());
        };
        let table = table.map_producers(|name| producers.get(*name));
        run_boot_checks(&table, *settings).await
    }
}

pub async fn build_kafka_output(
    config: &Config,
    producer_configs: &HashMap<ProducerName, ProducerConfig>,
    liveness: Option<lifecycle::Handle>,
) -> anyhow::Result<(Output, ProducerRegistry)> {
    // Runs before any producer connects, so a blank topic refuses boot
    // immediately instead of after a broker connect attempt.
    let primary = OutputTable::new(&config.outputs, config.capture_mode.has_ai_overflow_lane());
    if config.outputs_completeness_check_enabled {
        primary.check_complete()?;
    } else {
        info!("outputs completeness check disabled; a blank output topic will fail at first produce instead of at boot");
    }

    let fallback = Fallback::resolve(config, producer_configs)?;
    let used: HashSet<ProducerName> = primary
        .producers()
        .union(&fallback.producers())
        .copied()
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

    let live_producers = primary.producers();
    let liveness = liveness
        .map(|handle| {
            live_producers
                .iter()
                .map(|&name| (name, handle.clone()))
                .collect()
        })
        .unwrap_or_default();
    let producers = ProducerRegistry::build(&producer_configs, liveness)
        .context("failed to start Kafka producers")?;

    fallback.check_at_boot(&producers).await?;
    let output = Output::single(KafkaSink::new(
        primary.map_producers(|name| producers.get(*name)),
        config.replay_envelope_compression,
    ));
    record_active_target(Target::Primary);
    Ok((output, producers))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OnCheckFailure {
    Warn,
    RefuseBoot,
}

fn on_check_failure(target: Target, settings: FallbackSettings) -> OnCheckFailure {
    match (target, settings.check) {
        (Target::Fallback, CheckMode::Strict) => OnCheckFailure::RefuseBoot,
        (Target::Fallback, CheckMode::Warn) | (Target::Primary, _) => OnCheckFailure::Warn,
    }
}

const OUTPUT_TOPIC_READY: &str = "capture_kafka_output_topic_ready";

const TOPIC_CHECK_TIMEOUT: Duration = Duration::from_secs(10);

async fn run_boot_checks<P: KafkaProducer + 'static>(
    fallback: &OutputTable<Arc<P>>,
    settings: FallbackSettings,
) -> anyhow::Result<()> {
    check_target(fallback, Target::Fallback, settings).await
}

async fn check_target<P: KafkaProducer + 'static>(
    table: &OutputTable<Arc<P>>,
    target: Target,
    settings: FallbackSettings,
) -> anyhow::Result<()> {
    let failures = table
        .check_analytics_family_topics(TOPIC_CHECK_TIMEOUT)
        .await;
    for output in table.analytics_family_targets() {
        let ready = !failures.iter().any(|failure| failure.topic == output.topic);
        gauge!(OUTPUT_TOPIC_READY, "target" => target.as_str(), "topic" => output.topic.to_string())
            .set(if ready { 1.0 } else { 0.0 });
    }
    if failures.is_empty() {
        return Ok(());
    }

    let message = format!(
        "{} target failed its topic check: {}",
        target.as_str(),
        failures
            .iter()
            .map(|f| format!("topic {:?}: {}", f.topic, f.error))
            .collect::<Vec<_>>()
            .join("; ")
    );
    match on_check_failure(target, settings) {
        OnCheckFailure::Warn => error!("{message}"),
        OnCheckFailure::RefuseBoot => anyhow::bail!(message),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sinks::producer::MockKafkaProducer;
    use rstest::rstest;

    fn fallback_config(pairs: &[(&str, &str)]) -> FallbackOutputsConfig {
        envconfig::Envconfig::init_from_hashmap(&env(pairs)).unwrap()
    }

    const MOCK_CLUSTER: &str = "<mock cluster>";

    fn env(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect()
    }

    #[rstest]
    #[case(None, CheckMode::Warn)]
    #[case(Some(""), CheckMode::Warn)]
    #[case(Some("warn"), CheckMode::Warn)]
    #[case(Some("strict"), CheckMode::Strict)]
    fn check_mode_defaults_to_warn(#[case] raw: Option<&str>, #[case] mode: CheckMode) {
        assert_eq!(parse_check(raw).unwrap(), mode);
    }

    #[test]
    fn unknown_check_mode_refuses_boot() {
        let err = parse_check(Some("STRICT")).unwrap_err().to_string();
        assert!(err.contains(CHECK_VAR), "{err}");
    }

    fn config(mode: &str, check: &str) -> Config {
        envconfig::Envconfig::init_from_hashmap(&env(&[
            ("REDIS_URL", "redis://localhost:6379/"),
            ("CAPTURE_MODE", mode),
            (CHECK_VAR, check),
        ]))
        .unwrap()
    }

    #[test]
    fn settings_read_the_check_variable_on_events_pods() {
        let settings = FallbackSettings::from_config(&config("events", "strict"))
            .unwrap()
            .unwrap();
        assert_eq!(settings.check, CheckMode::Strict);

        assert!(FallbackSettings::from_config(&config("events", "bogus")).is_err());
    }

    #[rstest]
    #[case("recordings")]
    #[case("ai")]
    #[case("import")]
    fn other_modes_never_parse_the_fallback_settings(#[case] mode: &str) {
        assert_eq!(
            FallbackSettings::from_config(&config(mode, "bogus")).unwrap(),
            None
        );
    }

    #[rstest]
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
    #[case::a_blank_fallback_topic(
        &[("CAPTURE_OUTPUT_HEATMAPS_FALLBACK_TOPIC", "")],
        &[(FALLBACK_BROKERS_VAR, MOCK_CLUSTER)],
        "fallback outputs"
    )]
    #[tokio::test]
    async fn build_kafka_output_refuses_boot(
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

        let err = build_kafka_output(&config, &producer_configs, None)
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

        let (_, producers) = build_kafka_output(&config(mode, "bogus"), &producer_configs, None)
            .await
            .expect("other modes must boot whatever the fallback settings say");

        assert!(producers.contains(ProducerName::Ingestion));
        assert!(!producers.contains(ProducerName::Fallback));
    }

    #[test]
    fn the_fallback_table_uses_only_the_fallback_producer() {
        let fallback = fallback_table(
            &fallback_config(&[("CAPTURE_OUTPUT_DLQ_FALLBACK_TOPIC", "ws_dlq")]),
            true,
        );

        assert_eq!(&*fallback.dlq.topic, "ws_dlq");
        assert_eq!(&*fallback.analytics_main.topic, "events_plugin_ingestion");
        assert_eq!(
            fallback.producers(),
            HashSet::from([ProducerName::Fallback])
        );
    }

    #[rstest]
    #[case::warn(Target::Fallback, CheckMode::Warn, OnCheckFailure::Warn)]
    #[case::strict(Target::Fallback, CheckMode::Strict, OnCheckFailure::RefuseBoot)]
    fn check_failure_matrix(
        #[case] target: Target,
        #[case] check: CheckMode,
        #[case] expected: OnCheckFailure,
    ) {
        assert_eq!(
            on_check_failure(target, FallbackSettings { check }),
            expected
        );
    }

    async fn check(missing_topics: &[&str], check: CheckMode) -> anyhow::Result<()> {
        let producer =
            Arc::new(MockKafkaProducer::new().with_missing_topics(missing_topics.iter().copied()));
        let fallback =
            fallback_table(&fallback_config(&[]), true).map_producers(|_| Arc::clone(&producer));
        run_boot_checks(&fallback, FallbackSettings { check }).await
    }

    #[rstest]
    #[case::warn(CheckMode::Warn, true)]
    #[case::strict(CheckMode::Strict, false)]
    #[tokio::test]
    async fn a_missing_fallback_topic_warns_or_refuses_boot(
        #[case] mode: CheckMode,
        #[case] boots: bool,
    ) {
        let result = check(&["heatmaps_ingestion"], mode).await;

        assert_eq!(result.is_ok(), boots, "{result:?}");
        if let Err(err) = result {
            let err = err.to_string();
            assert!(
                err.contains("fallback") && err.contains("\"heatmaps_ingestion\""),
                "{err}"
            );
        }
    }

    #[rstest]
    #[case(CheckMode::Warn)]
    #[case(CheckMode::Strict)]
    #[tokio::test]
    async fn a_complete_fallback_passes_every_mode(#[case] mode: CheckMode) {
        check(&[], mode).await.unwrap();
    }

    #[tokio::test]
    async fn the_topic_gauge_marks_only_the_failing_output() {
        let recorder = metrics_util::debugging::DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        check(&["heatmaps_ingestion"], CheckMode::Warn)
            .await
            .unwrap();

        let mut not_ready: Vec<(String, f64)> = snapshotter
            .snapshot()
            .into_vec()
            .into_iter()
            .filter(|(key, ..)| key.key().name() == OUTPUT_TOPIC_READY)
            .map(|(key, _, _, value)| {
                let output = key
                    .key()
                    .labels()
                    .find(|label| label.key() == "topic")
                    .unwrap()
                    .value()
                    .to_string();
                let metrics_util::debugging::DebugValue::Gauge(value) = value else {
                    panic!("{OUTPUT_TOPIC_READY} is a gauge");
                };
                (output, value.into_inner())
            })
            .filter(|(_, value)| *value == 0.0)
            .collect();
        not_ready.sort_by(|a, b| a.0.cmp(&b.0));

        assert_eq!(not_ready, vec![("heatmaps_ingestion".to_string(), 0.0)]);
    }
}
