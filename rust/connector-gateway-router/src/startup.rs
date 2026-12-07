//! What the router needs before it serves: a gate that checks callers, TLS
//! for its listener, and TLS to the workers. Without them the router refuses
//! to start, unless `CONNECTOR_GATEWAY_INSECURE_DEV` is set for local
//! development.

use std::sync::Arc;

use tonic::transport::{Certificate, ClientTlsConfig, Identity, ServerTlsConfig};

use crate::config::Config;
use crate::gate::{CallGate, OpenGate};

/// The caller checks and the TLS settings the router serves with.
pub struct Security {
    pub gate: Arc<dyn CallGate>,
    /// `None` serves plaintext; only allowed in insecure development mode.
    pub server_tls: Option<ServerTlsConfig>,
    /// `None` dials workers in plaintext; only allowed in insecure development mode.
    pub worker_tls: Option<ClientTlsConfig>,
}

impl Security {
    pub fn from_config(config: &Config) -> Result<Self, String> {
        let insecure_dev = config.connector_gateway_insecure_dev.0;
        Ok(Self {
            gate: call_gate(insecure_dev)?,
            server_tls: server_tls(config, insecure_dev)?,
            worker_tls: worker_tls(config, insecure_dev)?,
        })
    }
}

const INSECURE_HINT: &str = "set CONNECTOR_GATEWAY_INSECURE_DEV=1 only for local development";

/// The gate that checks every call. The router has no gate that verifies
/// callers yet, so it starts only in insecure development mode.
fn call_gate(insecure_dev: bool) -> Result<Arc<dyn CallGate>, String> {
    if insecure_dev {
        return Ok(Arc::new(OpenGate));
    }
    Err(format!(
        "no call gate that verifies callers is configured; {INSECURE_HINT}"
    ))
}

fn read(path: &str, what: &str) -> Result<Vec<u8>, String> {
    std::fs::read(path).map_err(|e| format!("cannot read {what} at {path}: {e}"))
}

fn server_tls(config: &Config, insecure_dev: bool) -> Result<Option<ServerTlsConfig>, String> {
    let cert = config.grpc_tls_cert_path.as_str();
    let key = config.grpc_tls_key_path.as_str();
    match (cert.is_empty(), key.is_empty()) {
        (true, true) if insecure_dev => Ok(None),
        (true, true) => Err(format!(
            "GRPC_TLS_CERT_PATH and GRPC_TLS_KEY_PATH are required; {INSECURE_HINT}"
        )),
        (false, false) => {
            let identity = Identity::from_pem(
                read(cert, "the server certificate")?,
                read(key, "the server key")?,
            );
            Ok(Some(ServerTlsConfig::new().identity(identity)))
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
            (&[], "no call gate"),
            (&[("CONNECTOR_GATEWAY_INSECURE_DEV", "0")], "no call gate"),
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
        let dir = std::env::temp_dir().join(format!("cg-router-tls-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let key = rcgen::KeyPair::generate().unwrap();
        let cert = rcgen::CertificateParams::new(vec!["localhost".to_string()])
            .unwrap()
            .self_signed(&key)
            .unwrap();
        let (cert_path, key_path) = (dir.join("tls.crt"), dir.join("tls.key"));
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

        // TLS alone does not start the router: no gate checks callers yet.
        let config = Config {
            connector_gateway_insecure_dev: crate::config::Flag(false),
            ..config
        };
        assert!(Security::from_config(&config)
            .err()
            .unwrap()
            .contains("no call gate"));
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn test_insecure_dev_starts_plaintext_with_the_open_gate() {
        for value in ["1", "true", "yes"] {
            let security =
                Security::from_config(&config(&[("CONNECTOR_GATEWAY_INSECURE_DEV", value)]))
                    .unwrap();
            assert!(security.server_tls.is_none(), "{value}");
            assert!(security.worker_tls.is_none(), "{value}");
        }
    }
}
