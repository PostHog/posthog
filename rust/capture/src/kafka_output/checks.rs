use std::sync::Arc;
use std::time::Duration;

use metrics::gauge;
use tracing::error;

use super::fallback::Fallback;
use super::settings::CheckMode;
use crate::outputs::Target;
use crate::producers::ProducerName;
use crate::sinks::producer::KafkaProducer;
use crate::sinks::registry::OutputTable;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OnCheckFailure {
    Warn,
    RefuseBoot,
}

const OUTPUT_TOPIC_READY: &str = "capture_kafka_output_topic_ready";

const TOPIC_CHECK_TIMEOUT: Duration = Duration::from_secs(10);

/// While armed, the idle primary only warns: arming means its cluster is
/// degraded, and its failure must not block the switch.
pub(super) async fn run_boot_checks<P: KafkaProducer + 'static>(
    fallback: &Fallback,
    primary: &OutputTable,
    producer: impl Fn(&ProducerName) -> Arc<P>,
) -> anyhow::Result<()> {
    match fallback {
        Fallback::NotApplicable | Fallback::NotConfigured => Ok(()),
        Fallback::Standby { check, table } => {
            let on_failure = match check {
                CheckMode::Warn => OnCheckFailure::Warn,
                CheckMode::Strict => OnCheckFailure::RefuseBoot,
            };
            check_target(&table.map_producers(producer), Target::Fallback, on_failure).await
        }
        Fallback::Active { table } => {
            let primary = primary.map_producers(&producer);
            check_target(&primary, Target::Primary, OnCheckFailure::Warn).await?;
            let fallback = table.map_producers(&producer);
            check_target(&fallback, Target::Fallback, OnCheckFailure::RefuseBoot).await
        }
    }
}

async fn check_target<P: KafkaProducer + 'static>(
    table: &OutputTable<Arc<P>>,
    target: Target,
    on_failure: OnCheckFailure,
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
    match on_failure {
        OnCheckFailure::Warn => error!("{message}"),
        OnCheckFailure::RefuseBoot => anyhow::bail!(message),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::kafka_output::tables::fallback_table;
    use crate::kafka_output::test_support::fallback_config;
    use crate::sinks::producer::MockKafkaProducer;
    use crate::sinks::registry::test_outputs;
    use rstest::rstest;

    struct Missing<'a> {
        on_primary: &'a [&'a str],
        on_fallback: &'a [&'a str],
    }

    fn missing_on_fallback<'a>(topics: &'a [&'a str]) -> Missing<'a> {
        Missing {
            on_primary: &[],
            on_fallback: topics,
        }
    }

    async fn check(missing: Missing<'_>, armed: bool, check: CheckMode) -> anyhow::Result<()> {
        let cluster = |topics: &[&str]| {
            Arc::new(MockKafkaProducer::new().with_missing_topics(topics.iter().copied()))
        };
        let (primary_producer, fallback_producer) =
            (cluster(missing.on_primary), cluster(missing.on_fallback));
        let table = Box::new(fallback_table(&fallback_config(&[]), true));
        let fallback = if armed {
            Fallback::Active { table }
        } else {
            Fallback::Standby { check, table }
        };
        run_boot_checks(&fallback, &test_outputs(), |name| match name {
            ProducerName::Ingestion => Arc::clone(&primary_producer),
            ProducerName::Fallback => Arc::clone(&fallback_producer),
        })
        .await
    }

    #[rstest]
    #[case::idle_warn(false, CheckMode::Warn, true)]
    #[case::idle_strict(false, CheckMode::Strict, false)]
    #[case::armed_warn(true, CheckMode::Warn, false)]
    #[case::armed_strict(true, CheckMode::Strict, false)]
    #[tokio::test]
    async fn a_missing_fallback_topic_warns_or_refuses_boot(
        #[case] armed: bool,
        #[case] mode: CheckMode,
        #[case] boots: bool,
    ) {
        let result = check(missing_on_fallback(&["heatmaps_ingestion"]), armed, mode).await;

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
    #[case(false, CheckMode::Warn)]
    #[case(false, CheckMode::Strict)]
    #[case(true, CheckMode::Warn)]
    #[case(true, CheckMode::Strict)]
    #[tokio::test]
    async fn a_complete_fallback_passes_every_mode(#[case] armed: bool, #[case] mode: CheckMode) {
        check(missing_on_fallback(&[]), armed, mode).await.unwrap();
    }

    #[tokio::test]
    async fn a_missing_topic_on_the_idle_primary_does_not_block_the_switch() {
        let missing = Missing {
            on_primary: &["events_plugin_ingestion", "heatmaps"],
            on_fallback: &[],
        };

        check(missing, true, CheckMode::Strict).await.unwrap();
    }

    #[tokio::test]
    async fn the_topic_gauge_marks_only_the_failing_output() {
        let recorder = metrics_util::debugging::DebuggingRecorder::new();
        let snapshotter = recorder.snapshotter();
        let _guard = metrics::set_default_local_recorder(&recorder);

        check(
            missing_on_fallback(&["heatmaps_ingestion"]),
            false,
            CheckMode::Warn,
        )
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
