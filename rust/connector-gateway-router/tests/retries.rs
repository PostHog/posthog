//! The retries in `ConnectorRouter::forward`, against fake workers. Calls go
//! through the production token gate unless a test says otherwise, because
//! the verified action decides whether a call is idempotent.

mod support;

use std::sync::Arc;
use std::time::Duration;

use connector_gateway_router::contract::ACTIONS;
use connector_gateway_router::proto::Action;
use connector_gateway_router::service::{ATTEMPT_HEADER, MAX_ATTEMPTS};
use support::{
    contract_body, eventually, signed_action, Behavior, CrashableWorker, FakeWorker, Harness,
};
use tonic::{Code, Request, Status};

const ONE_SECOND: Duration = Duration::from_secs(1);
const READ: &str = "source.discover_schemas";
const WRITE: &str = "webhook.create";

fn attempt_header(status: &Status) -> Option<String> {
    status
        .metadata()
        .get(ATTEMPT_HEADER)
        .map(|v| v.to_str().unwrap().to_string())
}

fn with_idempotent_header(mut request: Request<Action>, value: &str) -> Request<Action> {
    request
        .metadata_mut()
        .insert("x-connector-idempotent", value.parse().unwrap());
    request
}

fn call(action: &str) -> Request<Action> {
    signed_action(action, &contract_body(action))
}

fn deadline_header(worker: &FakeWorker) -> u64 {
    worker.calls()[0]
        .get("x-connector-deadline-ms")
        .unwrap()
        .to_str()
        .unwrap()
        .parse()
        .unwrap()
}

#[tokio::test]
async fn test_marked_refusal_moves_to_another_worker_for_any_action() {
    for (code, reason) in [
        (Code::Unavailable, "busy"),
        (Code::Unavailable, "draining"),
        (Code::ResourceExhausted, "busy"),
    ] {
        let a = FakeWorker::start("a").await;
        let b = FakeWorker::start("b").await;
        let router = Harness::start_with_token_gate(&[&a, &b]).await;
        a.set(Behavior::Refuse(code, reason));

        for _ in 0..20 {
            assert_eq!(
                router.call(call(WRITE)).await.unwrap(),
                vec!["b".to_string()]
            );
        }
        assert!(
            a.call_count() > 0,
            "{code:?} {reason}: a must refuse some calls"
        );
        assert_eq!(b.call_count(), 20, "{code:?} {reason}");
    }
}

#[tokio::test]
async fn test_refused_connection_moves_to_another_worker() {
    let closed = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", closed.local_addr().unwrap());
    drop(closed);
    let b = FakeWorker::start("b").await;
    let router = Harness::start_with_token_gate(&[]).await;
    router.set_members_and_urls(&[&b], &[&url]);

    for _ in 0..10 {
        assert_eq!(
            router.call(call(WRITE)).await.unwrap(),
            vec!["b".to_string()]
        );
    }
}

/// Without the refusal marker, a worker may have started the call before it
/// answered `UNAVAILABLE` (or a proxy answered for it), so a non-idempotent
/// call is never sent again. `RESOURCE_EXHAUSTED` without the marker is the
/// worker's own answer.
#[tokio::test]
async fn test_unmarked_unavailable_and_resource_exhausted_are_not_resent_for_a_write() {
    for (code, header) in [
        (Code::Unavailable, Some("possibly_applied")),
        (Code::ResourceExhausted, None),
    ] {
        let a = FakeWorker::start("a").await;
        let b = FakeWorker::start("b").await;
        let router = Harness::start_with_token_gate(&[&a, &b]).await;
        a.set(Behavior::Fail(code));

        let mut errors = 0;
        for _ in 0..10 {
            match router.call(call(WRITE)).await {
                Ok(bodies) => assert_eq!(bodies, vec!["b".to_string()]),
                Err(status) => {
                    assert_eq!(status.code(), code);
                    assert_eq!(attempt_header(&status).as_deref(), header, "{code:?}");
                    errors += 1;
                }
            }
        }
        assert!(errors > 0, "{code:?}: a must answer some calls");
        assert_eq!(a.call_count(), errors, "{code:?}");
        assert_eq!(
            b.call_count(),
            10 - errors,
            "{code:?}: a call that a answered never also goes to b"
        );
    }
}

#[tokio::test]
async fn test_unmarked_unavailable_is_resent_for_an_idempotent_action() {
    let a = FakeWorker::start("a").await;
    let b = FakeWorker::start("b").await;
    let router = Harness::start_with_token_gate(&[&a, &b]).await;
    a.set(Behavior::Fail(Code::Unavailable));

    for _ in 0..10 {
        assert_eq!(
            router.call(call(READ)).await.unwrap(),
            vec!["b".to_string()]
        );
    }
    assert!(a.call_count() > 0);
}

#[tokio::test]
async fn test_three_refusals_are_bounced() {
    let workers = [
        FakeWorker::start("a").await,
        FakeWorker::start("b").await,
        FakeWorker::start("c").await,
        FakeWorker::start("d").await,
    ];
    let members: Vec<&FakeWorker> = workers.iter().collect();
    let router = Harness::start_with_token_gate(&members).await;
    for worker in &workers {
        worker.set(Behavior::Refuse(Code::Unavailable, "busy"));
    }

    let status = router.call(call(WRITE)).await.unwrap_err();
    assert_eq!(status.code(), Code::ResourceExhausted);
    assert_eq!(attempt_header(&status).as_deref(), Some("bounced"));

    let counts: Vec<usize> = workers.iter().map(FakeWorker::call_count).collect();
    assert_eq!(counts.iter().sum::<usize>(), MAX_ATTEMPTS, "{counts:?}");
    assert!(
        counts.iter().all(|c| *c <= 1),
        "each attempt goes to a worker not tried before: {counts:?}"
    );
}

#[tokio::test]
async fn test_refusal_with_no_other_worker_returns_the_refusal() {
    let a = FakeWorker::start("a").await;
    let router = Harness::start_with_token_gate(&[&a]).await;
    a.set(Behavior::Refuse(Code::ResourceExhausted, "busy"));

    let status = router.call(call(WRITE)).await.unwrap_err();
    assert_eq!(status.code(), Code::ResourceExhausted);
    assert_eq!(attempt_header(&status).as_deref(), Some("bounced"));
    assert_eq!(a.call_count(), 1, "a call never goes twice to one worker");
}

/// What one call did when its first worker died with the call in flight.
struct Crash {
    result: Result<Vec<String>, Status>,
    /// Calls that each of the other workers got.
    other_calls: Vec<usize>,
}

/// Send `request` to a worker `a` that dies with the call in flight, while
/// one more worker per entry of `others` is in the pool with that behavior.
async fn crash_mid_call(token_gate: bool, request: Request<Action>, others: &[Behavior]) -> Crash {
    let a = CrashableWorker::start("a").await;
    let mut workers = Vec::new();
    for (i, behavior) in others.iter().enumerate() {
        let worker = FakeWorker::start(&format!("w{i}")).await;
        worker.set(behavior.clone());
        workers.push(worker);
    }
    let router = if token_gate {
        Harness::start_with_token_gate(&[]).await
    } else {
        Harness::start(&[]).await
    };
    let router = Arc::new(router);
    // Only `a` is a member when the call starts, so it goes there first.
    router.set_member_urls(&[&a.url]);
    a.worker.set(Behavior::Hang);

    let pending = {
        let router = Arc::clone(&router);
        tokio::spawn(async move { router.call(request).await })
    };
    assert!(eventually(ONE_SECOND, || a.worker.call_count() == 1).await);
    let members: Vec<&FakeWorker> = workers.iter().collect();
    router.set_members_and_urls(&members, &[&a.url]);
    a.crash();

    Crash {
        result: pending.await.unwrap(),
        other_calls: workers.iter().map(FakeWorker::call_count).collect(),
    }
}

fn assert_possibly_applied(status: &Status, code: Code, context: &str) {
    assert_eq!(status.code(), code, "{context}: {status:?}");
    assert_eq!(
        attempt_header(status).as_deref(),
        Some("possibly_applied"),
        "{context}"
    );
}

#[tokio::test]
async fn test_possibly_applied_write_is_never_resent_whatever_the_header_says() {
    let writes = ACTIONS.iter().filter(|spec| !spec.idempotent);
    for action in writes.map(|spec| spec.name) {
        for header in ["true", "false"] {
            let request = with_idempotent_header(call(action), header);
            let crash = crash_mid_call(true, request, &[Behavior::Echo]).await;
            let context = format!("{action} {header}");
            assert_possibly_applied(&crash.result.unwrap_err(), Code::Unavailable, &context);
            assert_eq!(crash.other_calls, vec![0], "{context}: must not run twice");
        }
    }
}

#[tokio::test]
async fn test_possibly_applied_idempotent_action_moves_unless_the_header_lowers_it() {
    let idempotent = ACTIONS.iter().filter(|spec| spec.idempotent);
    for action in idempotent.map(|spec| spec.name) {
        // (x-connector-idempotent, whether the call moves to another worker)
        for (header, moves) in [(None, true), (Some("true"), true), (Some("false"), false)] {
            let mut request = call(action);
            if let Some(value) = header {
                request = with_idempotent_header(request, value);
            }
            let crash = crash_mid_call(true, request, &[Behavior::Echo]).await;
            let context = format!("{action} {header:?}");
            if moves {
                assert_eq!(crash.result.unwrap(), vec!["w0".to_string()], "{context}");
                assert_eq!(crash.other_calls, vec![1], "{context}");
            } else {
                assert_possibly_applied(&crash.result.unwrap_err(), Code::Unavailable, &context);
                assert_eq!(crash.other_calls, vec![0], "{context}");
            }
        }
    }
}

#[tokio::test]
async fn test_open_gate_never_resends_a_possibly_applied_call() {
    // The open gate verifies no action, so no call counts as idempotent.
    let harness_action = Request::new(Action {
        r#type: READ.to_string(),
        body: contract_body(READ),
    });
    let request = with_idempotent_header(harness_action, "true");
    let crash = crash_mid_call(false, request, &[Behavior::Echo]).await;
    assert_possibly_applied(&crash.result.unwrap_err(), Code::Unavailable, "open gate");
    assert_eq!(crash.other_calls, vec![0]);
}

#[tokio::test]
async fn test_later_bounces_keep_the_call_possibly_applied() {
    let busy = Behavior::Refuse(Code::Unavailable, "busy");
    let crash = crash_mid_call(true, call(READ), &[busy.clone(), busy]).await;
    assert_possibly_applied(&crash.result.unwrap_err(), Code::Unavailable, "bounces");
    assert_eq!(crash.other_calls, vec![1, 1]);
}

#[tokio::test]
async fn test_later_worker_error_keeps_the_call_possibly_applied() {
    let crash = crash_mid_call(true, call(READ), &[Behavior::Fail(Code::InvalidArgument)]).await;
    assert_possibly_applied(
        &crash.result.unwrap_err(),
        Code::InvalidArgument,
        "worker error",
    );
    assert_eq!(crash.other_calls, vec![1]);
}

#[tokio::test]
async fn test_delivered_application_error_is_not_retried() {
    for code in [
        Code::InvalidArgument,
        Code::Internal,
        Code::Unauthenticated,
        Code::DeadlineExceeded,
        Code::ResourceExhausted,
    ] {
        let a = FakeWorker::start("a").await;
        let b = FakeWorker::start("b").await;
        let router = Harness::start_with_token_gate(&[&a, &b]).await;
        a.set(Behavior::Fail(code));

        let mut errors = 0;
        for _ in 0..10 {
            // An idempotent action, so only the outcome stops the retry.
            match router.call(call(READ)).await {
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
    let workers = [
        FakeWorker::start("a").await,
        FakeWorker::start("b").await,
        FakeWorker::start("c").await,
    ];
    let members: Vec<&FakeWorker> = workers.iter().collect();
    let router = Harness::start_with_token_gate(&members).await;
    // Each worker refuses only after most of the budget is gone.
    for worker in &workers {
        worker.set(Behavior::SlowRefuse(Duration::from_millis(200), "busy"));
    }

    let mut request = call(WRITE);
    request
        .metadata_mut()
        .insert("x-connector-deadline-ms", "350".parse().unwrap());
    let status = router.call(request).await.unwrap_err();

    assert_eq!(status.code(), Code::DeadlineExceeded, "{status:?}");
    let mut budgets: Vec<u64> = workers
        .iter()
        .filter(|w| w.call_count() > 0)
        .map(|w| {
            assert_eq!(w.call_count(), 1);
            deadline_header(w)
        })
        .collect();
    assert!(
        (1..MAX_ATTEMPTS).contains(&budgets.len()),
        "the deadline ends the retries before the last attempt: {budgets:?}"
    );
    // Each attempt carries only the time left, so the budgets shrink.
    budgets.sort_unstable_by(|x, y| y.cmp(x));
    assert!(budgets[0] <= 350, "{budgets:?}");
    for pair in budgets.windows(2) {
        assert!(pair[1] < pair[0], "{budgets:?}");
    }
}
