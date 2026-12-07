//! The retries in `ConnectorRouter::forward`, against fake workers.

mod support;

use std::time::Duration;

use connector_gateway_router::service::{ATTEMPT_HEADER, MAX_ATTEMPTS, NON_IDEMPOTENT_ACTIONS};
use support::{eventually, Behavior, CrashableWorker, FakeWorker, Harness};
use tokio::time::Instant;
use tonic::{Code, Request, Status};

use connector_gateway_router::proto::Action;

const ONE_SECOND: Duration = Duration::from_secs(1);

fn attempt_header(status: &Status) -> Option<String> {
    status
        .metadata()
        .get(ATTEMPT_HEADER)
        .map(|v| v.to_str().unwrap().to_string())
}

fn with_idempotent(mut request: Request<Action>, idempotent: &str) -> Request<Action> {
    request
        .metadata_mut()
        .insert("x-connector-idempotent", idempotent.parse().unwrap());
    request
}

fn deadline_header(worker: &FakeWorker, call: usize) -> u64 {
    worker.calls()[call]
        .get("x-connector-deadline-ms")
        .unwrap()
        .to_str()
        .unwrap()
        .parse()
        .unwrap()
}

#[tokio::test]
async fn test_bounced_call_moves_to_another_worker() {
    // Busy or draining (UNAVAILABLE), busy (RESOURCE_EXHAUSTED), for an
    // action that is not idempotent: no worker started it, so any action
    // may move.
    for code in [Code::Unavailable, Code::ResourceExhausted] {
        let a = FakeWorker::start("a").await;
        let b = FakeWorker::start("b").await;
        let router = Harness::start(&[&a, &b]).await;
        a.set(Behavior::Fail(code));

        for _ in 0..20 {
            let request = with_idempotent(router.action(b"{}".to_vec()), "false");
            assert_eq!(router.call(request).await.unwrap(), vec!["b".to_string()]);
        }
        assert!(
            a.call_count() > 0,
            "{code:?}: a must have bounced some calls"
        );
        assert_eq!(b.call_count(), 20, "{code:?}");
    }
}

#[tokio::test]
async fn test_refused_connection_moves_to_another_worker() {
    let closed = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", closed.local_addr().unwrap());
    drop(closed);
    let b = FakeWorker::start("b").await;
    let router = Harness::start(&[]).await;
    router.set_members_and_urls(&[&b], &[&url]);

    for _ in 0..10 {
        let request = with_idempotent(router.action(b"{}".to_vec()), "false");
        assert_eq!(router.call(request).await.unwrap(), vec!["b".to_string()]);
    }
}

#[tokio::test]
async fn test_three_bounces_are_unavailable() {
    let workers = [
        FakeWorker::start("a").await,
        FakeWorker::start("b").await,
        FakeWorker::start("c").await,
        FakeWorker::start("d").await,
    ];
    let members: Vec<&FakeWorker> = workers.iter().collect();
    let router = Harness::start(&members).await;
    for worker in &workers {
        worker.set(Behavior::Fail(Code::Unavailable));
    }

    let status = router
        .call(router.action(b"{}".to_vec()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::Unavailable);
    assert_eq!(attempt_header(&status).as_deref(), Some("bounced"));

    let counts: Vec<usize> = workers.iter().map(FakeWorker::call_count).collect();
    assert_eq!(counts.iter().sum::<usize>(), MAX_ATTEMPTS, "{counts:?}");
    assert!(
        counts.iter().all(|c| *c <= 1),
        "each attempt goes to a worker not tried before: {counts:?}"
    );
}

#[tokio::test]
async fn test_bounce_with_no_other_worker_returns_the_workers_answer() {
    let a = FakeWorker::start("a").await;
    let router = Harness::start(&[&a]).await;
    a.set(Behavior::Fail(Code::ResourceExhausted));

    let status = router
        .call(router.action(b"{}".to_vec()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::ResourceExhausted);
    assert_eq!(attempt_header(&status).as_deref(), Some("bounced"));
    assert_eq!(a.call_count(), 1, "a call never goes twice to one worker");
}

fn with_action(mut request: Request<Action>, action: &str) -> Request<Action> {
    request.get_mut().r#type = action.to_string();
    request
        .metadata_mut()
        .insert("x-connector-action", action.parse().unwrap());
    request
}

/// One call of `action` to a crashing worker `a`, with `b` healthy: whether
/// the call moves to `b` depends on `x-connector-idempotent` and the action.
async fn crash_mid_call(action: &str, idempotent: &str) -> (Result<Vec<String>, Status>, usize) {
    let a = CrashableWorker::start("a").await;
    let b = FakeWorker::start("b").await;
    let router = std::sync::Arc::new(Harness::start(&[]).await);
    // Only `a` is a member when the call starts, so it goes there first.
    router.set_member_urls(&[&a.url]);
    a.worker.set(Behavior::Hang);

    let call = {
        let router = std::sync::Arc::clone(&router);
        let request = with_action(router.action(b"{}".to_vec()), action);
        let request = with_idempotent(request, idempotent);
        tokio::spawn(async move { router.call(request).await })
    };
    assert!(eventually(ONE_SECOND, || a.worker.call_count() == 1).await);
    router.set_members_and_urls(&[&b], &[&a.url]);
    a.crash();

    let result = call.await.unwrap();
    (result, b.call_count())
}

#[tokio::test]
async fn test_possibly_applied_call_is_not_retried_unless_idempotent() {
    for idempotent in ["false", "", "yes"] {
        let (result, b_calls) = crash_mid_call("source.get_schemas", idempotent).await;
        let status = result.unwrap_err();
        assert_eq!(
            status.code(),
            Code::Unavailable,
            "{idempotent:?}: {status:?}"
        );
        assert_eq!(
            attempt_header(&status).as_deref(),
            Some("possibly_applied"),
            "{idempotent:?}"
        );
        assert_eq!(
            b_calls, 0,
            "{idempotent:?}: the call must not be sent twice"
        );
    }
}

#[tokio::test]
async fn test_possibly_applied_idempotent_call_moves_to_another_worker() {
    for idempotent in ["true", "True"] {
        let (result, b_calls) = crash_mid_call("source.get_schemas", idempotent).await;
        assert_eq!(result.unwrap(), vec!["b".to_string()], "{idempotent:?}");
        assert_eq!(b_calls, 1, "{idempotent:?}");
    }
}

#[tokio::test]
async fn test_possibly_applied_non_idempotent_action_is_not_retried_with_the_header() {
    for action in NON_IDEMPOTENT_ACTIONS {
        let (result, b_calls) = crash_mid_call(action, "true").await;
        let status = result.unwrap_err();
        assert_eq!(status.code(), Code::Unavailable, "{action}: {status:?}");
        assert_eq!(
            attempt_header(&status).as_deref(),
            Some("possibly_applied"),
            "{action}"
        );
        assert_eq!(b_calls, 0, "{action}: the contract forbids a second run");
    }
}

#[tokio::test]
async fn test_delivered_application_error_is_not_retried() {
    for code in [
        Code::InvalidArgument,
        Code::Internal,
        Code::Unauthenticated,
        Code::DeadlineExceeded,
    ] {
        let a = FakeWorker::start("a").await;
        let b = FakeWorker::start("b").await;
        let router = Harness::start(&[&a, &b]).await;
        a.set(Behavior::Fail(code));

        let mut errors = 0;
        for _ in 0..10 {
            // Idempotent, so only the outcome stops the retry.
            match router.call(router.action(b"{}".to_vec())).await {
                Ok(bodies) => assert_eq!(bodies, vec!["b".to_string()]),
                Err(status) => {
                    assert_eq!(status.code(), code);
                    assert_eq!(attempt_header(&status), None);
                    errors += 1;
                }
            }
        }
        assert_eq!(a.call_count(), errors, "{code:?}");
        assert_eq!(
            b.call_count(),
            10 - errors,
            "{code:?}: a call that a answered never also goes to b"
        );
    }
}

#[tokio::test]
async fn test_retries_stay_within_the_deadline() {
    let a = FakeWorker::start("a").await;
    let b = FakeWorker::start("b").await;
    let c = FakeWorker::start("c").await;
    let router = Harness::start(&[&a, &b, &c]).await;
    for worker in [&a, &b, &c] {
        worker.set(Behavior::SlowFail(
            Duration::from_millis(200),
            Code::Unavailable,
        ));
    }

    let mut request = router.action(b"{}".to_vec());
    request
        .metadata_mut()
        .insert("x-connector-deadline-ms", "350".parse().unwrap());
    let start = Instant::now();
    let status = router.call(request).await.unwrap_err();
    let elapsed = start.elapsed();

    assert_eq!(status.code(), Code::DeadlineExceeded, "{status:?}");
    assert!(
        elapsed < Duration::from_millis(350),
        "the router answers by the deadline: {elapsed:?}"
    );
    let workers = [&a, &b, &c];
    let tried: Vec<&&FakeWorker> = workers.iter().filter(|w| w.call_count() > 0).collect();
    assert_eq!(tried.len(), 2, "no time is left for a third attempt");
    assert!(workers.iter().all(|w| w.call_count() <= 1));

    // The second attempt carries the time left after the first.
    let first = deadline_header(tried[0], 0);
    let second = deadline_header(tried[1], 0);
    let (first, second) = (first.max(second), first.min(second));
    assert!(first <= 300, "first attempt budget {first}");
    assert!(
        second <= first - 150,
        "retry budget {second} after first {first}"
    );
}
