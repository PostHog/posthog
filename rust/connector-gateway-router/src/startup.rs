//! What the router needs before it serves: a gate that checks callers, and
//! the transport of its listener and of its channels to the workers.
//!
//! TLS follows the config only. With the certificate and key set the listener
//! serves TLS, and with the worker CA set the router dials workers over TLS;
//! without them both use plaintext, the phase 1 deployment inside the
//! cluster. A half-set TLS config is a startup error. The gate does not
//! depend on the transport: without a gate that checks callers the router
//! refuses to start, unless `CONNECTOR_GATEWAY_INSECURE_DEV` is set for local
//! development.

use std::sync::Arc;

use tokio_rustls::rustls::ServerConfig;
use tonic::transport::{Certificate, ClientTlsConfig};

use crate::config::Config;
use crate::gate::{CallGate, OpenGate};
use crate::pool::tls_uri;

/// The caller checks and the transport settings the router serves with.
pub struct Security {
    pub gate: Arc<dyn CallGate>,
    /// `None` serves plaintext.
    pub server_tls: Option<Arc<ServerConfig>>,
    /// `None` dials workers in plaintext.
    pub worker_tls: Option<ClientTlsConfig>,
}

impl Security {
    pub fn from_config(config: &Config) -> Result<Self, String> {
        Ok(Self {
            gate: call_gate(config.connector_gateway_insecure_dev.0)?,
            server_tls: server_tls(config)?,
            worker_tls: worker_tls(config)?,
        })
    }
}

/// The gate that checks every call. The router has no gate that verifies
/// callers yet, so it starts only in insecure development mode.
fn call_gate(insecure_dev: bool) -> Result<Arc<dyn CallGate>, String> {
    if insecure_dev {
        return Ok(Arc::new(OpenGate));
    }
    Err("no call gate that verifies callers is configured; \
         set CONNECTOR_GATEWAY_INSECURE_DEV=1 only for local development"
        .to_string())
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

            // The gate does not depend on the transport: without a gate that
            // checks callers the router refuses to start in every case.
            assert!(startup_error(&pairs).contains("no call gate"), "{pairs:?}");

            pairs.push(("CONNECTOR_GATEWAY_INSECURE_DEV", "1"));
            let security = Security::from_config(&config(&pairs)).unwrap();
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
    fn test_insecure_dev_flag_values_open_the_gate() {
        for value in ["1", "true", "yes"] {
            assert!(
                Security::from_config(&config(&[("CONNECTOR_GATEWAY_INSECURE_DEV", value)]))
                    .is_ok(),
                "{value}"
            );
        }
    }
}
