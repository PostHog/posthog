//! Active health checks for connector-gateway workers.
//!
//! Worker ids are the Flight address, `http://{ip}:{flight_port}`. The worker
//! serves its readiness on a separate HTTP port, so [`HttpHealthProbe`] swaps
//! the port and path. [`FlightHealthProbe`] calls the worker's `health` Flight
//! action on the Flight port instead.

use std::sync::Arc;
use std::time::Duration;

use common_worker_routing::{HealthProbe, WorkerId};
use futures::future::BoxFuture;
use futures::StreamExt;
use reqwest::Url;

use crate::pool::Backends;
use crate::proto::Action;

/// `GET http://{worker ip}:{port}{path}`, ready on any 2xx response.
pub struct HttpHealthProbe {
    client: reqwest::Client,
    port: u16,
    path: String,
}

impl HttpHealthProbe {
    pub fn new(port: u16, path: impl Into<String>, timeout: Duration) -> Self {
        // No redirects: only the discovered worker may answer its own probe.
        let client = reqwest::Client::builder()
            .timeout(timeout)
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .expect("failed to create probe HTTP client");
        Self {
            client,
            port,
            path: path.into(),
        }
    }

    /// The probe URL for a worker id, or `None` when the id is not a URL.
    pub fn url(&self, worker: &str) -> Option<Url> {
        let mut url = Url::parse(worker).ok()?;
        url.set_port(Some(self.port)).ok()?;
        url.set_path(&self.path);
        url.set_query(None);
        Some(url)
    }
}

impl HealthProbe for HttpHealthProbe {
    fn probe<'a>(&'a self, worker: &'a str) -> BoxFuture<'a, bool> {
        Box::pin(async move {
            let Some(url) = self.url(worker) else {
                return false;
            };
            self.client
                .get(url)
                .send()
                .await
                .map(|r| r.status().is_success())
                .unwrap_or(false)
        })
    }
}

/// The name of the worker's health action.
pub const HEALTH_ACTION: &str = "health";

/// `DoAction("health")` on the worker's Flight port. Ready when the call and
/// its stream finish without an error status. Uses the router's own client
/// for the worker, so it also checks the connection calls go over.
pub struct FlightHealthProbe {
    backends: Arc<Backends>,
    timeout: Duration,
}

impl FlightHealthProbe {
    pub fn new(backends: Arc<Backends>, timeout: Duration) -> Self {
        Self { backends, timeout }
    }

    async fn check(&self, worker: &str) -> bool {
        let Some(backend) = self.backends.get_or_create(&WorkerId::from(worker)) else {
            return false;
        };
        let mut client = backend.client();
        let mut request = tonic::Request::new(Action {
            r#type: HEALTH_ACTION.to_string(),
            body: Default::default(),
        });
        request.set_timeout(self.timeout);
        let Ok(response) = client.do_action(request).await else {
            return false;
        };
        let mut stream = response.into_inner();
        while let Some(item) = stream.next().await {
            if item.is_err() {
                return false;
            }
        }
        true
    }
}

impl HealthProbe for FlightHealthProbe {
    fn probe<'a>(&'a self, worker: &'a str) -> BoxFuture<'a, bool> {
        Box::pin(async move {
            tokio::time::timeout(self.timeout, self.check(worker))
                .await
                .unwrap_or(false)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_http_probe_url_swaps_port_and_path() {
        let probe = HttpHealthProbe::new(8001, "/_readiness", Duration::from_secs(1));
        let cases = [
            (
                "http://10.0.0.1:8815",
                Some("http://10.0.0.1:8001/_readiness"),
            ),
            (
                "http://[fd00::1]:8815",
                Some("http://[fd00::1]:8001/_readiness"),
            ),
            (
                "http://worker:8815/x?y=1",
                Some("http://worker:8001/_readiness"),
            ),
            ("not a url", None),
        ];
        for (worker, expected) in cases {
            assert_eq!(
                probe.url(worker).map(|u| u.to_string()).as_deref(),
                expected,
                "{worker}"
            );
        }
    }
}
