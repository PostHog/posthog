//! The checks against the generated contract table, through the router.

mod support;

use std::time::Duration;

use connector_gateway_router::contract::{
    action_spec, ACTIONS, CONTRACT_VERSION, MIN_CONTRACT_VERSION,
};
use connector_gateway_router::deadline::DeadlinePolicy;
use connector_gateway_router::proto::Action;
use connector_gateway_router::service::RouterSettings;
use support::{contract_body, signed_action, FakeWorker, Harness, Options};
use tonic::{Code, Request};

fn with_type(mut request: Request<Action>, action: &str) -> Request<Action> {
    request.get_mut().r#type = action.to_string();
    request
}

fn deadline_sent(worker: &FakeWorker) -> Duration {
    let millis: u64 = worker
        .calls()
        .last()
        .unwrap()
        .get("x-connector-deadline-ms")
        .unwrap()
        .to_str()
        .unwrap()
        .parse()
        .unwrap();
    Duration::from_millis(millis)
}

#[tokio::test]
async fn test_every_contract_action_reaches_a_worker() {
    let a = FakeWorker::start("a").await;
    let router = Harness::start_with_token_gate(&[&a]).await;
    for spec in &ACTIONS {
        let request = signed_action(spec.name, &contract_body(spec.name));
        assert_eq!(
            router.call(request).await.unwrap(),
            vec!["a".to_string()],
            "{}",
            spec.name
        );
    }
    assert_eq!(a.call_count(), ACTIONS.len());
}

#[tokio::test]
async fn test_unknown_action_is_refused_before_routing() {
    let a = FakeWorker::start("a").await;
    let router = Harness::start(&[&a]).await;
    let unknown = [
        "source.retired_action",
        "destination.check",
        "source.a_future_action",
        "health",
        "",
    ];
    for name in unknown {
        assert!(action_spec(name).is_none(), "{name}");
        let in_type = with_type(router.action(contract_body(name)), name);
        let mut in_header = router.action(support::body());
        in_header
            .metadata_mut()
            .insert("x-connector-action", name.parse().unwrap());
        for request in [in_type, in_header] {
            let status = router.call(request).await.unwrap_err();
            assert_eq!(status.code(), Code::InvalidArgument, "{name:?}: {status:?}");
        }
    }
    assert_eq!(a.call_count(), 0, "no unknown action reaches a worker");
}

#[tokio::test]
async fn test_contract_version_window() {
    let a = FakeWorker::start("a").await;
    let router = Harness::start(&[&a]).await;
    let body = |version: i64| {
        format!(
            r#"{{"contract_version":{version},"action":"{}"}}"#,
            support::DEFAULT_ACTION
        )
        .into_bytes()
    };

    let newest = i64::from(CONTRACT_VERSION);
    let oldest = i64::from(MIN_CONTRACT_VERSION);
    for accepted in [oldest, newest] {
        assert!(router.call(router.action(body(accepted))).await.is_ok());
    }
    let calls = a.call_count();

    let refused = [
        body(newest + 1),
        body(oldest - 1),
        br#"{"action":"source.discover_schemas"}"#.to_vec(),
        br#"{"contract_version":"1"}"#.to_vec(),
        b"not json".to_vec(),
    ];
    for body in refused {
        let status = router.call(router.action(body.clone())).await.unwrap_err();
        assert_eq!(
            status.code(),
            Code::InvalidArgument,
            "{}",
            String::from_utf8_lossy(&body)
        );
    }
    assert_eq!(a.call_count(), calls, "a refused version reaches no worker");
}

#[tokio::test]
async fn test_action_default_and_hard_cap_set_the_worker_deadline() {
    // A router maximum above every action cap, so only the action caps bind.
    let settings = RouterSettings {
        deadline: DeadlinePolicy {
            default: Duration::from_secs(5),
            max: Duration::from_secs(600),
            margin: Duration::from_millis(50),
        },
        ..RouterSettings::default()
    };
    let a = FakeWorker::start("a").await;
    let options = Options {
        settings,
        ..Options::default()
    };
    let router = Harness::start_with(&[&a], options).await;
    for spec in &ACTIONS {
        let default = Duration::from_millis(spec.default_timeout_ms);
        let cap = Duration::from_millis(spec.max_timeout_ms);
        // (caller budget in ms, the budget the worker gets at most)
        let cases = [
            (None, default),
            (Some(cap.as_millis() as u64 / 2), cap / 2),
            (Some(cap.as_millis() as u64 + 30_000), cap),
        ];
        for (budget, at_most) in cases {
            let mut request = with_type(router.action(contract_body(spec.name)), spec.name);
            request
                .metadata_mut()
                .insert("x-connector-action", spec.name.parse().unwrap());
            if let Some(ms) = budget {
                request
                    .metadata_mut()
                    .insert("x-connector-deadline-ms", ms.to_string().parse().unwrap());
            }
            router.call(request).await.unwrap();

            let sent = deadline_sent(&a);
            let context = format!("{} {budget:?}", spec.name);
            assert!(
                sent <= at_most,
                "{context}: sent {sent:?}, at most {at_most:?}"
            );
            // Less only by the margin and the time the call took.
            assert!(
                sent + Duration::from_secs(1) >= at_most,
                "{context}: sent {sent:?}, expected about {at_most:?}"
            );
        }
    }
}

#[tokio::test]
async fn test_body_is_parsed_only_after_the_token_check() {
    let a = FakeWorker::start("a").await;
    let router = Harness::start_with_token_gate(&[&a]).await;
    // An unsigned call with a body the version check would refuse gets
    // `UNAUTHENTICATED`: the gate runs before the router parses the body.
    let mut request = router.action(b"not json".to_vec());
    request.metadata_mut().remove("authorization");
    let status = router.call(request).await.unwrap_err();
    assert_eq!(status.code(), Code::Unauthenticated, "{status:?}");

    // A signed call with a bad version passes the gate, then gets
    // `INVALID_ARGUMENT`.
    let body = format!(
        r#"{{"contract_version":99,"action":"{}"}}"#,
        support::DEFAULT_ACTION
    );
    let status = router
        .call(signed_action(support::DEFAULT_ACTION, body.as_bytes()))
        .await
        .unwrap_err();
    assert_eq!(status.code(), Code::InvalidArgument, "{status:?}");
    assert_eq!(a.call_count(), 0);
}
