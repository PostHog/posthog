//! A stand-in router for the two flag calls. The generated server trait has every router method,
//! so this routes the two paths by hand.

use std::collections::{HashMap, VecDeque};
use std::convert::Infallible;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::Duration;

use common_types::PersonId;
use personhog_proto::personhog::types::v1::{
    GetFlagContextRequest, GetFlagContextResponse, ResolvePersonIdsRequest,
    ResolvePersonIdsResponse, ResolvedPersonId,
};
use tokio::sync::watch;
use tonic::body::BoxBody;
use tonic::codec::ProstCodec;
use tonic::codegen::http::uri::Authority;
use tonic::codegen::{http, BoxFuture};
use tonic::metadata::MetadataMap;
use tonic::server::{Grpc, NamedService};
use tonic::{Code, Request, Response, Status};

const RESOLVE_PERSON_IDS: &str = "/personhog.service.v1.PersonHogService/ResolvePersonIds";
const GET_FLAG_CONTEXT: &str = "/personhog.service.v1.PersonHogService/GetFlagContext";

#[derive(Debug, Clone, Copy)]
pub(crate) enum Reply {
    Fail(Code),
    Stall,
}

#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Message {
    ResolvePersonIds(ResolvePersonIdsRequest),
    GetFlagContext(GetFlagContextRequest),
}

#[derive(Debug, Clone)]
pub(crate) struct Call {
    pub message: Message,
    pub metadata: MetadataMap,
}

impl Call {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.metadata
            .get(name)
            .map(|value| value.to_str().expect("an ASCII header"))
    }

    pub fn grpc_timeout(&self) -> Duration {
        let value = self
            .header("grpc-timeout")
            .expect("every personhog call carries a timeout");
        let (amount, unit) = value.split_at(value.len() - 1);
        let amount: u64 = amount.parse().expect("a grpc-timeout amount");
        match unit {
            "n" => Duration::from_nanos(amount),
            "u" => Duration::from_micros(amount),
            "m" => Duration::from_millis(amount),
            "S" => Duration::from_secs(amount),
            other => panic!("unexpected grpc-timeout unit {other:?}"),
        }
    }
}

#[derive(Clone)]
pub(crate) struct FakeRouter {
    addr: SocketAddr,
    persons: Arc<HashMap<String, PersonId>>,
    replies: Arc<Mutex<VecDeque<Reply>>>,
    calls: Arc<watch::Sender<Vec<Call>>>,
}

impl FakeRouter {
    pub async fn serve(persons: &[(&str, PersonId)]) -> Self {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let router = Self {
            addr: listener.local_addr().unwrap(),
            persons: Arc::new(
                persons
                    .iter()
                    .map(|&(distinct_id, person_id)| (distinct_id.to_string(), person_id))
                    .collect(),
            ),
            replies: Arc::default(),
            calls: Arc::new(watch::Sender::new(Vec::new())),
        };
        let server = tonic::transport::Server::builder().add_service(router.clone());
        tokio::spawn(async move {
            server
                .serve_with_incoming(tokio_stream::wrappers::TcpListenerStream::new(listener))
                .await
                .unwrap();
        });
        router
    }

    pub fn addr(&self) -> Authority {
        self.addr
            .to_string()
            .parse()
            .expect("a socket address is an authority")
    }

    pub fn script(&self, replies: impl IntoIterator<Item = Reply>) {
        self.replies.lock().unwrap().extend(replies);
    }

    pub fn calls(&self) -> Vec<Call> {
        self.calls.borrow().clone()
    }

    pub async fn wait_for_calls(&self, count: usize) -> Vec<Call> {
        let mut receiver = self.calls.subscribe();
        let arrived = receiver.wait_for(|calls| calls.len() >= count);
        let calls = tokio::time::timeout(Duration::from_secs(10), arrived)
            .await
            .unwrap_or_else(|_| panic!("{count} personhog calls did not arrive"))
            .expect("the router outlives the test");
        calls.clone()
    }

    async fn reply(&self, message: Message, metadata: MetadataMap) -> Result<(), Status> {
        let reply = self.replies.lock().unwrap().pop_front();
        self.calls
            .send_modify(|calls| calls.push(Call { message, metadata }));
        match reply {
            None => Ok(()),
            Some(Reply::Fail(code)) => Err(Status::new(code, "scripted failure")),
            Some(Reply::Stall) => std::future::pending().await,
        }
    }

    async fn resolve_person_ids(
        self,
        request: Request<ResolvePersonIdsRequest>,
    ) -> Result<Response<ResolvePersonIdsResponse>, Status> {
        let (metadata, _, request) = request.into_parts();
        self.reply(Message::ResolvePersonIds(request.clone()), metadata)
            .await?;
        let results = request
            .distinct_ids
            .into_iter()
            .filter_map(|distinct_id| {
                let person_id = *self.persons.get(&distinct_id)?;
                Some(ResolvedPersonId {
                    distinct_id,
                    person_id,
                })
            })
            .collect();
        Ok(Response::new(ResolvePersonIdsResponse { results }))
    }

    async fn get_flag_context(
        self,
        request: Request<GetFlagContextRequest>,
    ) -> Result<Response<GetFlagContextResponse>, Status> {
        let (metadata, _, request) = request.into_parts();
        self.reply(Message::GetFlagContext(request), metadata)
            .await?;
        Ok(Response::new(GetFlagContextResponse::default()))
    }
}

impl tower::Service<http::Request<BoxBody>> for FakeRouter {
    type Response = http::Response<BoxBody>;
    type Error = Infallible;
    type Future = BoxFuture<Self::Response, Self::Error>;

    fn poll_ready(&mut self, _: &mut Context<'_>) -> Poll<Result<(), Infallible>> {
        Poll::Ready(Ok(()))
    }

    fn call(&mut self, request: http::Request<BoxBody>) -> Self::Future {
        let router = self.clone();
        Box::pin(async move {
            Ok(match request.uri().path() {
                RESOLVE_PERSON_IDS => {
                    let method =
                        tower::service_fn(move |call| router.clone().resolve_person_ids(call));
                    Grpc::new(ProstCodec::default())
                        .unary(method, request)
                        .await
                }
                GET_FLAG_CONTEXT => {
                    let method =
                        tower::service_fn(move |call| router.clone().get_flag_context(call));
                    Grpc::new(ProstCodec::default())
                        .unary(method, request)
                        .await
                }
                _ => {
                    Status::unimplemented("the fake router serves only the flag calls").into_http()
                }
            })
        })
    }
}

impl NamedService for FakeRouter {
    const NAME: &'static str = "personhog.service.v1.PersonHogService";
}
