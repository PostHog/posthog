//! What the router needs before it serves: a gate that checks callers, TLS
//! for its listener, and TLS to the workers. Without them the router refuses
//! to start, unless `CONNECTOR_GATEWAY_INSECURE_DEV` is set for local
//! development.

use std::sync::Arc;

use tokio_rustls::rustls::ServerConfig;
use tonic::transport::{Certificate, ClientTlsConfig};

use crate::auth::TokenVerifier;
use crate::config::Config;
use crate::gate::{CallGate, OpenGate, TokenGate};
use crate::pool::tls_uri;

/// The caller checks and the TLS settings the router serves with.
pub struct Security {
    pub gate: Arc<dyn CallGate>,
    /// Whether `gate` verifies the token of every call. `false` only in
    /// insecure development mode without token keys.
    pub checks_callers: bool,
    /// `None` serves plaintext; only allowed in insecure development mode.
    pub server_tls: Option<Arc<ServerConfig>>,
    /// `None` dials workers in plaintext; only allowed in insecure development mode.
    pub worker_tls: Option<ClientTlsConfig>,
}

impl Security {
    pub fn from_config(config: &Config) -> Result<Self, String> {
        let insecure_dev = config.connector_gateway_insecure_dev.0;
        let (gate, checks_callers) = call_gate(config, insecure_dev)?;
        Ok(Self {
            gate,
            checks_callers,
            server_tls: server_tls(config, insecure_dev)?,
            worker_tls: worker_tls(config, insecure_dev)?,
        })
    }
}

const INSECURE_HINT: &str = "set CONNECTOR_GATEWAY_INSECURE_DEV=1 only for local development";

/// The gate that checks every call: the token check and the per-team cap.
/// Without token keys the router starts only in insecure development mode,
/// with a gate that admits every call. The transport does not matter here:
/// a plaintext router checks callers exactly like a TLS one.
fn call_gate(config: &Config, insecure_dev: bool) -> Result<(Arc<dyn CallGate>, bool), String> {
    let keys = &config.connector_gateway_jwt_secrets;
    if !keys.is_empty() {
        let gate = TokenGate::new(TokenVerifier::new(keys), Arc::new(config.team_limits()));
        return Ok((Arc::new(gate), true));
    }
    if insecure_dev {
        return Ok((Arc::new(OpenGate), false));
    }
    Err(format!(
        "CONNECTOR_GATEWAY_JWT_SECRETS is required to verify callers; {INSECURE_HINT}"
    ))
}

fn read(path: &str, what: &str) -> Result<Vec<u8>, String> {
    std::fs::read(path).map_err(|e| format!("cannot read {what} at {path}: {e}"))
}

fn server_tls(config: &Config, insecure_dev: bool) -> Result<Option<Arc<ServerConfig>>, String> {
    let cert = config.grpc_tls_cert_path.as_str();
    let key = config.grpc_tls_key_path.as_str();
    match (cert.is_empty(), key.is_empty()) {
        (true, true) if insecure_dev => Ok(None),
        (true, true) => Err(format!(
            "GRPC_TLS_CERT_PATH and GRPC_TLS_KEY_PATH are required; {INSECURE_HINT}"
        )),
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

fn worker_tls(config: &Config, insecure_dev: bool) -> Result<Option<ClientTlsConfig>, String> {
    let ca = config.worker_tls_ca_path.as_str();
    let name = config.worker_tls_server_name.as_str();
    match (ca.is_empty(), name.is_empty()) {
        (true, true) if insecure_dev => Ok(None),
        (true, _) => Err(format!(
            "WORKER_TLS_CA_PATH and WORKER_TLS_SERVER_NAME are required; {INSECURE_HINT}"
        )),
        (false, true) => Err(
            "WORKER_TLS_SERVER_NAME is required with WORKER_TLS_CA_PATH: the router dials \
             workers by IP and checks this name on their certificates"
                .to_string(),
        ),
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
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use envconfig::Envconfig;

    use super::*;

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

    #[test]
    fn test_refuses_to_start_without_insecure_dev() {
        // (environment, part of the error)
        let cases: [(&[(&str, &str)], &str); 6] = [
            (&[], "CONNECTOR_GATEWAY_JWT_SECRETS is required"),
            (
                &[("CONNECTOR_GATEWAY_INSECURE_DEV", "0")],
                "CONNECTOR_GATEWAY_JWT_SECRETS is required",
            ),
            (
                &[
                    ("CONNECTOR_GATEWAY_INSECURE_DEV", "1"),
                    ("GRPC_TLS_CERT_PATH", "/c.pem"),
                ],
                "or neither",
            ),
            (
                &[
                    ("CONNECTOR_GATEWAY_INSECURE_DEV", "1"),
                    ("GRPC_TLS_KEY_PATH", "/k.pem"),
                ],
                "or neither",
            ),
            (
                &[
                    ("CONNECTOR_GATEWAY_INSECURE_DEV", "1"),
                    ("WORKER_TLS_CA_PATH", "/ca.pem"),
                ],
                "WORKER_TLS_SERVER_NAME is required",
            ),
            (
                &[
                    ("CONNECTOR_GATEWAY_INSECURE_DEV", "1"),
                    ("GRPC_TLS_CERT_PATH", "/missing/c.pem"),
                    ("GRPC_TLS_KEY_PATH", "/missing/k.pem"),
                ],
                "cannot read the server certificate",
            ),
        ];
        for (pairs, expected) in cases {
            let error = startup_error(pairs);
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
    fn test_tls_is_required_without_insecure_dev() {
        assert!(server_tls(&config(&[]), false)
            .unwrap_err()
            .contains("GRPC_TLS_CERT_PATH and GRPC_TLS_KEY_PATH are required"));
        assert!(worker_tls(&config(&[]), false)
            .unwrap_err()
            .contains("WORKER_TLS_CA_PATH and WORKER_TLS_SERVER_NAME are required"));
        assert!(worker_tls(&config(&[("WORKER_TLS_SERVER_NAME", "w")]), false).is_err());
    }

    #[test]
    fn test_tls_files_load() {
        let dir = tempfile::tempdir().unwrap();
        let key = rcgen::KeyPair::generate().unwrap();
        let cert = rcgen::CertificateParams::new(vec!["localhost".to_string()])
            .unwrap()
            .self_signed(&key)
            .unwrap();
        let (cert_path, key_path) = (dir.path().join("tls.crt"), dir.path().join("tls.key"));
        std::fs::write(&cert_path, cert.pem()).unwrap();
        std::fs::write(&key_path, key.serialize_pem()).unwrap();
        let (cert_path, key_path) = (cert_path.to_str().unwrap(), key_path.to_str().unwrap());

        let config = config(&[
            ("CONNECTOR_GATEWAY_INSECURE_DEV", "1"),
            ("GRPC_TLS_CERT_PATH", cert_path),
            ("GRPC_TLS_KEY_PATH", key_path),
            ("WORKER_TLS_CA_PATH", cert_path),
            (
                "WORKER_TLS_SERVER_NAME",
                "connector-gateway-worker.test.svc",
            ),
        ]);
        let security = Security::from_config(&config).unwrap();
        assert!(security.server_tls.is_some());
        assert!(security.worker_tls.is_some());

        // TLS alone does not start the router: it also needs token keys.
        let config = Config {
            connector_gateway_insecure_dev: crate::config::Flag(false),
            ..config
        };
        assert!(Security::from_config(&config)
            .err()
            .unwrap()
            .contains("CONNECTOR_GATEWAY_JWT_SECRETS is required"));

        // With token keys and TLS, the router starts with the token gate.
        let config = Config {
            connector_gateway_jwt_secrets: "key".parse().unwrap(),
            ..config
        };
        let security = Security::from_config(&config).unwrap();
        assert!(security.checks_callers);
        assert!(security.server_tls.is_some());
    }

    #[test]
    fn test_insecure_dev_starts_plaintext_with_the_open_gate() {
        for value in ["1", "true", "yes"] {
            let security =
                Security::from_config(&config(&[("CONNECTOR_GATEWAY_INSECURE_DEV", value)]))
                    .unwrap();
            assert!(security.server_tls.is_none(), "{value}");
            assert!(security.worker_tls.is_none(), "{value}");
            assert!(!security.checks_callers, "{value}");
        }
    }

    #[test]
    fn test_plaintext_does_not_turn_off_the_gate_or_the_caps() {
        // No TLS setting at all: plaintext listener and plaintext upstream.
        let plaintext = [
            ("WORKER_DISCOVERY_MODE", "static"),
            ("WORKER_URLS", "http://w:8815"),
        ];
        assert!(server_tls_paths_empty(&config(&plaintext)));
        match call_gate(&config(&plaintext), false) {
            Ok(_) => panic!("plaintext without token keys must not start"),
            Err(e) => assert!(
                e.contains("CONNECTOR_GATEWAY_JWT_SECRETS is required"),
                "{e}"
            ),
        }

        let with_keys = [
            plaintext[0],
            plaintext[1],
            ("CONNECTOR_GATEWAY_JWT_SECRETS", "key"),
            ("TEAM_CONCURRENCY_CAP", "6"),
            ("ROUTER_REPLICAS", "3"),
        ];
        let config = config(&with_keys);
        assert!(config.validate().is_ok());
        let (_, checks_callers) = call_gate(&config, false).unwrap();
        assert!(checks_callers, "the token gate checks every plaintext call");
        assert_eq!(config.team_limits().cap(7), 2, "the team cap applies");
    }

    fn server_tls_paths_empty(config: &Config) -> bool {
        config.grpc_tls_cert_path.is_empty()
            && config.grpc_tls_key_path.is_empty()
            && config.worker_tls_ca_path.is_empty()
    }

    #[test]
    fn test_token_keys_select_the_token_gate_also_in_insecure_dev() {
        let security = Security::from_config(&config(&[
            ("CONNECTOR_GATEWAY_INSECURE_DEV", "1"),
            ("CONNECTOR_GATEWAY_JWT_SECRETS", "key"),
        ]))
        .unwrap();
        assert!(security.checks_callers);
    }
}
