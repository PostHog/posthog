use std::sync::Arc;

use personhog_leader::cache::CachedPerson;
use personhog_proto::personhog::replica::v1::person_hog_replica_server::PersonHogReplica;
use personhog_proto::personhog::types::v1::{
    GetFlagContextRequest, GetPersonRequest, GroupIdentifier, Person, PersonSource,
    ResolvePersonIdsRequest,
};
use rstest::rstest;
use tonic::Request;

use super::super::PersonHogReplicaService;
use super::followed::{follower_reads, own_partition};
use super::mocks::{FailingStorage, PopulatedStorage, SuccessStorage};
use crate::service::followed::person_source;
use personhog_common::client::PARTITION_HEADER;

fn request(person_id: Option<i64>) -> Request<GetFlagContextRequest> {
    Request::new(GetFlagContextRequest {
        team_id: 1,
        person_id,
        static_cohort_ids: vec![7],
        group_identifiers: vec![GroupIdentifier {
            group_type_index: 0,
            group_key: "acme".to_string(),
        }],
        ..Default::default()
    })
}

#[tokio::test]
async fn a_flag_context_holds_the_person_their_cohorts_and_the_groups() {
    let service = PersonHogReplicaService::new(Arc::new(PopulatedStorage));

    let context = service
        .get_flag_context(request(Some(42)))
        .await
        .expect("served")
        .into_inner();

    assert_eq!(context.person_source, Some(PersonSource::Postgres as i32));
    assert_eq!(context.follower_age_ms, None);
    assert_eq!(context.person.map(|person| person.id), Some(42));
    assert_eq!(context.cohort_memberships.len(), 1);
    assert_eq!(context.groups.len(), 1);
}

#[rstest]
#[case::a_live_person_it_holds(Some(false), PersonSource::Follower)]
#[case::a_death_document(Some(true), PersonSource::Postgres)]
#[case::a_person_it_does_not_hold(None, PersonSource::Postgres)]
fn the_person_source_is_the_follower_only_for_a_live_person_it_holds(
    #[case] followed_is_deleted: Option<bool>,
    #[case] source: PersonSource,
) {
    let followed = followed_is_deleted.map(|is_deleted| {
        CachedPerson::try_from(Person {
            id: 42,
            team_id: 1,
            uuid: "00000000-0000-0000-0000-000000000042".to_string(),
            properties: b"{}".to_vec(),
            is_deleted,
            ..Default::default()
        })
        .expect("a valid person")
    });

    assert_eq!(person_source(followed.as_ref()), source);
}

#[tokio::test]
async fn flag_reads_go_through_the_flag_storage_and_other_reads_do_not() {
    let failing = || Arc::new(FailingStorage::with_connection_error());
    let flags_only =
        PersonHogReplicaService::new(failing()).with_flag_storage(Arc::new(PopulatedStorage));
    let others_only =
        PersonHogReplicaService::new(Arc::new(PopulatedStorage)).with_flag_storage(failing());
    let resolve = || {
        Request::new(ResolvePersonIdsRequest {
            team_id: 1,
            distinct_ids: vec!["user1".to_string()],
            read_options: None,
        })
    };
    let get_person = || {
        Request::new(GetPersonRequest {
            team_id: 1,
            person_id: 42,
            read_options: None,
        })
    };

    assert!(flags_only.get_flag_context(request(Some(42))).await.is_ok());
    assert!(flags_only.resolve_person_ids(resolve()).await.is_ok());
    assert!(flags_only.get_person(get_person()).await.is_err());
    assert!(others_only
        .get_flag_context(request(Some(42)))
        .await
        .is_err());
    assert!(others_only.resolve_person_ids(resolve()).await.is_err());
    assert!(others_only.get_person(get_person()).await.is_ok());
}

#[tokio::test]
async fn a_person_outside_the_team_gets_no_cohort_memberships() {
    // This storage finds no person for the team, and answers for any cohort id.
    let service = PersonHogReplicaService::new(Arc::new(SuccessStorage));

    let context = service
        .get_flag_context(request(Some(42)))
        .await
        .expect("served")
        .into_inner();

    assert!(context.person.is_none());
    assert!(context.cohort_memberships.is_empty());
}

#[tokio::test]
async fn a_flag_context_without_a_person_holds_only_the_groups() {
    let service = PersonHogReplicaService::new(Arc::new(PopulatedStorage));

    let context = service
        .get_flag_context(request(None))
        .await
        .expect("served")
        .into_inner();

    assert_eq!(context.person_source, None);
    assert!(context.person.is_none());
    assert!(context.cohort_memberships.is_empty());
    assert_eq!(context.groups.len(), 1);
}

#[tokio::test]
async fn a_flag_context_reads_its_person_from_postgres_when_the_follower_has_no_answer() {
    let service =
        PersonHogReplicaService::new(Arc::new(PopulatedStorage)).with_follower(follower_reads());
    let mut routed = request(Some(42));
    routed.metadata_mut().insert(
        PARTITION_HEADER,
        own_partition().to_string().parse().expect("header value"),
    );

    // This follower follows nothing, so it has no answer for a routed person.
    let context = service.get_flag_context(routed).await;

    assert!(context.expect("served").into_inner().person.is_some());
}
