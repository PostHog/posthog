//! Bounds the labels the shared `GrpcMetricsLayer` reads from a request.
//!
//! That layer runs before routing and before the call gate, and labels its
//! series with the `x-client-name` header and the last path segment. Both come
//! from the caller, so this layer, outside it, removes the header and maps any
//! path that is not a Flight method to one fixed path, which tonic answers
//! with `UNIMPLEMENTED` as before.

use std::task::{Context, Poll};

use http::uri::{PathAndQuery, Uri};
use http::Request;
use tower::{Layer, Service};

const FLIGHT_SERVICE: &str = "/arrow.flight.protocol.FlightService/";
const FLIGHT_METHODS: [&str; 10] = [
    "Handshake",
    "ListFlights",
    "GetFlightInfo",
    "PollFlightInfo",
    "GetSchema",
    "DoGet",
    "DoPut",
    "DoExchange",
    "DoAction",
    "ListActions",
];
const UNKNOWN_PATH: &str = "/arrow.flight.protocol.FlightService/unknown";
const CLIENT_NAME_HEADER: &str = "x-client-name";

#[derive(Clone, Copy, Debug, Default)]
pub struct BoundedLabelsLayer;

impl<S> Layer<S> for BoundedLabelsLayer {
    type Service = BoundedLabels<S>;

    fn layer(&self, inner: S) -> Self::Service {
        BoundedLabels { inner }
    }
}

#[derive(Clone, Debug)]
pub struct BoundedLabels<S> {
    inner: S,
}

impl<S, B> Service<Request<B>> for BoundedLabels<S>
where
    S: Service<Request<B>>,
{
    type Response = S::Response;
    type Error = S::Error;
    type Future = S::Future;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.inner.poll_ready(cx)
    }

    fn call(&mut self, mut request: Request<B>) -> Self::Future {
        bound_labels(&mut request);
        self.inner.call(request)
    }
}

fn is_flight_method(path: &str) -> bool {
    path.strip_prefix(FLIGHT_SERVICE)
        .is_some_and(|method| FLIGHT_METHODS.contains(&method))
}

pub fn bound_labels<B>(request: &mut Request<B>) {
    request.headers_mut().remove(CLIENT_NAME_HEADER);
    if is_flight_method(request.uri().path()) {
        return;
    }
    let mut parts = request.uri().clone().into_parts();
    parts.path_and_query = Some(PathAndQuery::from_static(UNKNOWN_PATH));
    if let Ok(uri) = Uri::from_parts(parts) {
        *request.uri_mut() = uri;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_bound_labels() {
        // (request path, path after the layer)
        let cases = [
            (
                "/arrow.flight.protocol.FlightService/DoAction",
                "/arrow.flight.protocol.FlightService/DoAction",
            ),
            (
                "/arrow.flight.protocol.FlightService/ListActions",
                "/arrow.flight.protocol.FlightService/ListActions",
            ),
            (
                "/arrow.flight.protocol.FlightService/Made_Up_1",
                UNKNOWN_PATH,
            ),
            ("/other.Service/DoAction", UNKNOWN_PATH),
            ("/", UNKNOWN_PATH),
        ];
        for (path, expected) in cases {
            let mut request = Request::builder()
                .uri(format!("http://router:8815{path}"))
                .header(CLIENT_NAME_HEADER, "anything-123")
                .header("authorization", "Bearer t")
                .body(())
                .unwrap();
            bound_labels(&mut request);
            assert_eq!(request.uri().path(), expected, "{path}");
            assert_eq!(request.uri().authority().unwrap().as_str(), "router:8815");
            assert!(request.headers().get(CLIENT_NAME_HEADER).is_none());
            assert_eq!(request.headers().get("authorization").unwrap(), "Bearer t");
        }
    }
}
