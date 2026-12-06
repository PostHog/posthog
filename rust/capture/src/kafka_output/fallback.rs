use std::collections::HashMap;

use tracing::{error, warn};

use super::settings::{
    parse_arming, parse_check, CheckMode, ARMING_VAR, CHECK_VAR, FALLBACK_BROKERS_VAR,
};
use super::tables::fallback_table;
use crate::config::{CaptureMode, Config};
use crate::outputs::Target;
use crate::producers::{ProducerConfig, ProducerName};
use crate::sinks::registry::OutputTable;

pub(super) enum Fallback {
    NotApplicable,
    NotConfigured,
    Standby {
        check: CheckMode,
        table: Box<OutputTable>,
    },
    Active {
        table: Box<OutputTable>,
    },
}

impl Fallback {
    pub(super) fn resolve(
        config: &Config,
        producer_configs: &HashMap<ProducerName, ProducerConfig>,
    ) -> anyhow::Result<Self> {
        let arming = config.kafka_emergency_fallback.as_deref();
        let check = config.kafka_emergency_fallback_check.as_deref();
        if config.capture_mode != CaptureMode::Events {
            if [arming, check]
                .iter()
                .any(|v| v.is_some_and(|v| !v.is_empty()))
            {
                warn!(
                    capture_mode = config.capture_mode.as_tag(),
                    "{ARMING_VAR} and {CHECK_VAR} apply only to CAPTURE_MODE=events; ignored"
                );
            }
            return Ok(Self::NotApplicable);
        }
        let armed = parse_arming(arming)?;
        let check = parse_check(check)?;
        let Some(producer) = producer_configs.get(&ProducerName::Fallback) else {
            anyhow::ensure!(
                !armed,
                "{ARMING_VAR} is armed but {FALLBACK_BROKERS_VAR} is not set"
            );
            anyhow::ensure!(
                check == CheckMode::Warn,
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
        let table = Box::new(fallback_table(
            &config.fallback_outputs,
            config.capture_mode.has_ai_overflow_lane(),
        ));
        if armed {
            error!("{ARMING_VAR} is armed: capture-analytics publishes to the fallback cluster");
            return Ok(Self::Active { table });
        }
        Ok(Self::Standby { check, table })
    }

    pub(super) fn table(&self) -> Option<&OutputTable> {
        match self {
            Self::Standby { table, .. } | Self::Active { table } => Some(table),
            Self::NotApplicable | Self::NotConfigured => None,
        }
    }

    pub(super) fn active_target(&self) -> Target {
        match self {
            Self::NotApplicable | Self::NotConfigured | Self::Standby { .. } => Target::Primary,
            Self::Active { .. } => Target::Fallback,
        }
    }
}
