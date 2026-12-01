// Test fixture for the log-url-not-scrubbed-rust rule.

fn logs(req: Request, url: &str, webhook_url: String, config: Config) {
    // ruleid: log-url-not-scrubbed-rust
    info!(url = %url, "fetching");

    // ruleid: log-url-not-scrubbed-rust
    tracing::warn!(uri = ?req.uri(), "request failed");

    // ruleid: log-url-not-scrubbed-rust
    error!(%url, "fetch failed");

    // ruleid: log-url-not-scrubbed-rust
    debug!(?webhook_url, "sending");

    // ruleid: log-url-not-scrubbed-rust
    trace!("fetching {}", url);

    // ruleid: log-url-not-scrubbed-rust
    info!("fetching {url}");

    // ruleid: log-url-not-scrubbed-rust
    tracing::warn!("retry {{{url}}}");

    // ruleid: log-url-not-scrubbed-rust
    warn!(target = %config.target_url, "retrying");

    // ruleid: log-url-not-scrubbed-rust
    tracing::event!(Level::INFO, request = %req.uri(), "received");

    // ruleid: log-url-not-scrubbed-rust
    tracing::error!(error = %err, "failed for {}", url.as_str());

    // ruleid: log-url-not-scrubbed-rust
    let span = tracing::debug_span!("request", uri = %req.uri());

    // ruleid: log-url-not-scrubbed-rust
    tracing::error!("Redis client for URL {} failed: {}", url_owned, err);

    // ruleid: log-url-not-scrubbed-rust
    warn!(url = %format!("{}/batch", base), "sending");

    // ok: log-url-not-scrubbed-rust
    info!(url = %scrub_url_for_logs(url), "fetching");

    // ok: log-url-not-scrubbed-rust
    warn!(webhook_url = %common_log_redaction::scrub_url_for_logs(&webhook_url), "retrying");

    // ok: log-url-not-scrubbed-rust
    error!("fetch failed for {}", scrub_url_for_logs(&url));

    // ok: log-url-not-scrubbed-rust
    debug!(path = %req.uri().path(), "received");

    // ok: log-url-not-scrubbed-rust
    info!(team_id = 1, "the url = {} is not a field here", 2);

    // ok: log-url-not-scrubbed-rust
    info!(curl_exit = code, "done");

    // ok: log-url-not-scrubbed-rust
    warn!("request failed, url = {}", scrub_url_for_logs(&url));

    // ok: log-url-not-scrubbed-rust
    tracing::info!("fetch failed (url={})", scrub_url_for_logs(&url));

    // ok: log-url-not-scrubbed-rust
    info!("templates use {{url}} literally", 1);

    // ok: log-url-not-scrubbed-rust
    let parsed = parse(url);
}
