//! What the router needs before it serves: a gate that checks callers, and
//! the transport of its listener and of its channels to the workers.
//!
//! TLS follows the config only. With the certificate and key set the listener
//! serves TLS, and with the worker CA set the router dials workers over TLS;
//! without them both use plaintext, the phase 1 deployment inside the
//! cluster. A half-set TLS config is a startup error. The gate does not
//! depend on the transport: without token keys the router refuses to start,
//! unless `CONNECTOR_GATEWAY_INSECURE_DEV` is set for local development.

use std::sync::Arc;

use tokio_rustls::rustls::ServerConfig;
use tonic::transport::{Certificate, ClientTlsConfig};

use crate::auth::{TokenVerifier, MIN_KEY_BYTES};
use crate::config::Config;
use crate::gate::{CallGate, OpenGate, TokenGate};
use crate::pool::tls_uri;

/// The caller checks and the transport settings the router serves with.
pub struct Security {
    pub gate: Arc<dyn CallGate>,
    /// Whether `gate` verifies the token of every call and enforces the team
    /// caps. `false` only in insecure development mode without token keys.
    pub checks_callers: bool,
    /// `None` serves plaintext.
    pub server_tls: Option<Arc<ServerConfig>>,
    /// `None` dials workers in plaintext.
    pub worker_tls: Option<ClientTlsConfig>,
}

impl Security {
    pub fn from_config(config: &Config) -> Result<Self, String> {
        let (gate, checks_callers) = call_gate(config, config.connector_gateway_insecure_dev.0)?;
        Ok(Self {
            gate,
            checks_callers,
            server_tls: server_tls(config)?,
            worker_tls: worker_tls(config)?,
        })
    }
}

/// The gate that checks every call: the token check and the per-team cap.
/// With token keys it is always this gate, whatever the transport. The gate
/// that admits every call exists only in insecure development mode, and only
/// without token keys.
fn call_gate(config: &Config, insecure_dev: bool) -> Result<(Arc<dyn CallGate>, bool), String> {
    let keys = &config.connector_gateway_jwt_secrets;
    if !keys.is_empty() {
        if !keys.all_long_enough() {
            return Err(format!(
                "every key in CONNECTOR_GATEWAY_JWT_SECRETS must be at least {MIN_KEY_BYTES} bytes"
            ));
        }
        let gate = TokenGate::new(TokenVerifier::new(keys), Arc::new(config.team_limits()));
        return Ok((Arc::new(gate), true));
    }
    if insecure_dev {
        return Ok((Arc::new(OpenGate), false));
    }
    Err(
        "CONNECTOR_GATEWAY_JWT_SECRETS is required to verify callers; \
         set CONNECTOR_GATEWAY_INSECURE_DEV=1 only for local development"
            .to_string(),
    )
}

fn read(path: &str, what: &str) -> Result<Vec<u8>, String> {
    std::fs::read(path).map_err(|e| format!("cannot read {what} at {path}: {e}"))
}

/// TLS of the Flight listener: on with the certificate and key, plaintext
/// with neither.
fn server_tls(config: &Config) -> Result<Option<Arc<ServerConfig>>, String> {
    let cert = config.grpc_tls_cert_path.as_str();
    let key = config.grpc_tls_key_path.as_str();
    match (cert.is_empty(), key.is_empty()) {
        (true, true) => Ok(None),
        (false, false) => {
            let config = crate::tls::server_config(
                &read(cert, "the server certificate")?,
                &read(key, "the server key")?,
            )?;
            Ok(Some(config))
        }
        _ => Err("set both GRPC_TLS_CERT_PATH and GRPC_TLS_KEY_PATH, or neither".to_string()),
    }
}

/// TLS to the workers: on with the CA and the server name, plaintext with
/// neither.
fn worker_tls(config: &Config) -> Result<Option<ClientTlsConfig>, String> {
    let ca = config.worker_tls_ca_path.as_str();
    let name = config.worker_tls_server_name.as_str();
    match (ca.is_empty(), name.is_empty()) {
        (true, true) => Ok(None),
        (false, false) => {
            for url in config.static_worker_urls() {
                tls_uri(&url).map_err(|e| format!("WORKER_URLS: {e}"))?;
            }
            let ca = Certificate::from_pem(read(ca, "the worker CA bundle")?);
            Ok(Some(
                ClientTlsConfig::new()
                    .ca_certificate(ca)
                    .domain_name(name.to_string()),
            ))
        }
        _ => Err(
            "set both WORKER_TLS_CA_PATH and WORKER_TLS_SERVER_NAME, or neither: the router \
             dials workers by IP and checks this name on their certificates"
                .to_string(),
        ),
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use envconfig::Envconfig;

    use super::*;

    /// A token key of the length the router requires.
    const KEY: &str = "startup-test-key-of-32-bytes-ok!";

    fn config(pairs: &[(&str, &str)]) -> Config {
        let env: HashMap<String, String> = pairs
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        Config::init_from_hashmap(&env).unwrap()
    }

    fn startup_error(pairs: &[(&str, &str)]) -> String {
        match Security::from_config(&config(pairs)) {
            Ok(_) => panic!("{pairs:?} must not start"),
            Err(e) => e,
        }
    }

    /// A self-signed certificate and its key, written to `dir`.
    fn tls_files(dir: &std::path::Path) -> (String, String) {
        let key = rcgen::KeyPair::generate().unwrap();
        let cert = rcgen::CertificateParams::new(vec!["localhost".to_string()])
            .unwrap()
            .self_signed(&key)
            .unwrap();
        let (cert_path, key_path) = (dir.join("tls.crt"), dir.join("tls.key"));
        std::fs::write(&cert_path, cert.pem()).unwrap();
        std::fs::write(&key_path, key.serialize_pem()).unwrap();
        (
            cert_path.to_str().unwrap().to_string(),
            key_path.to_str().unwrap().to_string(),
        )
    }

    #[test]
    fn test_transport_follows_the_tls_config() {
        let dir = tempfile::tempdir().unwrap();
        let (cert, key) = tls_files(dir.path());
        // (listener TLS, upstream TLS)
        let cases = [(false, false), (true, false), (false, true), (true, true)];
        for (listener, upstream) in cases {
            let mut pairs: Vec<(&str, &str)> = Vec::new();
            if listener {
                pairs.extend([
                    ("GRPC_TLS_CERT_PATH", cert.as_str()),
                    ("GRPC_TLS_KEY_PATH", key.as_str()),
                ]);
            }
            if upstream {
                pairs.extend([
                    ("WORKER_TLS_CA_PATH", cert.as_str()),
                    (
                        "WORKER_TLS_SERVER_NAME",
                        "connector-gateway-worker.test.svc",
                    ),
                ]);
            }
            let tls_only = config(&pairs);
            assert_eq!(
                server_tls(&tls_only).unwrap().is_some(),
                listener,
                "{pairs:?}"
            );
            assert_eq!(
                worker_tls(&tls_only).unwrap().is_some(),
                upstream,
                "{pairs:?}"
            );

            // The gate does not depend on the transport: without token keys
            // the router refuses to start in every case.
            assert!(
                startup_error(&pairs).contains("CONNECTOR_GATEWAY_JWT_SECRETS is required"),
                "{pairs:?}"
            );

            // With token keys it starts with the token gate in every case.
            let mut with_keys = pairs.clone();
            with_keys.push(("CONNECTOR_GATEWAY_JWT_SECRETS", KEY));
            let security = Security::from_config(&config(&with_keys)).unwrap();
            assert!(security.checks_callers, "{pairs:?}");
            assert_eq!(security.server_tls.is_some(), listener, "{pairs:?}");
            assert_eq!(security.worker_tls.is_some(), upstream, "{pairs:?}");

            pairs.push(("CONNECTOR_GATEWAY_INSECURE_DEV", "1"));
            let security = Security::from_config(&config(&pairs)).unwrap();
            assert!(!security.checks_callers, "{pairs:?}");
            assert_eq!(security.server_tls.is_some(), listener, "{pairs:?}");
            assert_eq!(security.worker_tls.is_some(), upstream, "{pairs:?}");
        }
    }

    #[test]
    fn test_half_set_tls_is_a_startup_error() {
        // (environment, part of the error)
        let cases: [(&[(&str, &str)], &str); 6] = [
            (
                &[("GRPC_TLS_CERT_PATH", "/c.pem")],
                "GRPC_TLS_KEY_PATH, or neither",
            ),
            (
                &[("GRPC_TLS_KEY_PATH", "/k.pem")],
                "GRPC_TLS_KEY_PATH, or neither",
            ),
            (
                &[("WORKER_TLS_CA_PATH", "/ca.pem")],
                "WORKER_TLS_SERVER_NAME, or neither",
            ),
            (
                &[("WORKER_TLS_SERVER_NAME", "w")],
                "WORKER_TLS_SERVER_NAME, or neither",
            ),
            (
                &[
                    ("GRPC_TLS_CERT_PATH", "/missing/c.pem"),
                    ("GRPC_TLS_KEY_PATH", "/missing/k.pem"),
                ],
                "cannot read the server certificate",
            ),
            (
                &[
                    ("WORKER_TLS_CA_PATH", "/missing/ca.pem"),
                    ("WORKER_TLS_SERVER_NAME", "w"),
                ],
                "cannot read the worker CA bundle",
            ),
        ];
        for (pairs, expected) in cases {
            let mut pairs = pairs.to_vec();
            pairs.push(("CONNECTOR_GATEWAY_INSECURE_DEV", "1"));
            let error = startup_error(&pairs);
            assert!(error.contains(expected), "{pairs:?}: {error}");
        }
    }

    #[test]
    fn test_worker_urls_must_be_http_or_https_with_worker_tls() {
        assert_eq!(
            tls_uri("http://10.0.0.1:8815").unwrap(),
            "https://10.0.0.1:8815"
        );
        assert_eq!(tls_uri("HTTP://w:8815").unwrap(), "https://w:8815");
        assert_eq!(tls_uri("https://w:8815").unwrap(), "https://w:8815");
        for bad in ["grpc+tls://w:8815", "grpc://w:8815", "w:8815"] {
            assert!(tls_uri(bad).is_err(), "{bad}");
        }
        let error = startup_error(&[
            ("CONNECTOR_GATEWAY_INSECURE_DEV", "1"),
            ("WORKER_DISCOVERY_MODE", "static"),
            ("WORKER_URLS", "http://a:8815,grpc+tls://b:8815"),
            ("WORKER_TLS_CA_PATH", "/ca.pem"),
            ("WORKER_TLS_SERVER_NAME", "w"),
        ]);
        assert!(error.contains("WORKER_URLS"), "{error}");
    }

    #[test]
    fn test_short_token_keys_refuse_to_start() {
        let short = "k".repeat(MIN_KEY_BYTES - 1);
        for keys in [short.clone(), format!("{KEY},{short}")] {
            let error = startup_error(&[("CONNECTOR_GATEWAY_JWT_SECRETS", keys.as_str())]);
            assert!(error.contains("at least 32 bytes"), "{error}");
        }
        let exact = "k".repeat(MIN_KEY_BYTES);
        assert!(Security::from_config(&config(&[(
            "CONNECTOR_GATEWAY_JWT_SECRETS",
            exact.as_str()
        )]))
        .is_ok());
    }

    #[test]
    fn test_insecure_dev_flag_values_open_the_gate() {
        for value in ["1", "true", "yes"] {
            let security =
                Security::from_config(&config(&[("CONNECTOR_GATEWAY_INSECURE_DEV", value)]))
                    .unwrap();
            assert!(!security.checks_callers, "{value}");
        }
        for value in ["0", "false", "no", ""] {
            let error = startup_error(&[("CONNECTOR_GATEWAY_INSECURE_DEV", value)]);
            assert!(
                error.contains("CONNECTOR_GATEWAY_JWT_SECRETS is required"),
                "{value}"
            );
        }
    }

    /// The phase 1 deployment: no TLS setting at all.
    const PLAINTEXT: [(&str, &str); 2] = [
        ("WORKER_DISCOVERY_MODE", "static"),
        ("WORKER_URLS", "http://w:8815"),
    ];

    #[test]
    fn test_plaintext_without_token_keys_refuses_to_start() {
        let error = startup_error(&PLAINTEXT);
        assert!(
            error.contains("CONNECTOR_GATEWAY_JWT_SECRETS is required"),
            "{error}"
        );
    }

    #[test]
    fn test_plaintext_with_token_keys_starts_with_the_token_gate_and_caps() {
        let mut pairs = PLAINTEXT.to_vec();
        pairs.extend([
            ("CONNECTOR_GATEWAY_JWT_SECRETS", KEY),
            ("TEAM_CONCURRENCY_CAP", "6"),
            ("ROUTER_REPLICAS", "3"),
        ]);
        let config = config(&pairs);
        assert!(config.validate().is_ok());
        let security = Security::from_config(&config).unwrap();
        assert!(security.server_tls.is_none(), "plaintext listener");
        assert!(security.worker_tls.is_none(), "plaintext upstream");
        assert!(security.checks_callers, "the token gate checks every call");
        assert_eq!(config.team_limits().cap(7), 2, "the team cap applies");
    }

    #[test]
    fn test_token_keys_select_the_token_gate_also_in_insecure_dev() {
        let security = Security::from_config(&config(&[
            ("CONNECTOR_GATEWAY_INSECURE_DEV", "1"),
            ("CONNECTOR_GATEWAY_JWT_SECRETS", KEY),
        ]))
        .unwrap();
        assert!(security.checks_callers);
    }
}
