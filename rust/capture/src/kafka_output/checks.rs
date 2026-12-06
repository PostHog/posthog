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

pub(super) async fn run_boot_checks<P: KafkaProducer + 'static>(
    fallback: &Fallback,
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
    use rstest::rstest;

    async fn check(missing_topics: &[&str], check: CheckMode) -> anyhow::Result<()> {
        let producer =
            Arc::new(MockKafkaProducer::new().with_missing_topics(missing_topics.iter().copied()));
        let fallback = Fallback::Standby {
            check,
            table: Box::new(fallback_table(&fallback_config(&[]), true)),
        };
        run_boot_checks(&fallback, |_| Arc::clone(&producer)).await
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
