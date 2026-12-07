//! The TLS listener of the Flight server.
//!
//! tonic 0.12 starts its own TLS handshakes with no time limit, so a peer
//! could hold connections open without sending a ClientHello. This listener
//! gives each handshake a deadline, caps the handshakes in progress, and hands
//! finished TLS streams to `Server::serve_with_incoming`.

use std::io;
use std::sync::Arc;
use std::time::Duration;

use futures::Stream;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{mpsc, Semaphore};
use tokio_rustls::rustls::pki_types::pem::PemObject;
use tokio_rustls::rustls::pki_types::{CertificateDer, PrivateKeyDer};
use tokio_rustls::rustls::ServerConfig;
use tokio_rustls::server::TlsStream;
use tokio_rustls::TlsAcceptor;
use tokio_util::sync::CancellationToken;
use tracing::{debug, warn};

/// Limits of the TLS listener.
#[derive(Clone, Copy, Debug)]
pub struct HandshakeLimits {
    /// Time a client has to finish its handshake.
    pub timeout: Duration,
    /// Handshakes in progress at once; a connection above it is closed.
    pub max_pending: usize,
}

impl Default for HandshakeLimits {
    fn default() -> Self {
        Self {
            timeout: Duration::from_secs(10),
            max_pending: 256,
        }
    }
}

/// A rustls server config from PEM files, with HTTP/2 as the only protocol.
pub fn server_config(cert_pem: &[u8], key_pem: &[u8]) -> Result<Arc<ServerConfig>, String> {
    let certs = CertificateDer::pem_slice_iter(cert_pem)
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("invalid server certificate: {e}"))?;
    if certs.is_empty() {
        return Err("the server certificate file holds no certificate".to_string());
    }
    let key =
        PrivateKeyDer::from_pem_slice(key_pem).map_err(|e| format!("invalid server key: {e}"))?;
    let mut config = ServerConfig::builder()
        .with_no_client_auth()
        .with_single_cert(certs, key)
        .map_err(|e| format!("the server certificate and key do not match: {e}"))?;
    config.alpn_protocols = vec![b"h2".to_vec()];
    Ok(Arc::new(config))
}

/// Accept TCP connections on `listener` and yield those that finish a TLS
/// handshake in time. Stops when `shutdown` fires.
pub fn incoming(
    listener: TcpListener,
    config: Arc<ServerConfig>,
    limits: HandshakeLimits,
    shutdown: CancellationToken,
) -> impl Stream<Item = io::Result<TlsStream<TcpStream>>> {
    let (tx, rx) = mpsc::channel(limits.max_pending.max(1));
    let acceptor = TlsAcceptor::from(config);
    let pending = Arc::new(Semaphore::new(limits.max_pending));
    tokio::spawn(async move {
        loop {
            let (stream, peer) = tokio::select! {
                () = shutdown.cancelled() => return,
                accepted = listener.accept() => match accepted {
                    Ok(accepted) => accepted,
                    Err(e) => {
                        warn!(error = %e, "accept failed");
                        continue;
                    }
                },
            };
            let Ok(permit) = Arc::clone(&pending).try_acquire_owned() else {
                debug!(%peer, "too many TLS handshakes in progress; closing the connection");
                continue;
            };
            stream.set_nodelay(true).ok();
            let acceptor = acceptor.clone();
            let tx = tx.clone();
            tokio::spawn(async move {
                let handshake = tokio::time::timeout(limits.timeout, acceptor.accept(stream)).await;
                drop(permit);
                match handshake {
                    Ok(Ok(tls)) => {
                        tx.send(Ok(tls)).await.ok();
                    }
                    Ok(Err(e)) => debug!(%peer, error = %e, "TLS handshake failed"),
                    Err(_) => debug!(%peer, "TLS handshake timed out"),
                }
            });
        }
    });
    futures::stream::unfold(rx, |mut rx| async move {
        let item = rx.recv().await?;
        Some((item, rx))
    })
}

#[cfg(test)]
mod tests {
    use tokio::io::AsyncReadExt;

    use super::*;

    fn pem_pair() -> (String, String) {
        let key = rcgen::KeyPair::generate().unwrap();
        let cert = rcgen::CertificateParams::new(vec!["localhost".to_string()])
            .unwrap()
            .self_signed(&key)
            .unwrap();
        (cert.pem(), key.serialize_pem())
    }

    #[test]
    fn test_server_config_rejects_bad_pem() {
        let (cert, key) = pem_pair();
        let (_, other_key) = pem_pair();
        assert!(server_config(cert.as_bytes(), key.as_bytes()).is_ok());
        assert!(server_config(b"", key.as_bytes()).is_err());
        assert!(server_config(cert.as_bytes(), b"not a key").is_err());
        assert!(server_config(cert.as_bytes(), other_key.as_bytes()).is_err());
    }

    #[tokio::test]
    async fn test_silent_client_is_closed_after_the_handshake_timeout() {
        tokio_rustls::rustls::crypto::ring::default_provider()
            .install_default()
            .ok();
        let (cert, key) = pem_pair();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let limits = HandshakeLimits {
            timeout: Duration::from_millis(200),
            max_pending: 4,
        };
        let shutdown = CancellationToken::new();
        let _incoming = incoming(
            listener,
            server_config(cert.as_bytes(), key.as_bytes()).unwrap(),
            limits,
            shutdown.clone(),
        );

        // A client that connects and sends nothing.
        let mut silent = TcpStream::connect(addr).await.unwrap();
        let mut buf = [0u8; 1];
        let closed = tokio::time::timeout(Duration::from_secs(5), silent.read(&mut buf))
            .await
            .expect("the router must close a silent connection");
        assert!(matches!(closed, Ok(0) | Err(_)), "{closed:?}");
        shutdown.cancel();
    }
}
