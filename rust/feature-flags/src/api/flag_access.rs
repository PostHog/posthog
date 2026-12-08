//! Port of the checks that Django's `AccessControlPermission` runs for a personal-API-key user on
//! the `remote_config` action and on `/flags/definitions`. The rules live in
//! `products/access_control/backend/facade/user_access_control.py`. Django resolves every
//! organization most-specific-first and ignores `uses_most_specific_access_resolution`, so this
//! port does too.

use crate::{
    api::errors::FlagError, database::get_connection_with_metrics, router::State,
    team::team_models::Team,
};
use sqlx::FromRow;
use std::sync::Arc;
use std::time::Duration;
use tracing::warn;
use uuid::Uuid;

const ORGANIZATION_ADMIN_LEVEL: i16 = 8;

trait Level: Copy + Ord {
    const NONE: Self;
    /// The level when no rule applies (`default_access_level` in Django).
    const DEFAULT: Self;
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum ProjectLevel {
    None,
    Member,
    Admin,
}

impl Level for ProjectLevel {
    const NONE: Self = Self::None;
    const DEFAULT: Self = Self::Admin;
}

impl ProjectLevel {
    fn parse(value: &str) -> Self {
        match value {
            "member" => Self::Member,
            "admin" => Self::Admin,
            // Django fails the request on a level it does not know. Here the rule gives no access.
            _ => Self::None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum FlagLevel {
    None,
    Viewer,
    Editor,
    Manager,
}

impl Level for FlagLevel {
    const NONE: Self = Self::None;
    const DEFAULT: Self = Self::Editor;
}

impl FlagLevel {
    fn parse(value: &str) -> Self {
        match value {
            "viewer" => Self::Viewer,
            "editor" => Self::Editor,
            "manager" => Self::Manager,
            _ => Self::None,
        }
    }
}

/// Who a rule names, from the least to the most specific.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Subject {
    Everyone,
    Role,
    Member,
}

#[derive(Clone, Copy, Debug)]
struct Rule<L> {
    subject: Subject,
    level: L,
}

fn most_specific<L: Level>(rules: &[Rule<L>]) -> Option<Rule<L>> {
    let subject = rules.iter().map(|rule| rule.subject).max()?;
    let level = rules
        .iter()
        .filter(|rule| rule.subject == subject)
        .map(|rule| rule.level)
        .max()?;
    Some(Rule { subject, level })
}

fn resource_level<L: Level>(rules: &[Rule<L>]) -> Option<L> {
    most_specific(rules).map(|rule| rule.level)
}

fn object_level<L: Level>(object: &[Rule<L>], resource: Option<L>) -> L {
    let inherited = resource.unwrap_or(L::DEFAULT);
    match most_specific(object) {
        // A rule for everyone on the object cannot open an object that the resource closes.
        // A rule for the member or one of their roles can.
        Some(rule)
            if rule.subject == Subject::Everyone
                && rule.level != L::NONE
                && inherited == L::NONE =>
        {
            L::NONE
        }
        Some(rule) => rule.level,
        None => inherited,
    }
}

#[derive(Debug)]
pub enum FlagAccess {
    NoMembership,
    /// An organization admin, or an organization without the access control feature, where
    /// Django reads no rules.
    Unrestricted,
    Rules(AccessRules),
}

#[derive(Debug, Default)]
pub struct AccessRules {
    user_id: i32,
    project: Vec<Rule<ProjectLevel>>,
    flags: Vec<Rule<FlagLevel>>,
    flag_objects: Vec<(String, Rule<FlagLevel>)>,
}

impl FlagAccess {
    /// Django's `has_permission`: access to the project, and to feature flags in general.
    pub fn allows_flags(&self) -> bool {
        match self {
            Self::NoMembership => false,
            Self::Unrestricted => true,
            Self::Rules(rules) => rules.allows_project() && rules.allows_flag_resource(),
        }
    }

    /// Django's `has_permission` for a view with `requires_resource_level_access`: access to the
    /// project, and viewer access to the feature flag resource itself. A grant on single flags
    /// does not count, because the caller receives every flag.
    pub fn allows_all_flags(&self) -> bool {
        match self {
            Self::NoMembership => false,
            Self::Unrestricted => true,
            Self::Rules(rules) => rules.allows_project() && rules.allows_flag_resource_level(),
        }
    }

    /// Django's `has_object_permission` for one flag.
    pub fn allows_flag(&self, flag_id: i32, created_by_id: Option<i32>) -> bool {
        match self {
            Self::NoMembership => false,
            Self::Unrestricted => true,
            Self::Rules(rules) => rules.allows_flag(flag_id, created_by_id),
        }
    }

    /// `endpoint` names the caller in the connection metric and the warnings.
    pub async fn load(
        state: &State,
        team_id: i32,
        user_id: i32,
        endpoint: &'static str,
    ) -> Result<Self, FlagError> {
        let client: common_database::PostgresReader =
            state.database_pools.non_persons_reader.clone();
        let mut conn = get_connection_with_metrics(&client, "non_persons_reader", endpoint)
            .await
            .map_err(|e| {
                warn!("{endpoint}: failed to get db connection: {e}");
                FlagError::DatabaseUnavailable
            })?;

        let membership: Option<MembershipRow> = sqlx::query_as(
            r#"SELECT
                om.id AS membership_id,
                o.id AS organization_id,
                om.level::smallint AS level,
                EXISTS (
                    SELECT 1 FROM unnest(o.available_product_features) feature
                    WHERE feature->>'key' = 'access_control'
                ) AS access_control,
                EXISTS (
                    SELECT 1 FROM unnest(o.available_product_features) feature
                    WHERE feature->>'key' = 'role_based_access'
                ) AS role_based_access
            FROM posthog_team t
            JOIN posthog_organization o ON o.id = t.organization_id
            JOIN posthog_organizationmembership om
                ON om.organization_id = o.id AND om.user_id = $2
            WHERE t.id = $1"#,
        )
        .bind(team_id)
        .bind(user_id)
        .fetch_optional(&mut *conn)
        .await
        .map_err(|e| {
            warn!("{endpoint}: membership query failed: {e}");
            FlagError::DatabaseUnavailable
        })?;

        let Some(membership) = membership else {
            return Ok(Self::NoMembership);
        };
        if membership.level >= ORGANIZATION_ADMIN_LEVEL || !membership.access_control {
            return Ok(Self::Unrestricted);
        }

        // Django reads a rule only when it names everyone, the user's membership in this
        // organization, or a role the user holds in it. Roles count only with the role based
        // access feature, and a rule that names both a member and a role applies to nobody.
        let rows: Vec<RuleRow> = sqlx::query_as(
            r#"SELECT
                ac.resource,
                ac.resource_id,
                ac.access_level,
                ac.organization_member_id IS NOT NULL AS is_member,
                ac.role_id IS NOT NULL AS is_role
            FROM ee_accesscontrol ac
            WHERE ac.team_id = $1
              AND (
                  (ac.resource = 'project' AND ac.resource_id = $1::text)
                  OR ac.resource = 'feature_flag'
              )
              AND (
                  (ac.organization_member_id IS NULL AND ac.role_id IS NULL)
                  OR (ac.role_id IS NULL AND ac.organization_member_id = $2)
                  OR (
                      ac.organization_member_id IS NULL
                      AND $3
                      AND ac.role_id IN (
                          SELECT rm.role_id
                          FROM ee_rolemembership rm
                          JOIN ee_role r ON r.id = rm.role_id
                          LEFT JOIN posthog_organizationmembership rom
                              ON rom.id = rm.organization_member_id
                          WHERE rm.user_id = $4
                            AND r.organization_id = $5
                            AND (
                                rm.organization_member_id IS NULL
                                OR rom.organization_id = r.organization_id
                            )
                      )
                  )
              )"#,
        )
        .bind(team_id)
        .bind(membership.membership_id)
        .bind(membership.role_based_access)
        .bind(user_id)
        .bind(membership.organization_id)
        .fetch_all(&mut *conn)
        .await
        .map_err(|e| {
            warn!("{endpoint}: rules query failed: {e}");
            FlagError::DatabaseUnavailable
        })?;

        let mut rules = AccessRules {
            user_id,
            ..AccessRules::default()
        };
        for row in rows {
            let subject = if row.is_member {
                Subject::Member
            } else if row.is_role {
                Subject::Role
            } else {
                Subject::Everyone
            };
            match (row.resource.as_str(), row.resource_id) {
                ("project", _) => rules.project.push(Rule {
                    subject,
                    level: ProjectLevel::parse(&row.access_level),
                }),
                (_, None) => rules.flags.push(Rule {
                    subject,
                    level: FlagLevel::parse(&row.access_level),
                }),
                (_, Some(flag_id)) => rules.flag_objects.push((
                    flag_id,
                    Rule {
                        subject,
                        level: FlagLevel::parse(&row.access_level),
                    },
                )),
            }
        }
        Ok(Self::Rules(rules))
    }
}

impl AccessRules {
    fn allows_project(&self) -> bool {
        // A project has no resource-wide rules, so only its own rules and the default apply.
        object_level(&self.project, None) >= ProjectLevel::Member
    }

    fn allows_flag_resource_level(&self) -> bool {
        resource_level(&self.flags).unwrap_or(FlagLevel::DEFAULT) >= FlagLevel::Viewer
    }

    fn allows_flag_resource(&self) -> bool {
        self.allows_flag_resource_level()
            || self.flag_objects.iter().any(|(_, rule)| {
                rule.subject != Subject::Everyone && rule.level >= FlagLevel::Viewer
            })
    }

    fn allows_flag(&self, flag_id: i32, created_by_id: Option<i32>) -> bool {
        created_by_id == Some(self.user_id) || self.allows_flag_object(&flag_id.to_string())
    }

    fn allows_flag_object(&self, flag_id: &str) -> bool {
        let object: Vec<Rule<FlagLevel>> = self
            .flag_objects
            .iter()
            .filter(|(id, _)| id == flag_id)
            .map(|(_, rule)| *rule)
            .collect();
        object_level(&object, resource_level(&self.flags)) >= FlagLevel::Viewer
    }

    /// The ids of the flags whose own rules leave the user below viewer, in ascending order. The
    /// creator exemption does not apply here. A rule whose id is not a number names no flag.
    fn denied_flag_ids(&self) -> Vec<i32> {
        let mut ids: Vec<i32> = self
            .flag_objects
            .iter()
            .filter(|(id, _)| !self.allows_flag_object(id))
            .filter_map(|(id, _)| id.parse().ok())
            .collect();
        ids.sort_unstable();
        ids.dedup();
        ids
    }
}

/// The flags among `ids` that the user created in the team. A soft-deleted flag counts, because
/// a cached payload can still hold it.
async fn authored_flag_ids(
    state: &State,
    team_id: i32,
    user_id: i32,
    ids: &[i32],
    endpoint: &'static str,
) -> Result<Vec<i32>, FlagError> {
    let client: common_database::PostgresReader = state.database_pools.non_persons_reader.clone();
    let mut conn = get_connection_with_metrics(&client, "non_persons_reader", endpoint)
        .await
        .map_err(|e| {
            warn!("{endpoint}: failed to get db connection: {e}");
            FlagError::DatabaseUnavailable
        })?;
    sqlx::query_scalar(
        "SELECT id FROM posthog_featureflag
         WHERE team_id = $1 AND id = ANY($2) AND created_by_id = $3",
    )
    .bind(team_id)
    .bind(ids)
    .bind(user_id)
    .fetch_all(&mut *conn)
    .await
    .map_err(|e| {
        warn!("{endpoint}: authored flags query failed: {e}");
        FlagError::DatabaseUnavailable
    })
}

/// Resolves a team's `project_id`, from the cached team when it carries one and from Postgres
/// otherwise. Returns `None` when no such team exists (stale cache: team deleted from Postgres).
/// A validated constraint keeps `project_id` non-null. `endpoint` names the caller in the
/// connection metric and the warnings.
pub(crate) async fn project_id_for_team(
    state: &State,
    team: &Team,
    endpoint: &'static str,
) -> Result<Option<i64>, FlagError> {
    if let Some(project_id) = team.project_id {
        return Ok(Some(project_id));
    }
    let client: common_database::PostgresReader = state.database_pools.non_persons_reader.clone();
    let mut conn = get_connection_with_metrics(&client, "non_persons_reader", endpoint)
        .await
        .map_err(|e| {
            warn!("{endpoint}: failed to get db connection: {e}");
            FlagError::DatabaseUnavailable
        })?;
    let row: Option<(i64,)> =
        sqlx::query_as("SELECT project_id::bigint FROM posthog_team WHERE id = $1")
            .bind(team.id)
            .fetch_optional(&mut *conn)
            .await
            .map_err(|e| {
                warn!("{endpoint}: project lookup failed: {e}");
                FlagError::DatabaseUnavailable
            })?;
    Ok(row.map(|r| r.0))
}

/// What a personal-key user may read from a team's flag definitions.
#[derive(Clone, Debug)]
pub enum DefinitionsAccess {
    Denied,
    /// The ids of the flags removed from the user's response, in ascending order.
    Allowed {
        hidden_flag_ids: Arc<[i32]>,
    },
}

/// Remembers, per team and user, what a personal-key user may read from the team's flag
/// definitions. SDKs poll `/flags/definitions` often. A cached answer keeps those polls off
/// Postgres. Nothing evicts an entry early, so a changed access rule takes effect on each pod
/// when its entry expires, which is up to the cache TTL after the change.
#[derive(Clone)]
pub struct FlagDefinitionsAccessCache {
    entries: moka::future::Cache<(i32, i32), DefinitionsAccess>,
}

impl FlagDefinitionsAccessCache {
    pub fn new(max_capacity: u64, ttl: Duration) -> Self {
        Self {
            entries: moka::future::Cache::builder()
                .max_capacity(max_capacity)
                .time_to_live(ttl)
                .build(),
        }
    }

    /// Django's `has_permission` for the user on the team that the token names, and the flags
    /// whose own rules deny the user. A flag the user created is never hidden from them. A
    /// database failure is not cached, so the next request asks again.
    pub async fn definitions_access(
        &self,
        state: &State,
        team: &Team,
        user_id: i32,
    ) -> Result<DefinitionsAccess, FlagError> {
        self.entries
            .try_get_with((team.id, user_id), async {
                const ENDPOINT: &str = "flag_definitions_access";
                let access = FlagAccess::load(state, team.id, user_id, ENDPOINT).await?;
                if !access.allows_all_flags() {
                    return Ok::<_, FlagError>(DefinitionsAccess::Denied);
                }
                let mut hidden = match &access {
                    FlagAccess::Rules(rules) => rules.denied_flag_ids(),
                    FlagAccess::NoMembership | FlagAccess::Unrestricted => Vec::new(),
                };
                if !hidden.is_empty() {
                    let authored =
                        authored_flag_ids(state, team.id, user_id, &hidden, ENDPOINT).await?;
                    hidden.retain(|id| !authored.contains(id));
                }
                Ok(DefinitionsAccess::Allowed {
                    hidden_flag_ids: hidden.into(),
                })
            })
            .await
            .map_err(|_| FlagError::DatabaseUnavailable)
    }
}

#[derive(FromRow)]
struct MembershipRow {
    membership_id: Uuid,
    organization_id: Uuid,
    level: i16,
    access_control: bool,
    role_based_access: bool,
}

#[derive(FromRow)]
struct RuleRow {
    resource: String,
    resource_id: Option<String>,
    access_level: String,
    is_member: bool,
    is_role: bool,
}

#[cfg(test)]
mod tests {
    use super::*;
    use rstest::rstest;
    use Subject::{Everyone, Member, Role};

    const USER_ID: i32 = 7;
    const FLAG_ID: i32 = 42;
    const OTHER_FLAG_ID: i32 = 43;

    fn rules(
        project: &[(Subject, &str)],
        flags: &[(Subject, &str)],
        flag_objects: &[(i32, Subject, &str)],
    ) -> AccessRules {
        AccessRules {
            user_id: USER_ID,
            project: project
                .iter()
                .map(|&(subject, level)| Rule {
                    subject,
                    level: ProjectLevel::parse(level),
                })
                .collect(),
            flags: flags
                .iter()
                .map(|&(subject, level)| Rule {
                    subject,
                    level: FlagLevel::parse(level),
                })
                .collect(),
            flag_objects: flag_objects
                .iter()
                .map(|&(id, subject, level)| {
                    (
                        id.to_string(),
                        Rule {
                            subject,
                            level: FlagLevel::parse(level),
                        },
                    )
                })
                .collect(),
        }
    }

    #[rstest]
    #[case::no_rules(&[], true)]
    #[case::private_project(&[(Everyone, "none")], false)]
    #[case::private_project_member_added(&[(Everyone, "none"), (Member, "member")], true)]
    #[case::member_none_beats_role(&[(Member, "none"), (Role, "member")], false)]
    #[case::unknown_level_denies(&[(Everyone, "owner")], false)]
    fn test_project_access(#[case] project: &[(Subject, &str)], #[case] expected: bool) {
        let access = FlagAccess::Rules(rules(project, &[], &[]));
        assert_eq!(access.allows_flags(), expected);
    }

    #[rstest]
    #[case::no_rules(&[], &[], true)]
    #[case::resource_none(&[(Everyone, "none")], &[], false)]
    #[case::resource_none_with_grant_on_one_flag(&[(Everyone, "none")], &[(OTHER_FLAG_ID, Member, "viewer")], true)]
    #[case::resource_none_everyone_rule_on_one_flag(&[(Everyone, "none")], &[(OTHER_FLAG_ID, Everyone, "viewer")], false)]
    #[case::member_rule_beats_everyone(&[(Everyone, "editor"), (Member, "none")], &[], false)]
    fn test_flag_resource_access(
        #[case] flags: &[(Subject, &str)],
        #[case] flag_objects: &[(i32, Subject, &str)],
        #[case] expected: bool,
    ) {
        let access = FlagAccess::Rules(rules(&[], flags, flag_objects));
        assert_eq!(access.allows_flags(), expected);
    }

    #[rstest]
    #[case::no_rules(&[], &[], true)]
    #[case::resource_none(&[(Everyone, "none")], &[], false)]
    #[case::resource_none_with_grant_on_one_flag(&[(Everyone, "none")], &[(OTHER_FLAG_ID, Member, "viewer")], false)]
    #[case::resource_viewer_with_none_on_one_flag(&[(Everyone, "viewer")], &[(FLAG_ID, Member, "none")], true)]
    fn test_all_flags_access(
        #[case] flags: &[(Subject, &str)],
        #[case] flag_objects: &[(i32, Subject, &str)],
        #[case] expected: bool,
    ) {
        let access = FlagAccess::Rules(rules(&[], flags, flag_objects));
        assert_eq!(access.allows_all_flags(), expected);
    }

    #[rstest]
    #[case::no_rules(&[], &[], None, true)]
    #[case::private_flag(&[], &[(FLAG_ID, Everyone, "none")], None, false)]
    #[case::private_flag_shared_with_member(&[], &[(FLAG_ID, Everyone, "none"), (FLAG_ID, Member, "viewer")], None, true)]
    #[case::private_flag_creator(&[], &[(FLAG_ID, Everyone, "none")], Some(USER_ID), true)]
    #[case::private_other_flag(&[], &[(OTHER_FLAG_ID, Everyone, "none")], None, true)]
    #[case::resource_none_closes_everyone_rule(&[(Everyone, "none")], &[(FLAG_ID, Everyone, "viewer")], None, false)]
    #[case::resource_none_member_rule_opens(&[(Everyone, "none")], &[(FLAG_ID, Member, "viewer")], None, true)]
    #[case::member_none_beats_role(&[], &[(FLAG_ID, Member, "none"), (FLAG_ID, Role, "viewer")], None, false)]
    fn test_flag_access(
        #[case] flags: &[(Subject, &str)],
        #[case] flag_objects: &[(i32, Subject, &str)],
        #[case] created_by_id: Option<i32>,
        #[case] expected: bool,
    ) {
        let access = FlagAccess::Rules(rules(&[], flags, flag_objects));
        assert_eq!(access.allows_flag(FLAG_ID, created_by_id), expected);
    }

    #[rstest]
    #[case::no_rules(&[], &[], &[])]
    #[case::sorted_and_deduplicated(&[], &[(43, Everyone, "none"), (42, Everyone, "none"), (42, Member, "none")], &[42, 43])]
    #[case::shared_with_member(&[], &[(42, Everyone, "none"), (42, Member, "viewer")], &[])]
    #[case::resource_none_hides_nothing_by_itself(&[(Everyone, "none")], &[(42, Member, "viewer")], &[])]
    #[case::resource_none_closes_everyone_rule(&[(Everyone, "none")], &[(42, Everyone, "viewer")], &[42])]
    fn test_denied_flag_ids(
        #[case] flags: &[(Subject, &str)],
        #[case] flag_objects: &[(i32, Subject, &str)],
        #[case] expected: &[i32],
    ) {
        assert_eq!(rules(&[], flags, flag_objects).denied_flag_ids(), expected);
    }

    #[test]
    fn test_denied_flag_ids_skips_a_rule_without_a_flag_id() {
        let mut access = rules(&[], &[], &[(42, Everyone, "none")]);
        access.flag_objects.push((
            "not-a-number".to_string(),
            Rule {
                subject: Everyone,
                level: FlagLevel::None,
            },
        ));
        assert_eq!(access.denied_flag_ids(), [42]);
    }

    #[test]
    fn test_no_membership_denies() {
        assert!(!FlagAccess::NoMembership.allows_flags());
        assert!(!FlagAccess::NoMembership.allows_flag(FLAG_ID, Some(USER_ID)));
    }
}
