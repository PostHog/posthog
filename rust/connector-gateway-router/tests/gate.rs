//! `TokenGate` in front of fake workers: the token check and the team caps.

mod support;

use std::sync::Arc;
use std::time::Duration;

use connector_gateway_router::auth::{body_sha256, unix_now, SigningKeys, TokenVerifier};
use connector_gateway_router::contract::LIST_ACTIONS_SCOPE;
use connector_gateway_router::gate::{CallGate, TokenGate};
use connector_gateway_router::limits::{TeamCapOverrides, TeamLimits};
use connector_gateway_router::proto::{Action, Empty};
use connector_gateway_router::service::{RouterSettings, ATTEMPT_HEADER};
use jsonwebtoken::{encode, Algorithm, EncodingKey, Header};
use serde_json::{json, Value};
use support::{eventually, Behavior, FakeWorker, Harness, Options};
use tonic::{Code, Request};

const KEY: &str = "integration-test-key";
const ONE_SECOND: Duration = Duration::from_secs(1);
const BODY: &[u8] = br#"{"contract_version":1,"action":"source.discover_schemas"}"#;

fn sign(claims: &Value, key: &str) -> String {
    encode(
        &Header::new(Algorithm::HS256),
        claims,
        &EncodingKey::from_secret(key.as_bytes()),
    )
    .unwrap()
}

fn claims(team_id: i64) -> Value {
    json!({
        "team_id": team_id,
        "action": "source.discover_schemas",
        "request_id": "req-123",
        "body_sha256": body_sha256(BODY),
        "exp": unix_now() as i64 + 60,
        "aud": "posthog:connector_gateway",
    })
}

fn request(token: Option<&str>, body: &[u8]) -> Request<Action> {
    let mut request = Request::new(Action {
        r#type: "source.discover_schemas".to_string(),
        body: body.to_vec(),
    });
    let md = request.metadata_mut();
    if let Some(token) = token {
        md.insert("authorization", format!("Bearer {token}").parse().unwrap());
    }
    md.insert(
        "x-connector-action",
        "source.discover_schemas".parse().unwrap(),
    );
    md.insert("x-connector-idempotent", "true".parse().unwrap());
    md.insert("x-request-id", "req-123".parse().unwrap());
    request
}

fn signed(team_id: i64) -> Request<Action> {
    request(Some(&sign(&claims(team_id), KEY)), BODY)
}

fn gate(keys: &[&str], limits: Arc<TeamLimits>, clock: fn() -> f64) -> Arc<dyn CallGate> {
    let keys = SigningKeys::new(keys.iter().map(|k| k.to_string()));
    Arc::new(TokenGate::new(
        TokenVerifier::new(&keys).with_clock(clock),
        limits,
    ))
}

async fn harness(workers: &[&FakeWorker], limits: Arc<TeamLimits>) -> Harness {
    harness_with(workers, gate(&[KEY], limits, unix_now)).await
}

async fn harness_with(workers: &[&FakeWorker], gate: Arc<dyn CallGate>) -> Harness {
    let options = Options {
        customize: Box::new(move |router| router.with_gate(gate)),
        ..Options::default()
    };
    Harness::start_with(workers, options).await
}

fn no_caps() -> Arc<TeamLimits> {
    Arc::new(TeamLimits::new(1000, &TeamCapOverrides::default(), 1))
}

#[tokio::test]
async fn test_valid_token_passes_and_reaches_the_worker() {
    let a = FakeWorker::start("a").await;
    let router = harness(&[&a], no_caps()).await;
    let token = sign(&claims(7), KEY);

    let bodies = router.call(request(Some(&token), BODY)).await.unwrap();
    assert_eq!(bodies, vec!["a".to_string()]);
    assert_eq!(
        a.calls()[0].get("authorization").unwrap(),
        format!("Bearer {token}").as_str(),
        "the worker checks the token again"
    );
}

#[tokio::test]
async fn test_refused_tokens_never_reach_a_worker() {
    let with = |field: &str, value: Value| {
        let mut c = claims(7);
        c[field] = value;
        sign(&c, KEY)
    };
    let valid = sign(&claims(7), KEY);
    let other_action = |mut r: Request<Action>| {
        r.metadata_mut()
            .insert("x-connector-action", "source.validate".parse().unwrap());
        r
    };
    let other_type = |mut r: Request<Action>| {
        r.get_mut().r#type = "source.validate".to_string();
        r
    };
    let other_request_id = |mut r: Request<Action>| {
        r.metadata_mut()
            .insert("x-request-id", "req-999".parse().unwrap());
        r
    };
    let no_request_id = |mut r: Request<Action>| {
        r.metadata_mut().remove("x-request-id");
        r
    };
    let basic = |mut r: Request<Action>| {
        r.metadata_mut()
            .insert("authorization", "Basic abc".parse().unwrap());
        r
    };
    let unchanged = |r: Request<Action>| r;
    // A second value of a checked header, so the worker could read another
    // one than the router checked.
    let second_authorization = |mut r: Request<Action>| {
        r.metadata_mut()
            .append("authorization", "Bearer other".parse().unwrap());
        r
    };
    let second_action = |mut r: Request<Action>| {
        r.metadata_mut()
            .append("x-connector-action", "webhook.create".parse().unwrap());
        r
    };
    let second_request_id = |mut r: Request<Action>| {
        r.metadata_mut()
            .append("x-request-id", "req-999".parse().unwrap());
        r
    };

    #[allow(clippy::type_complexity)]
    let cases: Vec<(
        &str,
        Request<Action>,
        fn(Request<Action>) -> Request<Action>,
    )> = vec![
        (
            "second authorization",
            request(Some(&valid), BODY),
            second_authorization,
        ),
        (
            "second action header",
            request(Some(&valid), BODY),
            second_action,
        ),
        (
            "second request id",
            request(Some(&valid), BODY),
            second_request_id,
        ),
        (
            "expired",
            request(Some(&with("exp", json!(unix_now() as i64 - 1))), BODY),
            unchanged,
        ),
        (
            "wrong audience",
            request(Some(&with("aud", json!("posthog:exported_asset"))), BODY),
            unchanged,
        ),
        (
            "bad signature",
            request(Some(&sign(&claims(7), "another-key")), BODY),
            unchanged,
        ),
        ("missing header", request(None, BODY), unchanged),
        ("not bearer", request(Some(&valid), BODY), basic),
        ("action header", request(Some(&valid), BODY), other_action),
        ("action type", request(Some(&valid), BODY), other_type),
        (
            "action claim",
            request(Some(&with("action", json!("source.validate"))), BODY),
            unchanged,
        ),
        (
            "request id header",
            request(Some(&valid), BODY),
            other_request_id,
        ),
        (
            "no request id header",
            request(Some(&valid), BODY),
            no_request_id,
        ),
        (
            "body hash",
            request(
                Some(&valid),
                br#"{"contract_version":1,"action":"source.discover_schemas","x":1}"#,
            ),
            unchanged,
        ),
        (
            "body hash of another body",
            request(Some(&with("body_sha256", json!(body_sha256(b"{}")))), BODY),
            unchanged,
        ),
    ];

    let a = FakeWorker::start("a").await;
    let router = harness(&[&a], no_caps()).await;
    for (name, request, change) in cases {
        let status = router.call(change(request)).await.unwrap_err();
        assert_eq!(status.code(), Code::Unauthenticated, "{name}: {status:?}");
    }
    assert_eq!(a.call_count(), 0, "no refused call reaches a worker");

    // The same router still admits a valid call.
    assert!(router.call(signed(7)).await.is_ok());
}

#[tokio::test]
async fn test_list_actions_needs_a_token_minted_for_listing() {
    let a = FakeWorker::start("a").await;
    let router = harness(&[&a], no_caps()).await;
    let mut client = router.client.clone();
    let list = |token: Option<String>| {
        let mut request = Request::new(Empty {});
        if let Some(token) = token {
            request
                .metadata_mut()
                .insert("authorization", format!("Bearer {token}").parse().unwrap());
        }
        request
    };

    // No token, and a token minted for an action.
    for token in [None, Some(sign(&claims(7), KEY))] {
        let status = client.list_actions(list(token)).await.err().unwrap();
        assert_eq!(status.code(), Code::Unauthenticated);
    }
    assert_eq!(a.call_count(), 0);

    let mut listing = claims(7);
    listing["action"] = json!(LIST_ACTIONS_SCOPE);
    let mut actions = client
        .list_actions(list(Some(sign(&listing, KEY))))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(actions.message().await.unwrap().unwrap().description, "a");
}

struct PythonFixture {
    signing_key: String,
    token: String,
    body: String,
    body_sha256: String,
    request_id: String,
    exp: i64,
}

/// A token from `mint_request_token` in the Python code, with its key and body.
fn python_fixture() -> PythonFixture {
    let v: Value = serde_json::from_str(include_str!("fixtures/python_token.json")).unwrap();
    let text = |name: &str| v[name].as_str().unwrap().to_string();
    PythonFixture {
        signing_key: text("signing_key"),
        token: text("token"),
        body: text("body"),
        body_sha256: text("body_sha256"),
        request_id: text("request_id"),
        exp: v["exp"].as_i64().unwrap(),
    }
}

#[tokio::test]
async fn test_token_minted_by_python_verifies() {
    let fixture = python_fixture();
    assert_eq!(body_sha256(fixture.body.as_bytes()), fixture.body_sha256);

    let a = FakeWorker::start("a").await;
    // Thirty seconds into the token's sixty.
    let clock: fn() -> f64 = || (python_fixture().exp - 30) as f64;
    let router = harness_with(
        &[&a],
        gate(&["new-key", &fixture.signing_key], no_caps(), clock),
    )
    .await;

    let mut call = request(Some(&fixture.token), fixture.body.as_bytes());
    call.metadata_mut()
        .insert("x-request-id", fixture.request_id.parse().unwrap());
    assert_eq!(router.call(call).await.unwrap(), vec!["a".to_string()]);

    // The same token, a second after it expired.
    let late: fn() -> f64 = || python_fixture().exp as f64;
    let router = harness_with(&[&a], gate(&[&fixture.signing_key], no_caps(), late)).await;
    let mut call = request(Some(&fixture.token), fixture.body.as_bytes());
    call.metadata_mut()
        .insert("x-request-id", fixture.request_id.parse().unwrap());
    let status = router.call(call).await.unwrap_err();
    assert_eq!(status.code(), Code::Unauthenticated);
    assert_eq!(a.call_count(), 1);
}

#[tokio::test]
async fn test_team_over_cap_is_resource_exhausted_until_a_call_ends() {
    let a = FakeWorker::start("a").await;
    let limits = Arc::new(TeamLimits::new(2, &TeamCapOverrides::default(), 1));
    let router = Arc::new(harness(&[&a], Arc::clone(&limits)).await);
    a.set(Behavior::Hold);

    let held: Vec<_> = (0..2)
        .map(|_| {
            let router = Arc::clone(&router);
            tokio::spawn(async move { router.call(signed(7)).await })
        })
        .collect();
    assert!(eventually(ONE_SECOND, || a.call_count() == 2).await);
    assert_eq!(limits.in_flight(7), 2);

    let status = router.call(signed(7)).await.unwrap_err();
    assert_eq!(status.code(), Code::ResourceExhausted);
    assert_eq!(
        status.metadata().get(ATTEMPT_HEADER).unwrap(),
        "bounced",
        "no worker saw the call, so it is safe to send again"
    );
    assert_eq!(a.call_count(), 2, "an over-cap call never reaches a worker");

    // Another team has its own cap.
    a.set(Behavior::Echo);
    assert!(router.call(signed(8)).await.is_ok());

    a.release(2);
    for call in held {
        assert!(call.await.unwrap().is_ok());
    }
    assert_eq!(limits.in_flight(7), 0, "the permit ends with the stream");
    assert!(router.call(signed(7)).await.is_ok());
}

#[tokio::test]
async fn test_cap_permit_is_held_until_the_worker_finishes_after_the_caller_leaves() {
    let a = FakeWorker::start("a").await;
    let limits = Arc::new(TeamLimits::new(1, &TeamCapOverrides::default(), 1));
    let router = harness(&[&a], Arc::clone(&limits)).await;
    a.set(Behavior::FirstThenHold);

    let mut client = router.client.clone();
    let mut stream = client.do_action(signed(7)).await.unwrap().into_inner();
    stream.message().await.unwrap().unwrap();
    drop(stream);

    // The worker may still run the call, so the team keeps its slot.
    tokio::time::sleep(Duration::from_millis(200)).await;
    assert_eq!(limits.in_flight(7), 1);
    assert_eq!(
        router.call(signed(7)).await.unwrap_err().code(),
        Code::ResourceExhausted
    );

    a.release(1);
    assert!(
        eventually(ONE_SECOND, || limits.in_flight(7) == 0).await,
        "the slot is free once the worker's stream ends"
    );
    a.set(Behavior::Echo);
    assert!(router.call(signed(7)).await.is_ok());
}

#[tokio::test]
async fn test_cap_permit_is_held_when_the_caller_leaves_before_the_first_result() {
    let a = FakeWorker::start("a").await;
    let limits = Arc::new(TeamLimits::new(1, &TeamCapOverrides::default(), 1));
    let router = harness(&[&a], Arc::clone(&limits)).await;
    a.set(Behavior::Hold);

    let mut client = router.client.clone();
    let pending = tokio::spawn(async move { client.do_action(signed(7)).await.map(|_| ()) });
    assert!(eventually(ONE_SECOND, || a.call_count() == 1).await);
    pending.abort();
    assert!(pending.await.unwrap_err().is_cancelled());

    tokio::time::sleep(Duration::from_millis(200)).await;
    assert_eq!(limits.in_flight(7), 1, "the worker still holds the call");

    a.release(1);
    assert!(eventually(ONE_SECOND, || limits.in_flight(7) == 0).await);
}

#[tokio::test]
async fn test_cap_permit_is_held_until_the_caller_reads_every_result() {
    let a = FakeWorker::start("a").await;
    let limits = Arc::new(TeamLimits::new(1, &TeamCapOverrides::default(), 1));
    let router = harness(&[&a], Arc::clone(&limits)).await;
    // More than the HTTP/2 window, so results stay queued in the router
    // until the caller reads them.
    a.set(Behavior::Big {
        count: 64,
        size: 64 * 1024,
    });

    let mut client = router.client.clone();
    let mut stream = client.do_action(signed(7)).await.unwrap().into_inner();
    // The worker has finished, but the caller has not read its results.
    tokio::time::sleep(Duration::from_millis(200)).await;
    assert_eq!(limits.in_flight(7), 1);

    let mut items = 0;
    while stream.message().await.unwrap().is_some() {
        items += 1;
    }
    assert_eq!(items, 64);
    drop(stream);
    assert!(eventually(ONE_SECOND, || limits.in_flight(7) == 0).await);
}

#[tokio::test]
async fn test_refused_and_bounced_calls_release_their_permit() {
    let a = FakeWorker::start("a").await;
    let limits = Arc::new(TeamLimits::new(1, &TeamCapOverrides::default(), 1));
    let router = harness(&[&a], Arc::clone(&limits)).await;

    for behavior in [
        Behavior::Fail(Code::InvalidArgument),
        Behavior::Fail(Code::Unavailable),
    ] {
        a.set(behavior.clone());
        for _ in 0..3 {
            let status = router.call(signed(7)).await.unwrap_err();
            assert_ne!(status.code(), Code::ResourceExhausted, "{behavior:?}");
        }
        assert_eq!(limits.in_flight(7), 0, "{behavior:?}");
    }
}

#[tokio::test]
async fn test_cap_permit_ends_at_the_deadline_when_the_caller_stops_reading() {
    let a = FakeWorker::start("a").await;
    let limits = Arc::new(TeamLimits::new(1, &TeamCapOverrides::default(), 1));
    let router = harness(&[&a], Arc::clone(&limits)).await;
    // More than the HTTP/2 window, so the router queues results for a caller
    // that reads nothing.
    a.set(Behavior::Big {
        count: 64,
        size: 64 * 1024,
    });

    let mut call = signed(7);
    call.metadata_mut()
        .insert("x-connector-deadline-ms", "500".parse().unwrap());
    let mut client = router.client.clone();
    // The caller keeps the stream open and never reads it.
    let stream = client.do_action(call).await.unwrap().into_inner();
    assert_eq!(limits.in_flight(7), 1);
    assert!(
        eventually(Duration::from_secs(3), || limits.in_flight(7) == 0).await,
        "the team's slot ends at the deadline, not when the caller reads"
    );
    drop(stream);
}

#[tokio::test]
async fn test_drain_after_the_caller_leaves_stops_at_the_response_limit() {
    let a = FakeWorker::start("a").await;
    let limits = Arc::new(TeamLimits::new(1, &TeamCapOverrides::default(), 1));
    let gate = gate(&[KEY], Arc::clone(&limits), unix_now);
    let options = Options {
        settings: RouterSettings {
            max_response_bytes: 256 * 1024,
            ..RouterSettings::default()
        },
        customize: Box::new(move |router| router.with_gate(gate)),
        ..Options::default()
    };
    let router = Harness::start_with(&[&a], options).await;
    // The worker sends more than the limit only after the caller left.
    a.set(Behavior::FirstThenHoldThenBig {
        count: 64,
        size: 16 * 1024,
    });

    let mut call = signed(7);
    call.metadata_mut()
        .insert("x-connector-deadline-ms", "1500".parse().unwrap());
    let mut client = router.client.clone();
    let mut stream = client.do_action(call).await.unwrap().into_inner();
    stream.message().await.unwrap().unwrap();
    drop(stream);
    tokio::time::sleep(Duration::from_millis(100)).await;
    a.release(1);

    // The router stops reading the worker above the limit and frees it ...
    assert!(
        eventually(Duration::from_secs(1), || router
            .pool
            .backends()
            .in_flight(&a.url)
            == 0)
        .await
    );
    // ... but keeps the team's slot until the deadline.
    assert_eq!(limits.in_flight(7), 1);
    assert!(eventually(Duration::from_secs(3), || limits.in_flight(7) == 0).await);
}
