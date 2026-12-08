mod support;

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use common_worker_routing::WorkerState;
use connector_gateway_router::deadline::DeadlinePolicy;
use connector_gateway_router::gate::{Admission, CallContext, CallGate};
use connector_gateway_router::proto::{Empty, Ticket};
use connector_gateway_router::service::{RouterSettings, ATTEMPT_HEADER};
use support::{eventually, health_config, Behavior, FakeWorker, Harness, Options};
use tokio::time::Instant;
use tonic::{Code, Status};

const ONE_SECOND: Duration = Duration::from_secs(1);

fn attempt_header(status: &Status) -> Option<String> {
    status
        .metadata()
        .get(ATTEMPT_HEADER)
        .map(|v| v.to_str().unwrap().to_string())
}

#[tokio::test]
async fn test_membership_change_routes_new_calls_to_the_new_worker() {
    let a = FakeWorker::start("a").await;
    let b = FakeWorker::start("b").await;
    let router = Harness::start(&[&a]).await;
    assert_eq!(router.served_by().await, "a");

    let changed_at = Instant::now();
    router.set_members(&[&b]);
    assert_eq!(router.served_by().await, "b");
    assert!(changed_at.elapsed() < ONE_SECOND);
    for _ in 0..10 {
        assert_eq!(router.served_by().await, "b");
    }

    // The departed worker had nothing in flight, so one reaper pass removes
    // it and closes its client.
    let mut removed = Vec::new();
    router.pool.reap(|w| removed.push(w.to_string()));
    assert_eq!(removed, vec![a.url.clone()]);
    assert_eq!(router.registry.worker_count(), 1);
}

#[tokio::test]
async fn test_draining_worker_gets_no_new_calls_and_finishes_its_call() {
    let a = FakeWorker::start("a").await;
    let b = FakeWorker::start("b").await;
    let router = Arc::new(Harness::start(&[&a]).await);
    a.set(Behavior::Hold);

    let held = {
        let router = Arc::clone(&router);
        tokio::spawn(async move { router.call(router.action(support::body())).await })
    };
    assert!(eventually(ONE_SECOND, || a.call_count() == 1).await);

    router.set_members(&[&b]);
    for _ in 0..10 {
        assert_eq!(router.served_by().await, "b");
    }
    assert_eq!(a.call_count(), 1, "a draining worker must get no new calls");

    // While its call is in flight, the reaper keeps the worker.
    router.pool.reap(|_| {});
    assert!(router.registry.is_draining(&a.url));

    a.release(1);
    assert_eq!(held.await.unwrap().unwrap(), vec!["a".to_string()]);
    router.pool.reap(|_| {});
    assert_eq!(router.registry.worker_count(), 1);
    assert!(!router.registry.is_draining(&a.url));
}

#[tokio::test]
async fn test_erroring_worker_is_skipped_until_its_probe_passes() {
    let a = FakeWorker::start("a").await;
    let b = FakeWorker::start("b").await;
    // Failed probes alone never mark a worker Unhealthy here, so only the
    // failed calls do; the failing probe keeps it from recovering early.
    let options = Options {
        probing: true,
        health: common_worker_routing::HealthConfig {
            probe_failure_threshold: u32::MAX,
            ..health_config()
        },
        ..Options::default()
    };
    let router = Harness::start_with(&[&a, &b], options).await;
    a.set(Behavior::Fail(Code::Internal));
    router.probe.set_failing(&a.url, true);

    let mut a_errors = 0;
    for _ in 0..50 {
        match router.call(router.action(support::body())).await {
            Err(status) => {
                assert_eq!(status.code(), Code::Internal);
                a_errors += 1;
            }
            Ok(bodies) => assert_eq!(bodies, vec!["b".to_string()]),
        }
        if router.registry.state(&a.url) == WorkerState::Unhealthy {
            break;
        }
    }
    assert_eq!(router.registry.state(&a.url), WorkerState::Unhealthy);
    assert!(
        a_errors >= 3,
        "passive_min_samples errors make it unhealthy"
    );

    let calls_before = a.call_count();
    for _ in 0..20 {
        assert_eq!(router.served_by().await, "b");
    }
    assert_eq!(
        a.call_count(),
        calls_before,
        "an unhealthy worker gets no calls"
    );

    a.set(Behavior::Echo);
    router.probe.set_failing(&a.url, false);
    assert!(
        eventually(ONE_SECOND, || router.registry.state(&a.url)
            != WorkerState::Unhealthy)
        .await
    );
    let mut served_by_a = false;
    for _ in 0..50 {
        if router.served_by().await == "a" {
            served_by_a = true;
            break;
        }
    }
    assert!(served_by_a, "a recovered worker takes calls again");
}

#[tokio::test]
async fn test_only_allowlisted_headers_reach_the_worker() {
    let a = FakeWorker::start("a").await;
    let router = Harness::start(&[&a]).await;

    let mut request = router.action(support::body());
    request.set_timeout(Duration::from_secs(2));
    request
        .metadata_mut()
        .insert("x-client-name", "web".parse().unwrap());
    request
        .metadata_mut()
        .insert("cookie", "sessionid=abc".parse().unwrap());
    request
        .metadata_mut()
        .insert("x-forwarded-for", "10.1.2.3".parse().unwrap());
    router.call(request).await.unwrap();

    let seen = a.calls().pop().unwrap();
    for (key, expected) in [
        ("authorization", "Bearer service-token"),
        ("x-connector-action", support::DEFAULT_ACTION),
        ("x-connector-idempotent", "true"),
        ("x-request-id", "req-123"),
    ] {
        assert_eq!(seen.get(key).unwrap(), expected, "{key}");
    }
    for key in ["x-client-name", "cookie", "x-forwarded-for"] {
        assert!(seen.get(key).is_none(), "{key} must not reach the worker");
    }

    let deadline_ms: u64 = seen
        .get("x-connector-deadline-ms")
        .unwrap()
        .to_str()
        .unwrap()
        .parse()
        .unwrap();
    assert!(deadline_ms > 0 && deadline_ms <= 2000, "got {deadline_ms}");
    let grpc_timeout = seen.get("grpc-timeout").unwrap().to_str().unwrap();
    let forwarded = connector_gateway_router::deadline::parse_grpc_timeout(grpc_timeout).unwrap();
    assert!(forwarded <= Duration::from_secs(2), "got {forwarded:?}");
}

#[tokio::test]
async fn test_slow_worker_yields_deadline_exceeded_at_the_deadline() {
    // (behavior, how the caller sets its budget)
    let cases = [
        (Behavior::Hang, "grpc-timeout"),
        (Behavior::Hang, "x-connector-deadline-ms"),
        (Behavior::FirstThenHang, "grpc-timeout"),
    ];
    for (behavior, budget_header) in cases {
        let a = FakeWorker::start("a").await;
        // A wide margin, so the router's answer beats the test client's own
        // `grpc-timeout` timer on a loaded runner.
        let settings = RouterSettings {
            deadline: DeadlinePolicy {
                margin: Duration::from_millis(150),
                ..RouterSettings::default().deadline
            },
            ..RouterSettings::default()
        };
        let options = Options {
            settings,
            ..Options::default()
        };
        let router = Harness::start_with(&[&a], options).await;
        a.set(behavior.clone());

        let mut request = router.action(support::body());
        if budget_header == "grpc-timeout" {
            request.set_timeout(Duration::from_millis(450));
        } else {
            request
                .metadata_mut()
                .insert("x-connector-deadline-ms", "450".parse().unwrap());
        }
        let start = Instant::now();
        let status = router.call(request).await.unwrap_err();
        let elapsed = start.elapsed();

        assert_eq!(
            status.code(),
            Code::DeadlineExceeded,
            "{behavior:?} {budget_header}: {status:?}"
        );
        assert_eq!(
            attempt_header(&status).as_deref(),
            Some("possibly_applied"),
            "{behavior:?} {budget_header}"
        );
        assert!(
            elapsed >= Duration::from_millis(280) && elapsed < ONE_SECOND,
            "{behavior:?} {budget_header}: took {elapsed:?}"
        );
        // A slow call is not the worker's fault.
        assert_eq!(router.registry.state(&a.url), WorkerState::Healthy);
    }
}

#[tokio::test]
async fn test_no_healthy_worker_is_unavailable_and_bounced() {
    let router = Harness::start(&[]).await;
    assert!(!router.pool.is_ready());

    let status = router
        .call(router.action(support::body()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::Unavailable);
    assert_eq!(attempt_header(&status).as_deref(), Some("bounced"));

    let a = FakeWorker::start("a").await;
    router.set_members(&[&a]);
    assert!(router.pool.is_ready());
}

#[tokio::test]
async fn test_worker_refusals_and_failures_are_classified() {
    // (worker behavior, code the caller sees, x-connector-attempt, counts against the worker)
    let cases = [
        (
            Behavior::Refuse(Code::Unavailable, "busy"),
            Code::ResourceExhausted,
            Some("bounced"),
            false,
        ),
        (
            Behavior::Refuse(Code::Unavailable, "draining"),
            Code::Unavailable,
            Some("bounced"),
            false,
        ),
        (
            Behavior::Refuse(Code::ResourceExhausted, "busy"),
            Code::ResourceExhausted,
            Some("bounced"),
            false,
        ),
        // Without the marker, nothing shows the worker did not start the call.
        (
            Behavior::Fail(Code::Unavailable),
            Code::Unavailable,
            Some("possibly_applied"),
            true,
        ),
        (
            Behavior::Fail(Code::ResourceExhausted),
            Code::ResourceExhausted,
            None,
            false,
        ),
        (
            Behavior::Fail(Code::InvalidArgument),
            Code::InvalidArgument,
            None,
            false,
        ),
        (Behavior::Fail(Code::Internal), Code::Internal, None, true),
    ];
    for (behavior, code, attempt, worker_error) in cases {
        let a = FakeWorker::start("a").await;
        let router = Harness::start(&[&a]).await;
        a.set(behavior.clone());
        for _ in 0..4 {
            let status = router
                .call(router.action(support::body()))
                .await
                .unwrap_err();
            assert_eq!(status.code(), code, "{behavior:?}");
            assert_eq!(attempt_header(&status).as_deref(), attempt, "{behavior:?}");
        }
        let expected = if worker_error {
            WorkerState::Unhealthy
        } else {
            WorkerState::Healthy
        };
        assert_eq!(router.registry.state(&a.url), expected, "{behavior:?}");
    }
}

#[tokio::test]
async fn test_refused_connection_is_bounced() {
    let closed = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", closed.local_addr().unwrap());
    drop(closed);

    let router = Harness::start(&[]).await;
    router.set_member_urls(&[&url]);
    let status = router
        .call(router.action(support::body()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::Unavailable, "{status:?}");
    assert_eq!(attempt_header(&status).as_deref(), Some("bounced"));
}

#[tokio::test]
async fn test_size_limits() {
    let a = FakeWorker::start("a").await;
    let router = Harness::start(&[&a]).await;

    let status = router
        .call(router.action(support::padded_body(1024 * 1024 + 1)))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::InvalidArgument);
    assert_eq!(
        a.call_count(),
        0,
        "an oversize request never reaches a worker"
    );

    router
        .call(router.action(support::padded_body(1024 * 1024)))
        .await
        .unwrap();

    // 17 results of 1 MiB cross the 16 MiB response limit on the last one.
    a.set(Behavior::Big {
        count: 17,
        size: 1024 * 1024,
    });
    let status = router
        .call(router.action(support::body()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::ResourceExhausted);
    assert_eq!(attempt_header(&status).as_deref(), Some("possibly_applied"));
    a.set(Behavior::Big {
        count: 15,
        size: 1024 * 1024,
    });
    assert_eq!(
        router
            .call(router.action(support::body()))
            .await
            .unwrap()
            .len(),
        15
    );
}

#[tokio::test]
async fn test_p2c_prefers_the_worker_with_fewer_calls_in_flight() {
    let a = FakeWorker::start("a").await;
    let b = FakeWorker::start("b").await;
    let router = Arc::new(Harness::start(&[&a]).await);
    a.set(Behavior::Hold);

    let mut held = Vec::new();
    for _ in 0..3 {
        let router = Arc::clone(&router);
        held.push(tokio::spawn(async move {
            router.call(router.action(support::body())).await
        }));
    }
    assert!(eventually(ONE_SECOND, || a.call_count() == 3).await);

    router.set_members(&[&a, &b]);
    for _ in 0..20 {
        assert_eq!(router.served_by().await, "b");
    }

    a.release(3);
    for call in held {
        assert_eq!(call.await.unwrap().unwrap(), vec!["a".to_string()]);
    }
}

#[tokio::test]
async fn test_gate_rejection_never_reaches_a_worker() {
    struct Deny(AtomicUsize);

    #[async_trait]
    impl CallGate for Deny {
        async fn admit(&self, call: &CallContext<'_>) -> Result<Admission, Status> {
            self.0.fetch_add(1, Ordering::SeqCst);
            assert_eq!(call.metadata.get("x-request-id").unwrap(), "req-123");
            Err(Status::permission_denied("not allowed"))
        }
    }

    let a = FakeWorker::start("a").await;
    let gate = Arc::new(Deny(AtomicUsize::new(0)));
    let gate_for_router: Arc<dyn CallGate> = gate.clone();
    let options = Options {
        customize: Box::new(move |router| router.with_gate(gate_for_router)),
        ..Options::default()
    };
    let router = Harness::start_with(&[&a], options).await;

    let status = router
        .call(router.action(support::body()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::PermissionDenied);
    assert_eq!(gate.0.load(Ordering::SeqCst), 1);
    assert_eq!(a.call_count(), 0);
}

#[tokio::test]
async fn test_list_actions_passes_through_and_other_methods_are_unimplemented() {
    let a = FakeWorker::start("a").await;
    let router = Harness::start(&[&a]).await;
    let mut client = router.client.clone();

    let mut actions = client.list_actions(Empty {}).await.unwrap().into_inner();
    let first = actions.message().await.unwrap().unwrap();
    assert_eq!(first.description, "a");
    assert!(actions.message().await.unwrap().is_none());

    let status = client
        .do_get(Ticket {
            ticket: Default::default(),
        })
        .await
        .err()
        .unwrap();
    assert_eq!(status.code(), Code::Unimplemented);
}

#[tokio::test]
async fn test_caller_that_stops_reading_frees_the_worker_at_the_deadline() {
    // (worker behavior, response limit): the worker is still sending when the
    // caller stops (100 MiB fits in no buffer), or it already finished (12 MiB
    // waits in the router's queue and the HTTP/2 windows).
    let cases = [
        (
            Behavior::Big {
                count: 200,
                size: 512 * 1024,
            },
            256 * 1024 * 1024,
        ),
        (
            Behavior::Big {
                count: 3,
                size: 4 * 1024 * 1024,
            },
            16 * 1024 * 1024,
        ),
    ];
    for (behavior, max_response_bytes) in cases {
        let a = FakeWorker::start("a").await;
        let options = Options {
            settings: RouterSettings {
                max_response_bytes,
                ..RouterSettings::default()
            },
            ..Options::default()
        };
        let router = Harness::start_with(&[&a], options).await;
        a.set(behavior.clone());

        let mut request = router.action(support::body());
        request
            .metadata_mut()
            .insert("x-connector-deadline-ms", "2000".parse().unwrap());
        let mut client = router.client.clone();
        let mut stream = client.do_action(request).await.unwrap().into_inner();
        stream.message().await.unwrap().unwrap();

        assert!(
            eventually(Duration::from_secs(5), || router
                .pool
                .backends()
                .in_flight(&a.url)
                == 0)
            .await,
            "{behavior:?}: the relay must release the worker"
        );
        // Wait past the deadline before reading on.
        tokio::time::sleep(Duration::from_millis(2500)).await;
        let status = loop {
            match stream.message().await {
                Ok(Some(_)) => continue,
                Ok(None) => panic!("{behavior:?}: the stream must not end as if it were complete"),
                Err(status) => break status,
            }
        };
        assert_eq!(status.code(), Code::DeadlineExceeded, "{behavior:?}");
        assert_eq!(
            attempt_header(&status).as_deref(),
            Some("possibly_applied"),
            "{behavior:?}"
        );
    }
}
