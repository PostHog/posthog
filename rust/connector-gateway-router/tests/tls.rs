mod support;

use support::{FakeWorker, Harness, Options, TestPki};
use tonic::Code;

const WORKER_NAME: &str = "connector-gateway-worker.test.svc";

#[tokio::test]
async fn test_router_serves_tls_and_dials_workers_with_tls() {
    let pki = TestPki::new();
    let worker = FakeWorker::start_with_tls("a", Some(pki.server(WORKER_NAME))).await;
    let options = Options {
        server_tls: Some((pki.router_server("localhost"), pki.client("localhost"))),
        worker_tls: Some(pki.client(WORKER_NAME)),
        ..Options::default()
    };
    let router = Harness::start_with(&[&worker], options).await;

    assert_eq!(router.served_by().await, "a");
    let seen = worker.calls().pop().unwrap();
    assert_eq!(seen.get("authorization").unwrap(), "Bearer service-token");
}

#[tokio::test]
async fn test_worker_with_an_unexpected_name_or_ca_gets_no_call() {
    let pki = TestPki::new();
    let other_ca = TestPki::new();
    // (who signed the worker's certificate, the name on it)
    let cases = [(&pki, "someone-else.test.svc"), (&other_ca, WORKER_NAME)];
    for (signer, name) in cases {
        let worker = FakeWorker::start_with_tls("a", Some(signer.server(name))).await;
        let options = Options {
            worker_tls: Some(pki.client(WORKER_NAME)),
            ..Options::default()
        };
        let router = Harness::start_with(&[&worker], options).await;

        let status = router
            .call(router.action(support::body()))
            .await
            .unwrap_err();
        assert_eq!(status.code(), Code::Unavailable, "{name}: {status:?}");
        assert_eq!(worker.call_count(), 0, "{name}");
    }
}

#[tokio::test]
async fn test_worker_address_with_another_scheme_gets_no_call_when_worker_tls_is_on() {
    let pki = TestPki::new();
    let worker = FakeWorker::start("a").await;
    let options = Options {
        worker_tls: Some(pki.client(WORKER_NAME)),
        ..Options::default()
    };
    let router = Harness::start_with(&[], options).await;
    let address = worker.url.trim_start_matches("http://");
    for url in [format!("grpc+tls://{address}"), format!("grpc://{address}")] {
        router.set_member_urls(&[&url]);
        let status = router
            .call(router.action(support::body()))
            .await
            .unwrap_err();
        assert_eq!(status.code(), Code::Unavailable, "{url}: {status:?}");
    }
    assert_eq!(worker.call_count(), 0);
}

#[tokio::test]
async fn test_plaintext_worker_gets_no_call_when_worker_tls_is_on() {
    let pki = TestPki::new();
    let worker = FakeWorker::start("a").await;
    let options = Options {
        worker_tls: Some(pki.client(WORKER_NAME)),
        ..Options::default()
    };
    let router = Harness::start_with(&[&worker], options).await;

    let status = router
        .call(router.action(support::body()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::Unavailable, "{status:?}");
    assert_eq!(worker.call_count(), 0);
}
