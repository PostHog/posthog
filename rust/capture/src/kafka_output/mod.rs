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

pub use settings::{CHECK_VAR, FALLBACK_BROKERS_VAR};

pub async fn build(
    config: &Config,
    producer_configs: &HashMap<ProducerName, ProducerConfig>,
    liveness: Option<lifecycle::Handle>,
) -> anyhow::Result<(Output, ProducerRegistry)> {
    let primary = primary_table(config)?;
    let fallback = Fallback::resolve(config, producer_configs)?;
    let producers = start_producers(&primary, &fallback, producer_configs, liveness)?;
    run_boot_checks(&fallback, |name| producers.get(*name)).await?;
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

    let active_producers = primary.producers();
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
    use super::test_support::env;
    use super::*;
    use rstest::rstest;

    const MOCK_CLUSTER: &str = "<mock cluster>";

    fn config(mode: &str, check: &str) -> Config {
        envconfig::Envconfig::init_from_hashmap(&env(&[
            ("REDIS_URL", "redis://localhost:6379/"),
            ("CAPTURE_MODE", mode),
            (CHECK_VAR, check),
        ]))
        .unwrap()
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

        let (_, producers) = build(&config(mode, "bogus"), &producer_configs, None)
            .await
            .expect("other modes must boot whatever the fallback settings say");

        assert!(producers.contains(ProducerName::Ingestion));
        assert!(!producers.contains(ProducerName::Fallback));
    }
}
