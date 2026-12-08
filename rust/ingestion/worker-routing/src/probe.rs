//! The active health check the registry runs against each worker.

use std::time::Duration;

use futures::future::BoxFuture;

/// Checks whether a worker is ready to take work. The registry calls it for
/// every worker each probe interval; a `false` counts as a probe failure.
/// The registry stops waiting after half the probe interval and counts that
/// as a failure.
pub trait HealthProbe: Send + Sync + 'static {
    fn probe<'a>(&'a self, worker: &'a str) -> BoxFuture<'a, bool>;
}

/// `GET {worker}/_ready`, ready on any 2xx response. Redirects are not
/// followed, and no proxy is used. The worker id must be a base HTTP URL
/// such as `http://10.0.0.1:9001`.
pub struct HttpReadyProbe {
    client: reqwest::Client,
}

impl HttpReadyProbe {
    pub fn new(timeout: Duration) -> Self {
        // Only the worker itself may answer. A redirect to another host, or a
        // proxy from the environment (`HTTP_PROXY`), must not count as the
        // worker being ready.
        let client = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .timeout(timeout)
            .build()
            .expect("failed to create probe HTTP client");
        Self { client }
    }
}

impl HealthProbe for HttpReadyProbe {
    fn probe<'a>(&'a self, worker: &'a str) -> BoxFuture<'a, bool> {
        Box::pin(async move {
            self.client
                .get(format!("{worker}/_ready"))
                .send()
                .await
                .map(|r| r.status().is_success())
                .unwrap_or(false)
        })
    }
}

#[cfg(test)]
mod tests {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    use super::*;

    /// Answers `/_ready` with `ready_status`, and `/ok` with 200.
    async fn worker(ready_status: &'static str) -> String {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            loop {
                let (mut socket, _) = listener.accept().await.unwrap();
                let mut buf = [0u8; 1024];
                let n = socket.read(&mut buf).await.unwrap();
                let request = String::from_utf8_lossy(&buf[..n]);
                let status = if request.starts_with("GET /_ready") {
                    ready_status
                } else {
                    "200 OK"
                };
                let response = format!(
                    "HTTP/1.1 {status}\r\nLocation: /ok\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                );
                socket.write_all(response.as_bytes()).await.unwrap();
            }
        });
        format!("http://{addr}")
    }

    #[tokio::test]
    async fn test_http_probe_needs_a_2xx_from_the_worker_itself() {
        let probe = HttpReadyProbe::new(Duration::from_secs(5));
        for (ready_status, expected) in [
            ("200 OK", true),
            ("503 Service Unavailable", false),
            ("302 Found", false),
        ] {
            let url = worker(ready_status).await;
            assert_eq!(probe.probe(&url).await, expected, "{ready_status}");
        }
    }
}
