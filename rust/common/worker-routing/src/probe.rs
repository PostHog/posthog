//! The active health check the registry runs against each worker.

use std::time::Duration;

use futures::future::BoxFuture;

/// Checks whether a worker is ready to take work. The registry calls it for
/// every worker each probe interval; a `false` counts as a probe failure.
/// The check must finish within the probe interval, so give it a timeout.
pub trait HealthProbe: Send + Sync + 'static {
    fn probe<'a>(&'a self, worker: &'a str) -> BoxFuture<'a, bool>;
}

/// `GET {worker}/_ready`, ready on any 2xx response. The worker id must be a
/// base HTTP URL such as `http://10.0.0.1:9001`.
pub struct HttpReadyProbe {
    client: reqwest::Client,
}

impl HttpReadyProbe {
    pub fn new(timeout: Duration) -> Self {
        let client = reqwest::Client::builder()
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
