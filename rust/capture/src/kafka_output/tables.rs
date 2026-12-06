use std::sync::Arc;

use crate::config::FallbackOutputsConfig;
use crate::producers::ProducerName;
use crate::sinks::registry::{OutputTable, OutputTarget};

pub(super) fn fallback_table(
    topics: &FallbackOutputsConfig,
    has_ai_overflow_lane: bool,
) -> OutputTable {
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

#[cfg(test)]
mod tests {
    use std::collections::HashSet;

    use super::*;
    use crate::kafka_output::test_support::fallback_config;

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
}
