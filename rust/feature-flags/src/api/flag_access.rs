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

    /// Access to the project, viewer access to the feature flag resource, and viewer access to
    /// every flag that carries an object rule, for a caller that receives the team's flags in one
    /// payload. A grant on single flags does not count. `authored` holds the flags the caller
    /// created, which Django exempts from object rules.
    ///
    /// The answer does not depend on which flags the payload holds. A cached payload can still
    /// hold a flag that Postgres already marks deleted or encrypted, so a rule on such a flag
    /// refuses the request too. A rule on a flag the payload never holds, such as a survey
    /// targeting flag, therefore refuses a request that would be safe.
    pub fn allows_all_flags(&self, authored: &[i32]) -> bool {
        match self {
            Self::NoMembership => false,
            Self::Unrestricted => true,
            Self::Rules(rules) => {
                rules.allows_project()
                    && rules.allows_flag_resource_level()
                    && rules.allows_flag_objects(authored)
            }
        }
    }

    /// The flags that carry an object rule for the caller.
    fn flag_object_ids(&self) -> Vec<i32> {
        match self {
            Self::Rules(rules) => rules
                .flag_objects
                .iter()
                .filter_map(|(id, _)| id.parse().ok())
                .collect(),
            _ => Vec::new(),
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

    /// A rule whose id is not a flag id has no author, so only its level decides.
    fn allows_flag_objects(&self, authored: &[i32]) -> bool {
        self.flag_objects.iter().all(|(id, _)| {
            id.parse().is_ok_and(|id: i32| authored.contains(&id)) || self.allows_flag_object(id)
        })
    }
}

/// The flags among `ids` that the user created in any team of the project. A soft-deleted flag
/// counts, and an id without a row in the project is in nobody's list.
async fn authored_flag_ids(
    state: &State,
    project_id: i64,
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
        "SELECT f.id FROM posthog_featureflag f
         JOIN posthog_team t ON t.id = f.team_id
         WHERE t.project_id = $1 AND f.id = ANY($2) AND f.created_by_id = $3",
    )
    .bind(project_id)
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

/// Remembers, per team and user, whether a personal-key user may read the team's feature flags.
/// SDKs poll `/flags/definitions` often. A cached answer keeps those polls off Postgres.
/// Nothing evicts an entry early, so a changed access rule takes effect on each pod when its
/// entry expires, which is up to the cache TTL after the change.
#[derive(Clone)]
pub struct FlagDefinitionsAccessCache {
    entries: moka::future::Cache<(i32, i32), bool>,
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

    /// Django's `has_permission` for the user on the team's project. A database failure is not
    /// cached, so the next request asks again.
    pub async fn allows_all_flags(
        &self,
        state: &State,
        team: &Team,
        user_id: i32,
    ) -> Result<bool, FlagError> {
        self.entries
            .try_get_with((team.id, user_id), async {
                const ENDPOINT: &str = "flag_definitions_access";
                // Django reads the rules of the project's root team (`id == project_id`).
                let rules_team_id = project_id_for_team(state, team, ENDPOINT)
                    .await?
                    .and_then(|project_id| i32::try_from(project_id).ok());
                let Some(rules_team_id) = rules_team_id else {
                    return Ok(false);
                };
                let access = FlagAccess::load(state, rules_team_id, user_id, ENDPOINT).await?;
                let ids = access.flag_object_ids();
                let authored = if ids.is_empty() {
                    Vec::new()
                } else {
                    authored_flag_ids(state, i64::from(rules_team_id), user_id, &ids, ENDPOINT)
                        .await?
                };
                Ok::<_, FlagError>(access.allows_all_flags(&authored))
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
    #[case::member_none_on_one_flag(&[(Everyone, "viewer")], &[(FLAG_ID, Member, "none")], false)]
    #[case::everyone_none_on_one_flag(&[], &[(FLAG_ID, Everyone, "none")], false)]
    #[case::role_none_on_one_flag(&[(Everyone, "viewer")], &[(FLAG_ID, Role, "none")], false)]
    #[case::none_on_one_of_two_flags(&[], &[(FLAG_ID, Everyone, "viewer"), (OTHER_FLAG_ID, Everyone, "none")], false)]
    #[case::member_viewer_beats_everyone_none(&[], &[(FLAG_ID, Everyone, "none"), (FLAG_ID, Member, "viewer")], true)]
    #[case::grants_on_every_flag_object(&[(Everyone, "viewer")], &[(FLAG_ID, Member, "editor"), (OTHER_FLAG_ID, Member, "viewer")], true)]
    fn test_all_flags_access(
        #[case] flags: &[(Subject, &str)],
        #[case] flag_objects: &[(i32, Subject, &str)],
        #[case] expected: bool,
    ) {
        let access = FlagAccess::Rules(rules(&[], flags, flag_objects));
        assert_eq!(access.allows_all_flags(&[]), expected);
    }

    #[rstest]
    #[case::creator_of_private_flag(&[FLAG_ID], true)]
    #[case::private_flag_by_other_author(&[], false)]
    #[case::creator_of_another_flag(&[OTHER_FLAG_ID], false)]
    fn test_all_flags_access_authored(#[case] authored: &[i32], #[case] expected: bool) {
        let access = FlagAccess::Rules(rules(&[], &[], &[(FLAG_ID, Everyone, "none")]));
        assert_eq!(access.allows_all_flags(authored), expected);
    }

    #[test]
    fn test_all_flags_access_refuses_a_rule_without_a_flag_id() {
        let mut rules = rules(&[], &[], &[]);
        rules.flag_objects.push((
            "not-a-flag-id".to_string(),
            Rule {
                subject: Everyone,
                level: FlagLevel::None,
            },
        ));
        assert!(!FlagAccess::Rules(rules).allows_all_flags(&[]));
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

    #[test]
    fn test_no_membership_denies() {
        assert!(!FlagAccess::NoMembership.allows_flags());
        assert!(!FlagAccess::NoMembership.allows_flag(FLAG_ID, Some(USER_ID)));
    }
}
