/**
 * Auto-generated Zod validation schemas from the Django backend OpenAPI schema.
 * To modify these schemas, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import * as zod from 'zod'

/**
 * Read-only anomaly rates of the saved trends insights that anomaly scoring checks.
 * @summary Get the chart points of anomaly series
 */
export const signalsAnomaliesPointsCreateBodySeriesItemSeriesKeyMax = 64

export const signalsAnomaliesPointsCreateBodySeriesMax = 100

export const SignalsAnomaliesPointsCreateBody = /* @__PURE__ */ zod.object({
    series: zod
        .array(
            zod.object({
                insight_id: zod.number().describe('The numeric id of the insight, from an anomaly search row.'),
                series_key: zod
                    .string()
                    .max(signalsAnomaliesPointsCreateBodySeriesItemSeriesKeyMax)
                    .describe('The `series_key` of an anomaly search row.'),
                interval: zod
                    .enum(['hour', 'day', 'week', 'month'])
                    .describe('\* `hour` - Hour\n\* `day` - Day\n\* `week` - Week\n\* `month` - Month')
                    .describe(
                        'The `interval` of the anomaly search row. It sets the length of the chart window.\n\n\* `hour` - Hour\n\* `day` - Day\n\* `week` - Week\n\* `month` - Month'
                    ),
            })
        )
        .min(1)
        .max(signalsAnomaliesPointsCreateBodySeriesMax)
        .describe('The series to read points for, usually one page of anomaly search rows. At most 100.'),
})

/**
 * Partial update of the per-project singleton. Omitted fields keep their value.
 * @summary Update the project's signals config
 */
export const signalsConfigCreateBodyDefaultSlackNotificationChannelMax = 255

export const signalsConfigCreateBodyAutostartBaseBranchesMaxOne = 255

export const signalsConfigCreateBodyScoutInstructionsMax = 20000

export const signalsConfigCreateBodyResearchInstructionsMax = 20000

export const signalsConfigCreateBodyImplementationInstructionsMax = 20000

export const signalsConfigCreateBodyIssueTrackingConfigMaxOne = 255

export const signalsConfigCreateBodyMaxReportsPerDayMax = 2147483647

export const signalsConfigCreateBodyPullRequestLabelMax = 50

export const signalsConfigCreateBodyImplementationRepositoriesItemMax = 255

export const signalsConfigCreateBodyImplementationRepositoriesMax = 20

export const signalsConfigCreateBodyAutoCloseInactiveReportsAfterDaysMin = 0

export const SignalsConfigCreateBody = /* @__PURE__ */ zod.object({
    autostart_enabled: zod
        .boolean()
        .nullish()
        .describe(
            'Master switch for autonomous inbox PRs. Null (never set) leaves autostart on; set false to opt out, so actionable reports still generate and notify but the team never auto-starts an implementation task or opens a PR — reviewers open PRs manually.'
        ),
    default_autostart_priority: zod
        .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
        .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4')
        .optional()
        .describe(
            'Lowest report priority that agents open PRs for, from P0 (highest) to P4 (every priority). Reads as P2 for a project that never set autostart_enabled and still stores the P4 default. Setting autostart_enabled on such a project stores P2, and choosing P4 here also sets autostart_enabled to true.\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'
        ),
    default_slack_notification_channel: zod
        .string()
        .max(signalsConfigCreateBodyDefaultSlackNotificationChannelMax)
        .nullish()
        .describe(
            "Default Slack channel for this team's signal inbox notifications, in the same `channel_id|#channel-name` shape PostHog uses elsewhere (only the channel id is required). Null means no team-level default; per-user channels still apply."
        ),
    default_slack_notification_min_priority: zod
        .union([
            zod
                .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
                .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'),
            zod.enum(['']),
            zod.null(),
        ])
        .optional()
        .describe(
            "Minimum report priority for the project's team Slack channel. P0 is highest. Null includes all reports, including reports without a priority. A set threshold excludes reports without a priority. Personal notification settings are separate.\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4"
        ),
    default_slack_notification_integration: zod
        .number()
        .nullish()
        .describe(
            "Connected Slack integration that owns `default_slack_notification_channel`. Send it together with the channel. A channel saved without it is routed through the team's oldest Slack integration, and clearing the channel clears this too."
        ),
    autostart_base_branches: zod
        .record(zod.string(), zod.string().max(signalsConfigCreateBodyAutostartBaseBranchesMaxOne))
        .optional()
        .describe(
            "Per-repository base branch overrides for auto-started inbox PRs, keyed by 'organization\/repository'. The branch is what the auto-PR targets; omit a repo (or send {}) to keep targeting the repo default branch."
        ),
    scout_instructions: zod
        .string()
        .max(signalsConfigCreateBodyScoutInstructionsMax)
        .optional()
        .describe(
            "Project-level instructions added to every scout run, alongside project instructions and the scout's own brief. Blank uses project instructions only."
        ),
    research_instructions: zod
        .string()
        .max(signalsConfigCreateBodyResearchInstructionsMax)
        .optional()
        .describe(
            'Project-level instructions for the dedicated signal report research stage. Other agent roles do not receive them. Blank uses project instructions only.'
        ),
    implementation_instructions: zod
        .string()
        .max(signalsConfigCreateBodyImplementationInstructionsMax)
        .optional()
        .describe(
            'Project-level instructions for agents implementing signal reports. Other agent roles do not receive them. Blank uses project instructions only.'
        ),
    scout_custom_image_id: zod
        .uuid()
        .nullish()
        .describe(
            'ID of a project-shared custom sandbox image that scout runs without their own image start from. Null uses the standard image. Only a project admin with editor access to skills can set it. An image that is missing or not ready at run time falls back to the standard image.'
        ),
    research_custom_image_id: zod
        .uuid()
        .nullish()
        .describe(
            'ID of a project-shared custom sandbox image that report research and monitoring assessment runs start from. Null uses the standard image. Only a project admin can change it. An image that is missing or not ready at run time falls back to the standard image.'
        ),
    implementation_custom_image_id: zod
        .uuid()
        .nullish()
        .describe(
            'ID of a project-shared custom sandbox image that report implementation runs start from. Null uses the standard image. Only a project admin can change it. An image that is missing or not ready at run time falls back to the standard image.'
        ),
    issue_tracking_integration: zod
        .number()
        .nullish()
        .describe(
            'Connected GitHub, GitLab, Linear, or Jira integration that self-driving opens a tracker issue in for each pull request it makes. Null turns tracker issues off, which is the default.'
        ),
    issue_tracking_config: zod
        .record(zod.string(), zod.string().max(signalsConfigCreateBodyIssueTrackingConfigMaxOne))
        .optional()
        .describe(
            "Where in the tracker the issues land. Required keys depend on the integration kind: github -> {repository}; linear -> {team_id}; jira -> {project_key}; gitlab needs none, because its integration is already bound to one project. An optional 'label' is applied to created GitHub issues."
        ),
    max_reports_per_day: zod
        .number()
        .min(1)
        .max(signalsConfigCreateBodyMaxReportsPerDayMax)
        .nullish()
        .describe(
            "Daily cap on new reports surfacing to the inbox, counted per calendar day in the project's timezone. Once reached, signal ingestion, scout runs, and report research pause until local midnight. Null means unlimited."
        ),
    default_open_pull_request_ready: zod
        .boolean()
        .optional()
        .describe(
            "Whether self-driving pull requests open ready for review instead of draft, so the full CI matrix starts when the pull request is created. False by default. A reviewer's own github_open_pull_request_ready overrides this for reports that suggest them as reviewer."
        ),
    github_issue_writeback_enabled: zod
        .boolean()
        .optional()
        .describe(
            "Whether self-driving comments back on a GitHub issue that raised a report, linking to the report so everybody watching the issue knows it is being researched. The comment is public on the issue thread and carries a link only, never report content. False by default. Needs a GitHub integration that can reach the issue's repository."
        ),
    pull_request_label_enabled: zod
        .boolean()
        .optional()
        .describe(
            'Whether self-driving adds a label to every pull request it opens, so GitHub search, saved searches, and notification rules can separate them from other automation on the repository. False by default. Needs a GitHub integration that can reach the repository.'
        ),
    pull_request_label: zod
        .string()
        .max(signalsConfigCreateBodyPullRequestLabelMax)
        .nullish()
        .describe(
            "The label name self-driving applies, at most 50 characters. Null or blank means 'self-driving'. The label is created in the repository when it does not exist yet. Only used while pull_request_label_enabled is true."
        ),
    implementation_repositories: zod
        .array(zod.string().max(signalsConfigCreateBodyImplementationRepositoriesItemMax))
        .max(signalsConfigCreateBodyImplementationRepositoriesMax)
        .optional()
        .describe(
            "Extra GitHub repositories, as 'organization\/repository', that self-driving implementation tasks can read and write within the connected GitHub App's permissions, for example an assets repository for PR screenshots. A task gets only the entries with the same owner as its selected repository. They are not cloned, and the PR still targets the selected repository. Each new entry must be reachable through one of the project's GitHub installations. Changes apply to tasks started afterwards. Empty by default."
        ),
    anomaly_scoring_enabled: zod
        .boolean()
        .optional()
        .describe(
            "Whether anomaly scoring runs while the Product analytics source (analytics \/ anomaly_investigation) is on. Scoring checks this project's active trends insights for anomalies and writes the results as $anomaly_score events, which are not billed. True by default. False stops new scores and keeps alert signals; events written before stay. Turning the source off stops scoring whatever this value is, and turning the source on again keeps this value. Turning it on does not enroll a project that anomaly_scoring_available reports as not covered."
        ),
    auto_close_inactive_reports_after_days: zod
        .number()
        .min(signalsConfigCreateBodyAutoCloseInactiveReportsAfterDaysMin)
        .optional()
        .describe(
            'Days without activity after which PostHog closes an inbox report. 0 keeps inactive reports open. Accepted values: 0, 14. A report counts as active when a signal joined it, an agent or a person added to its work log, a person opened it, or one of its pull requests changed on GitHub. A closed report moves to the dismissed list with the reason `inactive`, and its open pull requests that PostHog opened are closed with a comment, except pull requests from work a person claimed. The report can be restored. A later signal about the same issue starts a new report. Reports written by a person are never closed this way. 14 by default for projects created on or after 2026-12-01, 0 by default for older projects.'
        ),
})

/**
 * @summary Monitor a pull request
 */
export const signalsMonitorPrCreateBodyPrUrlMax = 500

export const signalsMonitorPrCreateBodyNoteDefault = ``
export const signalsMonitorPrCreateBodyNoteMax = 4000

export const SignalsMonitorPrCreateBody = /* @__PURE__ */ zod.object({
    pr_url: zod
        .url()
        .max(signalsMonitorPrCreateBodyPrUrlMax)
        .describe(
            "GitHub pull request URL for a branch in a repository connected to this project's GitHub integration. Open, draft, and merged PRs within the last 90 days are supported."
        ),
    note: zod
        .string()
        .max(signalsMonitorPrCreateBodyNoteMax)
        .default(signalsMonitorPrCreateBodyNoteDefault)
        .describe(
            'Optional team-visible steering context about what to monitor, such as a conversion step, error rate, or affected audience. Omit when the research agent should identify the key metric from the pull request and project data.'
        ),
})

export const signalsOnboardingCreateBodyScannerIdsMax = 100

export const signalsOnboardingCreateBodyActivationScoutsItemMax = 200

export const signalsOnboardingCreateBodyActivationScoutsMax = 50

export const SignalsOnboardingCreateBody = /* @__PURE__ */ zod.object({
    onboarding_origin: zod
        .enum(['app', 'agent'])
        .describe('\* `app` - App\n\* `agent` - Agent')
        .optional()
        .describe('Where setup started: the app or a link from an agent.\n\n\* `app` - App\n\* `agent` - Agent'),
    activation_mode: zod
        .enum(['github_optional'])
        .describe('\* `github_optional` - GitHub optional')
        .optional()
        .describe(
            'Activate the GitHub-optional pilot. Requires project eligibility and leaves automatic implementation off.\n\n\* `github_optional` - GitHub optional'
        ),
    step: zod
        .enum(['signals', 'scouts', 'github'])
        .describe('\* `signals` - Signals\n\* `scouts` - Scouts\n\* `github` - GitHub')
        .describe(
            'Step to resume after returning.\n\n\* `signals` - Signals\n\* `scouts` - Scouts\n\* `github` - GitHub'
        ),
    setup_mode: zod
        .enum(['quick', 'guided'])
        .describe('\* `quick` - Quick\n\* `guided` - Guided')
        .optional()
        .describe(
            'How setup was chosen: quick activation from the welcome screen, or the guided steps.\n\n\* `quick` - Quick\n\* `guided` - Guided'
        ),
    sources: zod
        .array(
            zod.object({
                source_product: zod
                    .enum([
                        'session_replay',
                        'llm_analytics',
                        'github',
                        'linear',
                        'jira',
                        'zendesk',
                        'conversations',
                        'error_tracking',
                        'pganalyze',
                        'signals_scout',
                        'signals_check',
                        'user_authored',
                        'logs',
                        'health_checks',
                        'endpoints',
                        'replay_vision',
                        'analytics',
                        'slack',
                        'freshdesk',
                        'freshservice',
                        'front',
                        'gorgias',
                        'kustomer',
                        'dixa',
                        'plain',
                        'gitlab',
                        'gitea',
                        'shortcut',
                        'sentry',
                        'rollbar',
                        'bugsnag',
                        'honeybadger',
                        'raygun',
                        'datadog',
                        'snyk',
                        'sonarqube',
                        'semgrep',
                        'rapid7_insightvm',
                        'featurebase',
                        'frill',
                        'aha',
                        'uservoice',
                        'productboard',
                        'canny',
                        'asknicely',
                        'retently',
                        'appfigures',
                        'appfollow',
                        'judgeme_reviews',
                        'intercom',
                        'hubspot',
                        'engineering_analytics',
                        'google_search_console',
                        'bing_webmaster_tools',
                        'ahrefs',
                        'semrush',
                        'pagerduty',
                        'opsgenie',
                        'incident_io',
                        'firehydrant',
                        'squadcast',
                        'servicenow',
                        'solarwinds_service_desk',
                        'grafana_irm',
                        'xmatters',
                        'betterstack',
                        'newrelic',
                        'trigger_dev',
                        'checkly',
                        'roark',
                        'monte_carlo',
                        'bigeye',
                        'aws_security_hub',
                        'aws_guardduty',
                        'aws_inspector',
                        'microsoft_defender_cloud_apps',
                        'clickup',
                        'wrike',
                        'trello',
                        'bugherd',
                        'dynamics365',
                        'zoho_crm',
                        'planhat',
                        'trustpilot',
                        'okendo',
                        'sleekplan',
                        'bettermode',
                        'discourse',
                        'mintlify',
                        'langsmith',
                        'sprig',
                        'gainsight_px',
                        'dynatrace',
                        'statuspage',
                        'cronitor',
                        'instatus',
                        'rootly',
                        'zenduty',
                        'splunk_observability_cloud',
                        'uptimerobot',
                        'rootly_alerts',
                        'incident_io_alerts',
                        'firehydrant_alerts',
                        'grafana_irm_alert_groups',
                        'asana',
                        'monday',
                        'plane',
                        'azure_devops',
                        'helpscout',
                        'decagon',
                        'vitally',
                        'intercom_tickets',
                        'pylon',
                        'usersnap',
                        'typeform',
                        'qualtrics',
                        'surveymonkey',
                        'formbricks',
                        'survicate',
                        'surveysparrow',
                        'lacework',
                        'orca_security',
                        'tenable_vulnerability_management',
                        'google_play_console',
                        'azure_application_insights',
                        'appsignal',
                        'cursor',
                        'github_dependabot',
                        'github_code_scanning',
                        'github_secret_scanning',
                        'beamer',
                        'beamer_nps',
                        'chameleon',
                        'etsy',
                        'featurebase_surveys',
                        'g2',
                        'gumroad',
                        'trustpilot_product_reviews',
                        'uservoice_nps',
                        'vitally_nps',
                        'woocommerce',
                        'yotpo',
                        'airbrake',
                        'amazon_cloudwatch',
                        'logicmonitor',
                        'mux',
                        'sonarcloud',
                        'checkmarx',
                        'veracode',
                        'veracode_sca',
                        'semgrep_sca',
                        'gitguardian',
                        'infisical',
                        'aws_macie',
                        'sentinelone',
                        'jfrog_xray',
                        'dynatrace_security',
                        'app_store_connect',
                        'sentry_feedback',
                    ])
                    .describe(
                        '\* `session_replay` - Session replay\n\* `llm_analytics` - LLM analytics\n\* `github` - GitHub\n\* `linear` - Linear\n\* `jira` - Jira\n\* `zendesk` - Zendesk\n\* `conversations` - Conversations\n\* `error_tracking` - Error tracking\n\* `pganalyze` - pganalyze\n\* `signals_scout` - Signals scout\n\* `signals_check` - Report check\n\* `user_authored` - Team member\n\* `logs` - Logs\n\* `health_checks` - Health checks\n\* `endpoints` - Endpoints\n\* `replay_vision` - Replay Vision\n\* `analytics` - Product analytics\n\* `slack` - Slack\n\* `freshdesk` - Freshdesk\n\* `freshservice` - Freshservice\n\* `front` - Front\n\* `gorgias` - Gorgias\n\* `kustomer` - Kustomer\n\* `dixa` - Dixa\n\* `plain` - Plain\n\* `gitlab` - GitLab\n\* `gitea` - Gitea\n\* `shortcut` - Shortcut\n\* `sentry` - Sentry\n\* `rollbar` - Rollbar\n\* `bugsnag` - Bugsnag\n\* `honeybadger` - Honeybadger\n\* `raygun` - Raygun\n\* `datadog` - Datadog\n\* `snyk` - Snyk\n\* `sonarqube` - SonarQube\n\* `semgrep` - Semgrep\n\* `rapid7_insightvm` - Rapid7 InsightVM\n\* `featurebase` - Featurebase\n\* `frill` - Frill\n\* `aha` - Aha\n\* `uservoice` - UserVoice\n\* `productboard` - Productboard\n\* `canny` - Canny\n\* `asknicely` - AskNicely\n\* `retently` - Retently\n\* `appfigures` - Appfigures\n\* `appfollow` - AppFollow\n\* `judgeme_reviews` - Judge.me\n\* `intercom` - Intercom\n\* `hubspot` - HubSpot\n\* `engineering_analytics` - Engineering analytics\n\* `google_search_console` - Google Search Console\n\* `bing_webmaster_tools` - Bing Webmaster Tools\n\* `ahrefs` - Ahrefs\n\* `semrush` - Semrush\n\* `pagerduty` - PagerDuty\n\* `opsgenie` - Opsgenie\n\* `incident_io` - incident.io\n\* `firehydrant` - FireHydrant\n\* `squadcast` - Squadcast\n\* `servicenow` - ServiceNow\n\* `solarwinds_service_desk` - SolarWinds Service Desk\n\* `grafana_irm` - Grafana IRM\n\* `xmatters` - xMatters\n\* `betterstack` - Better Stack\n\* `newrelic` - New Relic\n\* `trigger_dev` - Trigger.dev\n\* `checkly` - Checkly\n\* `roark` - Roark\n\* `monte_carlo` - Monte Carlo\n\* `bigeye` - Bigeye\n\* `aws_security_hub` - AWS Security Hub\n\* `aws_guardduty` - AWS GuardDuty\n\* `aws_inspector` - AWS Inspector\n\* `microsoft_defender_cloud_apps` - Microsoft Defender for Cloud Apps\n\* `clickup` - ClickUp\n\* `wrike` - Wrike\n\* `trello` - Trello\n\* `bugherd` - BugHerd\n\* `dynamics365` - Dynamics 365\n\* `zoho_crm` - Zoho CRM\n\* `planhat` - Planhat\n\* `trustpilot` - Trustpilot\n\* `okendo` - Okendo\n\* `sleekplan` - Sleekplan\n\* `bettermode` - Bettermode\n\* `discourse` - Discourse\n\* `mintlify` - Mintlify\n\* `langsmith` - LangSmith\n\* `sprig` - Sprig\n\* `gainsight_px` - Gainsight PX\n\* `dynatrace` - Dynatrace\n\* `statuspage` - Statuspage\n\* `cronitor` - Cronitor\n\* `instatus` - Instatus\n\* `rootly` - Rootly\n\* `zenduty` - Zenduty\n\* `splunk_observability_cloud` - Splunk Observability Cloud\n\* `uptimerobot` - UptimeRobot\n\* `rootly_alerts` - Rootly alerts\n\* `incident_io_alerts` - incident.io alerts\n\* `firehydrant_alerts` - FireHydrant alerts\n\* `grafana_irm_alert_groups` - Grafana IRM alert groups\n\* `asana` - Asana\n\* `monday` - monday.com\n\* `plane` - Plane\n\* `azure_devops` - Azure DevOps\n\* `helpscout` - Help Scout\n\* `decagon` - Decagon\n\* `vitally` - Vitally\n\* `intercom_tickets` - Intercom tickets\n\* `pylon` - Pylon\n\* `usersnap` - Usersnap\n\* `typeform` - Typeform\n\* `qualtrics` - Qualtrics\n\* `surveymonkey` - SurveyMonkey\n\* `formbricks` - Formbricks\n\* `survicate` - Survicate\n\* `surveysparrow` - SurveySparrow\n\* `lacework` - Lacework\n\* `orca_security` - Orca Security\n\* `tenable_vulnerability_management` - Tenable Vulnerability Management\n\* `google_play_console` - Google Play Console\n\* `azure_application_insights` - Azure Application Insights\n\* `appsignal` - AppSignal\n\* `cursor` - Cursor\n\* `github_dependabot` - GitHub Dependabot\n\* `github_code_scanning` - GitHub code scanning\n\* `github_secret_scanning` - GitHub secret scanning\n\* `beamer` - Beamer\n\* `beamer_nps` - Beamer NPS\n\* `chameleon` - Chameleon\n\* `etsy` - Etsy\n\* `featurebase_surveys` - Featurebase surveys\n\* `g2` - G2\n\* `gumroad` - Gumroad\n\* `trustpilot_product_reviews` - Trustpilot product reviews\n\* `uservoice_nps` - UserVoice NPS\n\* `vitally_nps` - Vitally NPS\n\* `woocommerce` - WooCommerce\n\* `yotpo` - Yotpo\n\* `airbrake` - Airbrake\n\* `amazon_cloudwatch` - Amazon CloudWatch\n\* `logicmonitor` - LogicMonitor\n\* `mux` - Mux\n\* `sonarcloud` - SonarCloud\n\* `checkmarx` - Checkmarx\n\* `veracode` - Veracode\n\* `veracode_sca` - Veracode SCA\n\* `semgrep_sca` - Semgrep Supply Chain\n\* `gitguardian` - GitGuardian\n\* `infisical` - Infisical\n\* `aws_macie` - AWS Macie\n\* `sentinelone` - SentinelOne\n\* `jfrog_xray` - JFrog Xray\n\* `dynatrace_security` - Dynatrace Application Security\n\* `app_store_connect` - App Store Connect\n\* `sentry_feedback` - Sentry user feedback'
                    )
                    .describe(
                        'Source product selected during setup.\n\n\* `session_replay` - Session replay\n\* `llm_analytics` - LLM analytics\n\* `github` - GitHub\n\* `linear` - Linear\n\* `jira` - Jira\n\* `zendesk` - Zendesk\n\* `conversations` - Conversations\n\* `error_tracking` - Error tracking\n\* `pganalyze` - pganalyze\n\* `signals_scout` - Signals scout\n\* `signals_check` - Report check\n\* `user_authored` - Team member\n\* `logs` - Logs\n\* `health_checks` - Health checks\n\* `endpoints` - Endpoints\n\* `replay_vision` - Replay Vision\n\* `analytics` - Product analytics\n\* `slack` - Slack\n\* `freshdesk` - Freshdesk\n\* `freshservice` - Freshservice\n\* `front` - Front\n\* `gorgias` - Gorgias\n\* `kustomer` - Kustomer\n\* `dixa` - Dixa\n\* `plain` - Plain\n\* `gitlab` - GitLab\n\* `gitea` - Gitea\n\* `shortcut` - Shortcut\n\* `sentry` - Sentry\n\* `rollbar` - Rollbar\n\* `bugsnag` - Bugsnag\n\* `honeybadger` - Honeybadger\n\* `raygun` - Raygun\n\* `datadog` - Datadog\n\* `snyk` - Snyk\n\* `sonarqube` - SonarQube\n\* `semgrep` - Semgrep\n\* `rapid7_insightvm` - Rapid7 InsightVM\n\* `featurebase` - Featurebase\n\* `frill` - Frill\n\* `aha` - Aha\n\* `uservoice` - UserVoice\n\* `productboard` - Productboard\n\* `canny` - Canny\n\* `asknicely` - AskNicely\n\* `retently` - Retently\n\* `appfigures` - Appfigures\n\* `appfollow` - AppFollow\n\* `judgeme_reviews` - Judge.me\n\* `intercom` - Intercom\n\* `hubspot` - HubSpot\n\* `engineering_analytics` - Engineering analytics\n\* `google_search_console` - Google Search Console\n\* `bing_webmaster_tools` - Bing Webmaster Tools\n\* `ahrefs` - Ahrefs\n\* `semrush` - Semrush\n\* `pagerduty` - PagerDuty\n\* `opsgenie` - Opsgenie\n\* `incident_io` - incident.io\n\* `firehydrant` - FireHydrant\n\* `squadcast` - Squadcast\n\* `servicenow` - ServiceNow\n\* `solarwinds_service_desk` - SolarWinds Service Desk\n\* `grafana_irm` - Grafana IRM\n\* `xmatters` - xMatters\n\* `betterstack` - Better Stack\n\* `newrelic` - New Relic\n\* `trigger_dev` - Trigger.dev\n\* `checkly` - Checkly\n\* `roark` - Roark\n\* `monte_carlo` - Monte Carlo\n\* `bigeye` - Bigeye\n\* `aws_security_hub` - AWS Security Hub\n\* `aws_guardduty` - AWS GuardDuty\n\* `aws_inspector` - AWS Inspector\n\* `microsoft_defender_cloud_apps` - Microsoft Defender for Cloud Apps\n\* `clickup` - ClickUp\n\* `wrike` - Wrike\n\* `trello` - Trello\n\* `bugherd` - BugHerd\n\* `dynamics365` - Dynamics 365\n\* `zoho_crm` - Zoho CRM\n\* `planhat` - Planhat\n\* `trustpilot` - Trustpilot\n\* `okendo` - Okendo\n\* `sleekplan` - Sleekplan\n\* `bettermode` - Bettermode\n\* `discourse` - Discourse\n\* `mintlify` - Mintlify\n\* `langsmith` - LangSmith\n\* `sprig` - Sprig\n\* `gainsight_px` - Gainsight PX\n\* `dynatrace` - Dynatrace\n\* `statuspage` - Statuspage\n\* `cronitor` - Cronitor\n\* `instatus` - Instatus\n\* `rootly` - Rootly\n\* `zenduty` - Zenduty\n\* `splunk_observability_cloud` - Splunk Observability Cloud\n\* `uptimerobot` - UptimeRobot\n\* `rootly_alerts` - Rootly alerts\n\* `incident_io_alerts` - incident.io alerts\n\* `firehydrant_alerts` - FireHydrant alerts\n\* `grafana_irm_alert_groups` - Grafana IRM alert groups\n\* `asana` - Asana\n\* `monday` - monday.com\n\* `plane` - Plane\n\* `azure_devops` - Azure DevOps\n\* `helpscout` - Help Scout\n\* `decagon` - Decagon\n\* `vitally` - Vitally\n\* `intercom_tickets` - Intercom tickets\n\* `pylon` - Pylon\n\* `usersnap` - Usersnap\n\* `typeform` - Typeform\n\* `qualtrics` - Qualtrics\n\* `surveymonkey` - SurveyMonkey\n\* `formbricks` - Formbricks\n\* `survicate` - Survicate\n\* `surveysparrow` - SurveySparrow\n\* `lacework` - Lacework\n\* `orca_security` - Orca Security\n\* `tenable_vulnerability_management` - Tenable Vulnerability Management\n\* `google_play_console` - Google Play Console\n\* `azure_application_insights` - Azure Application Insights\n\* `appsignal` - AppSignal\n\* `cursor` - Cursor\n\* `github_dependabot` - GitHub Dependabot\n\* `github_code_scanning` - GitHub code scanning\n\* `github_secret_scanning` - GitHub secret scanning\n\* `beamer` - Beamer\n\* `beamer_nps` - Beamer NPS\n\* `chameleon` - Chameleon\n\* `etsy` - Etsy\n\* `featurebase_surveys` - Featurebase surveys\n\* `g2` - G2\n\* `gumroad` - Gumroad\n\* `trustpilot_product_reviews` - Trustpilot product reviews\n\* `uservoice_nps` - UserVoice NPS\n\* `vitally_nps` - Vitally NPS\n\* `woocommerce` - WooCommerce\n\* `yotpo` - Yotpo\n\* `airbrake` - Airbrake\n\* `amazon_cloudwatch` - Amazon CloudWatch\n\* `logicmonitor` - LogicMonitor\n\* `mux` - Mux\n\* `sonarcloud` - SonarCloud\n\* `checkmarx` - Checkmarx\n\* `veracode` - Veracode\n\* `veracode_sca` - Veracode SCA\n\* `semgrep_sca` - Semgrep Supply Chain\n\* `gitguardian` - GitGuardian\n\* `infisical` - Infisical\n\* `aws_macie` - AWS Macie\n\* `sentinelone` - SentinelOne\n\* `jfrog_xray` - JFrog Xray\n\* `dynatrace_security` - Dynatrace Application Security\n\* `app_store_connect` - App Store Connect\n\* `sentry_feedback` - Sentry user feedback'
                    ),
                source_type: zod
                    .enum([
                        'session_analysis_cluster',
                        'evaluation_report',
                        'issue',
                        'ticket',
                        'issue_created',
                        'issue_reopened',
                        'issue_spiking',
                        'cross_source_issue',
                        'alert_state_change',
                        'health_issue',
                        'endpoint_execution_failed',
                        'endpoint_breakdown_limit_exceeded',
                        'scanner_finding',
                        'anomaly_investigation',
                        'feedback',
                        'review',
                        'ci_flaky_check',
                        'ci_broken_default_branch',
                        'ci_duration_regression',
                        'search_opportunity',
                        'incident',
                    ])
                    .describe(
                        '\* `session_analysis_cluster` - Session analysis cluster\n\* `evaluation_report` - Evaluation report\n\* `issue` - Issue\n\* `ticket` - Ticket\n\* `issue_created` - Issue created\n\* `issue_reopened` - Issue reopened\n\* `issue_spiking` - Issue spiking\n\* `cross_source_issue` - Cross source issue\n\* `alert_state_change` - Alert state change\n\* `health_issue` - Health issue\n\* `endpoint_execution_failed` - Endpoint execution failed\n\* `endpoint_breakdown_limit_exceeded` - Endpoint breakdown limit exceeded\n\* `scanner_finding` - Scanner finding\n\* `anomaly_investigation` - Anomaly investigation\n\* `feedback` - Feedback\n\* `review` - Review\n\* `ci_flaky_check` - CI flaky check\n\* `ci_broken_default_branch` - CI broken default branch\n\* `ci_duration_regression` - CI duration regression\n\* `search_opportunity` - Search opportunity\n\* `incident` - Incident'
                    )
                    .describe(
                        'Signal type selected during setup.\n\n\* `session_analysis_cluster` - Session analysis cluster\n\* `evaluation_report` - Evaluation report\n\* `issue` - Issue\n\* `ticket` - Ticket\n\* `issue_created` - Issue created\n\* `issue_reopened` - Issue reopened\n\* `issue_spiking` - Issue spiking\n\* `cross_source_issue` - Cross source issue\n\* `alert_state_change` - Alert state change\n\* `health_issue` - Health issue\n\* `endpoint_execution_failed` - Endpoint execution failed\n\* `endpoint_breakdown_limit_exceeded` - Endpoint breakdown limit exceeded\n\* `scanner_finding` - Scanner finding\n\* `anomaly_investigation` - Anomaly investigation\n\* `feedback` - Feedback\n\* `review` - Review\n\* `ci_flaky_check` - CI flaky check\n\* `ci_broken_default_branch` - CI broken default branch\n\* `ci_duration_regression` - CI duration regression\n\* `search_opportunity` - Search opportunity\n\* `incident` - Incident'
                    ),
                enabled: zod.boolean().describe('Whether this source should be enabled at activation.'),
            })
        )
        .describe('Staged signal source choices.'),
    scanner_ids: zod
        .array(zod.uuid())
        .max(signalsOnboardingCreateBodyScannerIdsMax)
        .describe('Existing enabled scanners selected to emit signals.'),
    suggestions: zod
        .array(
            zod.object({
                id: zod.string().describe('Stable id of this suggestion within the batch; use it to dismiss.'),
                kind: zod
                    .enum(['canonical', 'custom'])
                    .describe('\* `canonical` - canonical\n\* `custom` - custom')
                    .describe(
                        '`canonical`: enable a PostHog-authored scout that exists but is off. `custom`: create a drafted scout.\n\n\* `canonical` - canonical\n\* `custom` - custom'
                    ),
                skill_name: zod
                    .string()
                    .describe(
                        "The scout's `signals-scout-\*` skill name (existing for canonical, proposed for custom)."
                    ),
                title: zod.string().describe('Short sentence-case title: what the scout watches.'),
                why_here: zod.string().describe('Project-specific evidence for this suggestion, in prose.'),
                description: zod
                    .string()
                    .describe('Custom only: the one-line description the scout would be created with.'),
                draft_body: zod
                    .string()
                    .describe('Custom only: the complete skill body the scout would be created with.'),
                proposed_config: zod
                    .object({
                        run_cron_schedule: zod
                            .string()
                            .nullish()
                            .describe(
                                'Suggested five-field cron schedule in the project timezone, or null for an interval.'
                            ),
                        run_interval_minutes: zod
                            .number()
                            .nullish()
                            .describe(
                                'Suggested minutes between runs when no cron is given; null means the daily default.'
                            ),
                        emit: zod
                            .boolean()
                            .describe('Whether the suggested scout should write to the inbox (false = dry run).'),
                    })
                    .describe('Suggested schedule and emit posture.'),
                gap: zod.boolean().describe('True when nothing in the current fleet covers this.'),
                confidence: zod
                    .enum(['high', 'medium', 'low'])
                    .describe('\* `high` - high\n\* `medium` - medium\n\* `low` - low')
                    .describe("The producer's confidence.\n\n\* `low` - low\n\* `medium` - medium\n\* `high` - high"),
            })
        )
        .describe('Selected scout suggestion drafts.'),
    activation_scouts: zod
        .array(zod.string().max(signalsOnboardingCreateBodyActivationScoutsItemMax))
        .max(signalsOnboardingCreateBodyActivationScoutsMax)
        .optional()
        .describe('Scouts enabled by an unfinished activation, retained to undo later deselections.'),
    automatic_implementation: zod.boolean().describe('Opt in to automatically creating pull requests.'),
    implementation_priority: zod
        .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
        .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4')
        .describe(
            'Lowest priority to implement automatically; P1 includes P0 and P1.\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'
        ),
})

export const signalsOnboardingCompleteCreateBodyScannerIdsMax = 100

export const signalsOnboardingCompleteCreateBodyActivationScoutsItemMax = 200

export const signalsOnboardingCompleteCreateBodyActivationScoutsMax = 50

export const SignalsOnboardingCompleteCreateBody = /* @__PURE__ */ zod.object({
    onboarding_origin: zod
        .enum(['app', 'agent'])
        .describe('\* `app` - App\n\* `agent` - Agent')
        .optional()
        .describe('Where setup started: the app or a link from an agent.\n\n\* `app` - App\n\* `agent` - Agent'),
    activation_mode: zod
        .enum(['github_optional'])
        .describe('\* `github_optional` - GitHub optional')
        .optional()
        .describe(
            'Activate the GitHub-optional pilot. Requires project eligibility and leaves automatic implementation off.\n\n\* `github_optional` - GitHub optional'
        ),
    step: zod
        .enum(['signals', 'scouts', 'github'])
        .describe('\* `signals` - Signals\n\* `scouts` - Scouts\n\* `github` - GitHub')
        .describe(
            'Step to resume after returning.\n\n\* `signals` - Signals\n\* `scouts` - Scouts\n\* `github` - GitHub'
        ),
    setup_mode: zod
        .enum(['quick', 'guided'])
        .describe('\* `quick` - Quick\n\* `guided` - Guided')
        .optional()
        .describe(
            'How setup was chosen: quick activation from the welcome screen, or the guided steps.\n\n\* `quick` - Quick\n\* `guided` - Guided'
        ),
    sources: zod
        .array(
            zod.object({
                source_product: zod
                    .enum([
                        'session_replay',
                        'llm_analytics',
                        'github',
                        'linear',
                        'jira',
                        'zendesk',
                        'conversations',
                        'error_tracking',
                        'pganalyze',
                        'signals_scout',
                        'signals_check',
                        'user_authored',
                        'logs',
                        'health_checks',
                        'endpoints',
                        'replay_vision',
                        'analytics',
                        'slack',
                        'freshdesk',
                        'freshservice',
                        'front',
                        'gorgias',
                        'kustomer',
                        'dixa',
                        'plain',
                        'gitlab',
                        'gitea',
                        'shortcut',
                        'sentry',
                        'rollbar',
                        'bugsnag',
                        'honeybadger',
                        'raygun',
                        'datadog',
                        'snyk',
                        'sonarqube',
                        'semgrep',
                        'rapid7_insightvm',
                        'featurebase',
                        'frill',
                        'aha',
                        'uservoice',
                        'productboard',
                        'canny',
                        'asknicely',
                        'retently',
                        'appfigures',
                        'appfollow',
                        'judgeme_reviews',
                        'intercom',
                        'hubspot',
                        'engineering_analytics',
                        'google_search_console',
                        'bing_webmaster_tools',
                        'ahrefs',
                        'semrush',
                        'pagerduty',
                        'opsgenie',
                        'incident_io',
                        'firehydrant',
                        'squadcast',
                        'servicenow',
                        'solarwinds_service_desk',
                        'grafana_irm',
                        'xmatters',
                        'betterstack',
                        'newrelic',
                        'trigger_dev',
                        'checkly',
                        'roark',
                        'monte_carlo',
                        'bigeye',
                        'aws_security_hub',
                        'aws_guardduty',
                        'aws_inspector',
                        'microsoft_defender_cloud_apps',
                        'clickup',
                        'wrike',
                        'trello',
                        'bugherd',
                        'dynamics365',
                        'zoho_crm',
                        'planhat',
                        'trustpilot',
                        'okendo',
                        'sleekplan',
                        'bettermode',
                        'discourse',
                        'mintlify',
                        'langsmith',
                        'sprig',
                        'gainsight_px',
                        'dynatrace',
                        'statuspage',
                        'cronitor',
                        'instatus',
                        'rootly',
                        'zenduty',
                        'splunk_observability_cloud',
                        'uptimerobot',
                        'rootly_alerts',
                        'incident_io_alerts',
                        'firehydrant_alerts',
                        'grafana_irm_alert_groups',
                        'asana',
                        'monday',
                        'plane',
                        'azure_devops',
                        'helpscout',
                        'decagon',
                        'vitally',
                        'intercom_tickets',
                        'pylon',
                        'usersnap',
                        'typeform',
                        'qualtrics',
                        'surveymonkey',
                        'formbricks',
                        'survicate',
                        'surveysparrow',
                        'lacework',
                        'orca_security',
                        'tenable_vulnerability_management',
                        'google_play_console',
                        'azure_application_insights',
                        'appsignal',
                        'cursor',
                        'github_dependabot',
                        'github_code_scanning',
                        'github_secret_scanning',
                        'beamer',
                        'beamer_nps',
                        'chameleon',
                        'etsy',
                        'featurebase_surveys',
                        'g2',
                        'gumroad',
                        'trustpilot_product_reviews',
                        'uservoice_nps',
                        'vitally_nps',
                        'woocommerce',
                        'yotpo',
                        'airbrake',
                        'amazon_cloudwatch',
                        'logicmonitor',
                        'mux',
                        'sonarcloud',
                        'checkmarx',
                        'veracode',
                        'veracode_sca',
                        'semgrep_sca',
                        'gitguardian',
                        'infisical',
                        'aws_macie',
                        'sentinelone',
                        'jfrog_xray',
                        'dynatrace_security',
                        'app_store_connect',
                        'sentry_feedback',
                    ])
                    .describe(
                        '\* `session_replay` - Session replay\n\* `llm_analytics` - LLM analytics\n\* `github` - GitHub\n\* `linear` - Linear\n\* `jira` - Jira\n\* `zendesk` - Zendesk\n\* `conversations` - Conversations\n\* `error_tracking` - Error tracking\n\* `pganalyze` - pganalyze\n\* `signals_scout` - Signals scout\n\* `signals_check` - Report check\n\* `user_authored` - Team member\n\* `logs` - Logs\n\* `health_checks` - Health checks\n\* `endpoints` - Endpoints\n\* `replay_vision` - Replay Vision\n\* `analytics` - Product analytics\n\* `slack` - Slack\n\* `freshdesk` - Freshdesk\n\* `freshservice` - Freshservice\n\* `front` - Front\n\* `gorgias` - Gorgias\n\* `kustomer` - Kustomer\n\* `dixa` - Dixa\n\* `plain` - Plain\n\* `gitlab` - GitLab\n\* `gitea` - Gitea\n\* `shortcut` - Shortcut\n\* `sentry` - Sentry\n\* `rollbar` - Rollbar\n\* `bugsnag` - Bugsnag\n\* `honeybadger` - Honeybadger\n\* `raygun` - Raygun\n\* `datadog` - Datadog\n\* `snyk` - Snyk\n\* `sonarqube` - SonarQube\n\* `semgrep` - Semgrep\n\* `rapid7_insightvm` - Rapid7 InsightVM\n\* `featurebase` - Featurebase\n\* `frill` - Frill\n\* `aha` - Aha\n\* `uservoice` - UserVoice\n\* `productboard` - Productboard\n\* `canny` - Canny\n\* `asknicely` - AskNicely\n\* `retently` - Retently\n\* `appfigures` - Appfigures\n\* `appfollow` - AppFollow\n\* `judgeme_reviews` - Judge.me\n\* `intercom` - Intercom\n\* `hubspot` - HubSpot\n\* `engineering_analytics` - Engineering analytics\n\* `google_search_console` - Google Search Console\n\* `bing_webmaster_tools` - Bing Webmaster Tools\n\* `ahrefs` - Ahrefs\n\* `semrush` - Semrush\n\* `pagerduty` - PagerDuty\n\* `opsgenie` - Opsgenie\n\* `incident_io` - incident.io\n\* `firehydrant` - FireHydrant\n\* `squadcast` - Squadcast\n\* `servicenow` - ServiceNow\n\* `solarwinds_service_desk` - SolarWinds Service Desk\n\* `grafana_irm` - Grafana IRM\n\* `xmatters` - xMatters\n\* `betterstack` - Better Stack\n\* `newrelic` - New Relic\n\* `trigger_dev` - Trigger.dev\n\* `checkly` - Checkly\n\* `roark` - Roark\n\* `monte_carlo` - Monte Carlo\n\* `bigeye` - Bigeye\n\* `aws_security_hub` - AWS Security Hub\n\* `aws_guardduty` - AWS GuardDuty\n\* `aws_inspector` - AWS Inspector\n\* `microsoft_defender_cloud_apps` - Microsoft Defender for Cloud Apps\n\* `clickup` - ClickUp\n\* `wrike` - Wrike\n\* `trello` - Trello\n\* `bugherd` - BugHerd\n\* `dynamics365` - Dynamics 365\n\* `zoho_crm` - Zoho CRM\n\* `planhat` - Planhat\n\* `trustpilot` - Trustpilot\n\* `okendo` - Okendo\n\* `sleekplan` - Sleekplan\n\* `bettermode` - Bettermode\n\* `discourse` - Discourse\n\* `mintlify` - Mintlify\n\* `langsmith` - LangSmith\n\* `sprig` - Sprig\n\* `gainsight_px` - Gainsight PX\n\* `dynatrace` - Dynatrace\n\* `statuspage` - Statuspage\n\* `cronitor` - Cronitor\n\* `instatus` - Instatus\n\* `rootly` - Rootly\n\* `zenduty` - Zenduty\n\* `splunk_observability_cloud` - Splunk Observability Cloud\n\* `uptimerobot` - UptimeRobot\n\* `rootly_alerts` - Rootly alerts\n\* `incident_io_alerts` - incident.io alerts\n\* `firehydrant_alerts` - FireHydrant alerts\n\* `grafana_irm_alert_groups` - Grafana IRM alert groups\n\* `asana` - Asana\n\* `monday` - monday.com\n\* `plane` - Plane\n\* `azure_devops` - Azure DevOps\n\* `helpscout` - Help Scout\n\* `decagon` - Decagon\n\* `vitally` - Vitally\n\* `intercom_tickets` - Intercom tickets\n\* `pylon` - Pylon\n\* `usersnap` - Usersnap\n\* `typeform` - Typeform\n\* `qualtrics` - Qualtrics\n\* `surveymonkey` - SurveyMonkey\n\* `formbricks` - Formbricks\n\* `survicate` - Survicate\n\* `surveysparrow` - SurveySparrow\n\* `lacework` - Lacework\n\* `orca_security` - Orca Security\n\* `tenable_vulnerability_management` - Tenable Vulnerability Management\n\* `google_play_console` - Google Play Console\n\* `azure_application_insights` - Azure Application Insights\n\* `appsignal` - AppSignal\n\* `cursor` - Cursor\n\* `github_dependabot` - GitHub Dependabot\n\* `github_code_scanning` - GitHub code scanning\n\* `github_secret_scanning` - GitHub secret scanning\n\* `beamer` - Beamer\n\* `beamer_nps` - Beamer NPS\n\* `chameleon` - Chameleon\n\* `etsy` - Etsy\n\* `featurebase_surveys` - Featurebase surveys\n\* `g2` - G2\n\* `gumroad` - Gumroad\n\* `trustpilot_product_reviews` - Trustpilot product reviews\n\* `uservoice_nps` - UserVoice NPS\n\* `vitally_nps` - Vitally NPS\n\* `woocommerce` - WooCommerce\n\* `yotpo` - Yotpo\n\* `airbrake` - Airbrake\n\* `amazon_cloudwatch` - Amazon CloudWatch\n\* `logicmonitor` - LogicMonitor\n\* `mux` - Mux\n\* `sonarcloud` - SonarCloud\n\* `checkmarx` - Checkmarx\n\* `veracode` - Veracode\n\* `veracode_sca` - Veracode SCA\n\* `semgrep_sca` - Semgrep Supply Chain\n\* `gitguardian` - GitGuardian\n\* `infisical` - Infisical\n\* `aws_macie` - AWS Macie\n\* `sentinelone` - SentinelOne\n\* `jfrog_xray` - JFrog Xray\n\* `dynatrace_security` - Dynatrace Application Security\n\* `app_store_connect` - App Store Connect\n\* `sentry_feedback` - Sentry user feedback'
                    )
                    .describe(
                        'Source product selected during setup.\n\n\* `session_replay` - Session replay\n\* `llm_analytics` - LLM analytics\n\* `github` - GitHub\n\* `linear` - Linear\n\* `jira` - Jira\n\* `zendesk` - Zendesk\n\* `conversations` - Conversations\n\* `error_tracking` - Error tracking\n\* `pganalyze` - pganalyze\n\* `signals_scout` - Signals scout\n\* `signals_check` - Report check\n\* `user_authored` - Team member\n\* `logs` - Logs\n\* `health_checks` - Health checks\n\* `endpoints` - Endpoints\n\* `replay_vision` - Replay Vision\n\* `analytics` - Product analytics\n\* `slack` - Slack\n\* `freshdesk` - Freshdesk\n\* `freshservice` - Freshservice\n\* `front` - Front\n\* `gorgias` - Gorgias\n\* `kustomer` - Kustomer\n\* `dixa` - Dixa\n\* `plain` - Plain\n\* `gitlab` - GitLab\n\* `gitea` - Gitea\n\* `shortcut` - Shortcut\n\* `sentry` - Sentry\n\* `rollbar` - Rollbar\n\* `bugsnag` - Bugsnag\n\* `honeybadger` - Honeybadger\n\* `raygun` - Raygun\n\* `datadog` - Datadog\n\* `snyk` - Snyk\n\* `sonarqube` - SonarQube\n\* `semgrep` - Semgrep\n\* `rapid7_insightvm` - Rapid7 InsightVM\n\* `featurebase` - Featurebase\n\* `frill` - Frill\n\* `aha` - Aha\n\* `uservoice` - UserVoice\n\* `productboard` - Productboard\n\* `canny` - Canny\n\* `asknicely` - AskNicely\n\* `retently` - Retently\n\* `appfigures` - Appfigures\n\* `appfollow` - AppFollow\n\* `judgeme_reviews` - Judge.me\n\* `intercom` - Intercom\n\* `hubspot` - HubSpot\n\* `engineering_analytics` - Engineering analytics\n\* `google_search_console` - Google Search Console\n\* `bing_webmaster_tools` - Bing Webmaster Tools\n\* `ahrefs` - Ahrefs\n\* `semrush` - Semrush\n\* `pagerduty` - PagerDuty\n\* `opsgenie` - Opsgenie\n\* `incident_io` - incident.io\n\* `firehydrant` - FireHydrant\n\* `squadcast` - Squadcast\n\* `servicenow` - ServiceNow\n\* `solarwinds_service_desk` - SolarWinds Service Desk\n\* `grafana_irm` - Grafana IRM\n\* `xmatters` - xMatters\n\* `betterstack` - Better Stack\n\* `newrelic` - New Relic\n\* `trigger_dev` - Trigger.dev\n\* `checkly` - Checkly\n\* `roark` - Roark\n\* `monte_carlo` - Monte Carlo\n\* `bigeye` - Bigeye\n\* `aws_security_hub` - AWS Security Hub\n\* `aws_guardduty` - AWS GuardDuty\n\* `aws_inspector` - AWS Inspector\n\* `microsoft_defender_cloud_apps` - Microsoft Defender for Cloud Apps\n\* `clickup` - ClickUp\n\* `wrike` - Wrike\n\* `trello` - Trello\n\* `bugherd` - BugHerd\n\* `dynamics365` - Dynamics 365\n\* `zoho_crm` - Zoho CRM\n\* `planhat` - Planhat\n\* `trustpilot` - Trustpilot\n\* `okendo` - Okendo\n\* `sleekplan` - Sleekplan\n\* `bettermode` - Bettermode\n\* `discourse` - Discourse\n\* `mintlify` - Mintlify\n\* `langsmith` - LangSmith\n\* `sprig` - Sprig\n\* `gainsight_px` - Gainsight PX\n\* `dynatrace` - Dynatrace\n\* `statuspage` - Statuspage\n\* `cronitor` - Cronitor\n\* `instatus` - Instatus\n\* `rootly` - Rootly\n\* `zenduty` - Zenduty\n\* `splunk_observability_cloud` - Splunk Observability Cloud\n\* `uptimerobot` - UptimeRobot\n\* `rootly_alerts` - Rootly alerts\n\* `incident_io_alerts` - incident.io alerts\n\* `firehydrant_alerts` - FireHydrant alerts\n\* `grafana_irm_alert_groups` - Grafana IRM alert groups\n\* `asana` - Asana\n\* `monday` - monday.com\n\* `plane` - Plane\n\* `azure_devops` - Azure DevOps\n\* `helpscout` - Help Scout\n\* `decagon` - Decagon\n\* `vitally` - Vitally\n\* `intercom_tickets` - Intercom tickets\n\* `pylon` - Pylon\n\* `usersnap` - Usersnap\n\* `typeform` - Typeform\n\* `qualtrics` - Qualtrics\n\* `surveymonkey` - SurveyMonkey\n\* `formbricks` - Formbricks\n\* `survicate` - Survicate\n\* `surveysparrow` - SurveySparrow\n\* `lacework` - Lacework\n\* `orca_security` - Orca Security\n\* `tenable_vulnerability_management` - Tenable Vulnerability Management\n\* `google_play_console` - Google Play Console\n\* `azure_application_insights` - Azure Application Insights\n\* `appsignal` - AppSignal\n\* `cursor` - Cursor\n\* `github_dependabot` - GitHub Dependabot\n\* `github_code_scanning` - GitHub code scanning\n\* `github_secret_scanning` - GitHub secret scanning\n\* `beamer` - Beamer\n\* `beamer_nps` - Beamer NPS\n\* `chameleon` - Chameleon\n\* `etsy` - Etsy\n\* `featurebase_surveys` - Featurebase surveys\n\* `g2` - G2\n\* `gumroad` - Gumroad\n\* `trustpilot_product_reviews` - Trustpilot product reviews\n\* `uservoice_nps` - UserVoice NPS\n\* `vitally_nps` - Vitally NPS\n\* `woocommerce` - WooCommerce\n\* `yotpo` - Yotpo\n\* `airbrake` - Airbrake\n\* `amazon_cloudwatch` - Amazon CloudWatch\n\* `logicmonitor` - LogicMonitor\n\* `mux` - Mux\n\* `sonarcloud` - SonarCloud\n\* `checkmarx` - Checkmarx\n\* `veracode` - Veracode\n\* `veracode_sca` - Veracode SCA\n\* `semgrep_sca` - Semgrep Supply Chain\n\* `gitguardian` - GitGuardian\n\* `infisical` - Infisical\n\* `aws_macie` - AWS Macie\n\* `sentinelone` - SentinelOne\n\* `jfrog_xray` - JFrog Xray\n\* `dynatrace_security` - Dynatrace Application Security\n\* `app_store_connect` - App Store Connect\n\* `sentry_feedback` - Sentry user feedback'
                    ),
                source_type: zod
                    .enum([
                        'session_analysis_cluster',
                        'evaluation_report',
                        'issue',
                        'ticket',
                        'issue_created',
                        'issue_reopened',
                        'issue_spiking',
                        'cross_source_issue',
                        'alert_state_change',
                        'health_issue',
                        'endpoint_execution_failed',
                        'endpoint_breakdown_limit_exceeded',
                        'scanner_finding',
                        'anomaly_investigation',
                        'feedback',
                        'review',
                        'ci_flaky_check',
                        'ci_broken_default_branch',
                        'ci_duration_regression',
                        'search_opportunity',
                        'incident',
                    ])
                    .describe(
                        '\* `session_analysis_cluster` - Session analysis cluster\n\* `evaluation_report` - Evaluation report\n\* `issue` - Issue\n\* `ticket` - Ticket\n\* `issue_created` - Issue created\n\* `issue_reopened` - Issue reopened\n\* `issue_spiking` - Issue spiking\n\* `cross_source_issue` - Cross source issue\n\* `alert_state_change` - Alert state change\n\* `health_issue` - Health issue\n\* `endpoint_execution_failed` - Endpoint execution failed\n\* `endpoint_breakdown_limit_exceeded` - Endpoint breakdown limit exceeded\n\* `scanner_finding` - Scanner finding\n\* `anomaly_investigation` - Anomaly investigation\n\* `feedback` - Feedback\n\* `review` - Review\n\* `ci_flaky_check` - CI flaky check\n\* `ci_broken_default_branch` - CI broken default branch\n\* `ci_duration_regression` - CI duration regression\n\* `search_opportunity` - Search opportunity\n\* `incident` - Incident'
                    )
                    .describe(
                        'Signal type selected during setup.\n\n\* `session_analysis_cluster` - Session analysis cluster\n\* `evaluation_report` - Evaluation report\n\* `issue` - Issue\n\* `ticket` - Ticket\n\* `issue_created` - Issue created\n\* `issue_reopened` - Issue reopened\n\* `issue_spiking` - Issue spiking\n\* `cross_source_issue` - Cross source issue\n\* `alert_state_change` - Alert state change\n\* `health_issue` - Health issue\n\* `endpoint_execution_failed` - Endpoint execution failed\n\* `endpoint_breakdown_limit_exceeded` - Endpoint breakdown limit exceeded\n\* `scanner_finding` - Scanner finding\n\* `anomaly_investigation` - Anomaly investigation\n\* `feedback` - Feedback\n\* `review` - Review\n\* `ci_flaky_check` - CI flaky check\n\* `ci_broken_default_branch` - CI broken default branch\n\* `ci_duration_regression` - CI duration regression\n\* `search_opportunity` - Search opportunity\n\* `incident` - Incident'
                    ),
                enabled: zod.boolean().describe('Whether this source should be enabled at activation.'),
            })
        )
        .describe('Staged signal source choices.'),
    scanner_ids: zod
        .array(zod.uuid())
        .max(signalsOnboardingCompleteCreateBodyScannerIdsMax)
        .describe('Existing enabled scanners selected to emit signals.'),
    suggestions: zod
        .array(
            zod.object({
                id: zod.string().describe('Stable id of this suggestion within the batch; use it to dismiss.'),
                kind: zod
                    .enum(['canonical', 'custom'])
                    .describe('\* `canonical` - canonical\n\* `custom` - custom')
                    .describe(
                        '`canonical`: enable a PostHog-authored scout that exists but is off. `custom`: create a drafted scout.\n\n\* `canonical` - canonical\n\* `custom` - custom'
                    ),
                skill_name: zod
                    .string()
                    .describe(
                        "The scout's `signals-scout-\*` skill name (existing for canonical, proposed for custom)."
                    ),
                title: zod.string().describe('Short sentence-case title: what the scout watches.'),
                why_here: zod.string().describe('Project-specific evidence for this suggestion, in prose.'),
                description: zod
                    .string()
                    .describe('Custom only: the one-line description the scout would be created with.'),
                draft_body: zod
                    .string()
                    .describe('Custom only: the complete skill body the scout would be created with.'),
                proposed_config: zod
                    .object({
                        run_cron_schedule: zod
                            .string()
                            .nullish()
                            .describe(
                                'Suggested five-field cron schedule in the project timezone, or null for an interval.'
                            ),
                        run_interval_minutes: zod
                            .number()
                            .nullish()
                            .describe(
                                'Suggested minutes between runs when no cron is given; null means the daily default.'
                            ),
                        emit: zod
                            .boolean()
                            .describe('Whether the suggested scout should write to the inbox (false = dry run).'),
                    })
                    .describe('Suggested schedule and emit posture.'),
                gap: zod.boolean().describe('True when nothing in the current fleet covers this.'),
                confidence: zod
                    .enum(['high', 'medium', 'low'])
                    .describe('\* `high` - high\n\* `medium` - medium\n\* `low` - low')
                    .describe("The producer's confidence.\n\n\* `low` - low\n\* `medium` - medium\n\* `high` - high"),
            })
        )
        .describe('Selected scout suggestion drafts.'),
    activation_scouts: zod
        .array(zod.string().max(signalsOnboardingCompleteCreateBodyActivationScoutsItemMax))
        .max(signalsOnboardingCompleteCreateBodyActivationScoutsMax)
        .optional()
        .describe('Scouts enabled by an unfinished activation, retained to undo later deselections.'),
    automatic_implementation: zod.boolean().describe('Opt in to automatically creating pull requests.'),
    implementation_priority: zod
        .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
        .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4')
        .describe(
            'Lowest priority to implement automatically; P1 includes P0 and P1.\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'
        ),
})

export const SignalsOnboardingExposeCreateBody = /* @__PURE__ */ zod.object({
    onboarding_origin: zod
        .enum(['app', 'agent'])
        .describe('\* `app` - App\n\* `agent` - Agent')
        .optional()
        .describe('Where setup started: the app or a link from an agent.\n\n\* `app` - App\n\* `agent` - Agent'),
})

/**
 * View and control signal processing pipeline state for a team.
 */
export const SignalsProcessingPauseUpdateBody = /* @__PURE__ */ zod.object({
    timestamp: zod.iso
        .datetime({ offset: true })
        .describe('Pause the grouping pipeline until this timestamp (ISO 8601).'),
})

/**
 * File a complete inbox report yourself, with the same validation and safety judge a scout report passes. The report surfaces at the status `actionability` implies, or is suppressed. It never starts an implementation run or opens a pull request on its own, now or after a later edit: start one from the report's actions. Safe to retry: a resend returns the first report with `idempotent_replay` true. Each person can file a limited number of reports per project per day.
 * @summary File an inbox report
 */
export const signalsReportsCreateBodyTitleMax = 300

export const signalsReportsCreateBodyEvidenceItemDescriptionMax = 4000

export const signalsReportsCreateBodyAlreadyAddressedDefault = false
export const signalsReportsCreateBodySuggestedReviewersItemGithubLoginMax = 200

export const signalsReportsCreateBodySuggestedReviewersItemReasonMax = 500

export const signalsReportsCreateBodySuggestedReviewersMax = 10

export const signalsReportsCreateBodyChartsItemChartIdMax = 100

export const signalsReportsCreateBodyChartsItemTitleMax = 200

export const signalsReportsCreateBodyChartsItemCaptionMax = 500

export const signalsReportsCreateBodyChartsMax = 20

export const signalsReportsCreateBodyMetricsItemMetricIdMax = 100

export const signalsReportsCreateBodyMetricsItemTitleMax = 200

export const signalsReportsCreateBodyMetricsItemRoleDefault = `supporting`
export const signalsReportsCreateBodyMetricsItemSeriesMax = 14

export const signalsReportsCreateBodyMetricsItemValueFormatDefault = `number`
export const signalsReportsCreateBodyMetricsItemUnitMax = 40

export const signalsReportsCreateBodyMetricsItemCaptionMax = 500

export const signalsReportsCreateBodyMetricsItemComparisonOneLabelMax = 40

export const signalsReportsCreateBodyMetricsMax = 6

export const signalsReportsCreateBodySuggestedPromptsItemMax = 2000

export const signalsReportsCreateBodySuggestedPromptsMax = 10

export const signalsReportsCreateBodyLinksItemReasonMax = 500

export const signalsReportsCreateBodyLinksMax = 10

export const signalsReportsCreateBodySourceIssuesItemUrlMax = 500

export const signalsReportsCreateBodySourceIssuesMax = 5

export const signalsReportsCreateBodyTagsMax = 10

export const signalsReportsCreateBodyIdempotencyKeyMax = 200

export const SignalsReportsCreateBody = /* @__PURE__ */ zod
    .object({
        title: zod
            .string()
            .max(signalsReportsCreateBodyTitleMax)
            .describe(
                'One-line report title the inbox shows. Conventional-commit style (`type(scope): description`, e.g. `fix(insights): missing series color`) renders with type\/scope styling.'
            ),
        summary: zod
            .string()
            .describe(
                'The report body the inbox shows. Markdown is supported (headings, lists, code, links; images are not rendered). Lead with one plain declarative sentence — the inbox card uses your first line verbatim as the headline (~140 chars, emphasis stripped), then renders the full markdown in the detail view. A heading, or a bold label on a line of its own with a blank line above it, marks a section that a threaded Slack delivery splits into its own reply.'
            ),
        evidence: zod
            .array(
                zod
                    .object({
                        description: zod
                            .string()
                            .max(signalsReportsCreateBodyEvidenceItemDescriptionMax)
                            .describe(
                                'Prose for this observation. Embedded and rendered to the safety\/research surfaces.'
                            ),
                        source_id: zod
                            .string()
                            .describe(
                                'Stable id for this observation within the report (lets a later edit address it).'
                            ),
                    })
                    .describe('One observation backing an authored report — becomes a bound signal row on the report.')
            )
            .min(1)
            .describe('The observations backing the report — each becomes a bound signal. At least one.'),
        actionability_explanation: zod
            .string()
            .describe('2-3 sentence evidence-grounded justification for the actionability call below.'),
        actionability: zod
            .enum(['immediately_actionable', 'requires_human_input', 'not_actionable'])
            .describe(
                '\* `immediately_actionable` - immediately_actionable\n\* `requires_human_input` - requires_human_input\n\* `not_actionable` - not_actionable'
            )
            .describe(
                "The scout's actionability call: `immediately_actionable` -> the report surfaces READY; `requires_human_input` -> PENDING_INPUT; `not_actionable` -> suppressed. A safety-judge failure suppresses the report regardless. A root cause you have not found is not human input: a report that names the evidence, the code surface, or a reproducible failure path is `immediately_actionable`, because investigating it is the action. Reserve `requires_human_input` for a report blocked on a decision only a person can make.\n\n\* `immediately_actionable` - immediately_actionable\n\* `requires_human_input` - requires_human_input\n\* `not_actionable` - not_actionable"
            ),
        already_addressed: zod
            .boolean()
            .default(signalsReportsCreateBodyAlreadyAddressedDefault)
            .describe(
                'Whether the issue is already being handled — fixed in recent changes, or with a fix in flight (an open PR, a recently active branch, an assigned \/ in-progress issue or agent task). Gates autostart of a scout report, so a wrong `false` opens a duplicate PR. Tracked separately.'
            ),
        repository: zod
            .string()
            .nullish()
            .describe(
                "Optional repo for opening a draft PR, by autostart of a scout report or by a person from the inbox. Pass `owner\/repo` whenever you can say where a fix would land. Nothing selects a repository for you: omit the field when you can't tell, and the report records no repository unless its text links exactly one connected repo, so it cannot autostart a draft PR. Keep the `NO_REPO` sentinel for the rare report where nothing under version control could change, since a skill body, a config file, or a doc still lives in a repo."
            ),
        priority: zod
            .union([
                zod
                    .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
                    .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'),
                zod.null(),
            ])
            .optional()
            .describe(
                'Optional priority (`P0`-`P4`). Required for autostart; pair with `priority_explanation`.\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'
            ),
        priority_explanation: zod
            .string()
            .nullish()
            .describe('2-3 sentence justification for `priority`. Required when `priority` is set.'),
        suggested_reviewers: zod
            .array(
                zod
                    .object({
                        github_login: zod
                            .string()
                            .max(signalsReportsCreateBodySuggestedReviewersItemGithubLoginMax)
                            .optional()
                            .describe(
                                'GitHub login (case-insensitive, stored lowercased) — e.g. `octocat`, no `@`, no display name. Resolve one via `scout-members-list` (each member row carries a resolved `github_login`) or git history when you only have a name.'
                            ),
                        user_uuid: zod
                            .uuid()
                            .optional()
                            .describe(
                                "PostHog user UUID (e.g. from `scout-members-list`, or an entity's `created_by`). Use this when you know the PostHog user, whether or not they have a GitHub handle — every member is routable this way. Must be a concrete UUID; the `@me` alias is not valid here."
                            ),
                        reason: zod
                            .string()
                            .max(signalsReportsCreateBodySuggestedReviewersItemReasonMax)
                            .nullish()
                            .describe(
                                "One sentence of evidence for WHY this person: what ties them to the affected surface (e.g. 'authored 4 of the last 10 commits touching products\/tracing\/mcp\/', 'human correction routed the prior tracing report to them'). Persisted on the report so the routing is auditable — always set it when you can name the evidence; 'precedent' alone is weak, prefer code-derived ownership."
                            ),
                    })
                    .describe(
                        "One suggested reviewer — identified by `github_login`, `user_uuid`, or both.\n\nA reviewer is a PostHog user, so a `user_uuid` only has to name an org member of this team: a\nmember with no linked GitHub account routes the report like anyone else. A `user_uuid` that\nisn't an org member of this team is rejected — so a reviewer is never silently dropped."
                    )
            )
            .max(signalsReportsCreateBodySuggestedReviewersMax)
            .optional()
            .describe(
                "Optional reviewers to route the report to (each a `github_login` and\/or `user_uuid`). This is the primary way a report reaches a human — the inbox floats a reviewer's own reports to the top of their inbox even when no PR is involved — so set it whenever you can name a plausible owner. On a scout report it also gates autostart: a PR opens only if at least one reviewer clears their autonomy threshold. A report a person files never autostarts."
            ),
        charts: zod
            .array(
                zod
                    .object({
                        chart_id: zod
                            .string()
                            .max(signalsReportsCreateBodyChartsItemChartIdMax)
                            .describe(
                                "Stable slug for this chart within the report (lowercase letters, numbers, underscores, hyphens; must start with a letter or number). Reference it from `summary` as a markdown link with a `chart:` target — `[Daily signups](chart:signups-drop)` — to place the chart at that point in the body. A chart you don't reference still renders, below the summary."
                            ),
                        title: zod
                            .string()
                            .max(signalsReportsCreateBodyChartsItemTitleMax)
                            .describe('Short heading shown above the chart.'),
                        query: zod
                            .unknown()
                            .describe(
                                'The query node to render. `kind` must be `InsightVizNode` (an ad-hoc product analytics chart), `DataVisualizationNode` (a SQL series — a `HogQLQuery` source plus a `display`), or `SavedInsightNode` (an existing insight by `shortId`). Pin the window to absolute dates where the node supports it, so the reader sees the data you wrote about rather than whatever a relative range resolves to when they open the report.'
                            ),
                        caption: zod
                            .string()
                            .max(signalsReportsCreateBodyChartsItemCaptionMax)
                            .nullish()
                            .describe('Optional one-line note on what to look at in the chart.'),
                        size: zod
                            .union([
                                zod
                                    .enum(['small', 'medium', 'large'])
                                    .describe('\* `small` - small\n\* `medium` - medium\n\* `large` - large'),
                                zod.null(),
                            ])
                            .optional()
                            .describe(
                                'How much height the chart gets: `small` for a single number or a short series, `medium` for an ordinary graph, `large` when there are rows or a grid to read (retention, paths, a wide breakdown). Leave it out unless the default looks wrong — the inbox sizes a chart from its query, and two charts referenced from the same paragraph sit side by side.\n\n\* `small` - small\n\* `medium` - medium\n\* `large` - large'
                            ),
                    })
                    .describe(
                        'One chart attached to a report — rendered in the inbox and referenceable from the summary.'
                    )
            )
            .max(signalsReportsCreateBodyChartsMax)
            .optional()
            .describe(
                'Optional charts to attach to the report — the inbox renders them inline, so a metric move is something the reader sees rather than a number they take on trust. Attach one whenever the finding rests on a trend, a spike, or a comparison you already queried. Reference a chart from `summary` as `[label](chart:<chart_id>)` to place it in the body; an unreferenced chart renders below the summary.'
            ),
        metrics: zod
            .array(
                zod
                    .object({
                        metric_id: zod
                            .string()
                            .max(signalsReportsCreateBodyMetricsItemMetricIdMax)
                            .describe(
                                'Stable slug for this metric within the report: lowercase letters, numbers, underscores, and hyphens, starting with a letter or number.'
                            ),
                        title: zod
                            .string()
                            .max(signalsReportsCreateBodyMetricsItemTitleMax)
                            .describe('Short human-readable label for the measurement.'),
                        kind: zod
                            .enum([
                                'affected_users',
                                'affected_sessions',
                                'occurrences',
                                'conversion_rate',
                                'error_rate',
                                'duration',
                                'revenue',
                                'custom',
                            ])
                            .describe(
                                '\* `affected_users` - affected_users\n\* `affected_sessions` - affected_sessions\n\* `occurrences` - occurrences\n\* `conversion_rate` - conversion_rate\n\* `error_rate` - error_rate\n\* `duration` - duration\n\* `revenue` - revenue\n\* `custom` - custom'
                            )
                            .describe(
                                'What the value measures, independent of how it is formatted or drawn.\n\n\* `affected_users` - affected_users\n\* `affected_sessions` - affected_sessions\n\* `occurrences` - occurrences\n\* `conversion_rate` - conversion_rate\n\* `error_rate` - error_rate\n\* `duration` - duration\n\* `revenue` - revenue\n\* `custom` - custom'
                            ),
                        role: zod
                            .enum(['primary', 'supporting'])
                            .describe('\* `primary` - primary\n\* `supporting` - supporting')
                            .default(signalsReportsCreateBodyMetricsItemRoleDefault)
                            .describe(
                                "`primary` for the report's key observation, otherwise `supporting`.\n\n\* `primary` - primary\n\* `supporting` - supporting"
                            ),
                        value: zod
                            .number()
                            .nullish()
                            .describe(
                                'Latest saved snapshot, initially observed during authoring and replaced when a person opens the inbox or the report. Null means no snapshot is available to this viewer; it never means zero. The required live query remains the source of truth.'
                            ),
                        value_at: zod.iso
                            .datetime({ offset: true })
                            .nullish()
                            .describe('When the visible snapshot value was measured; null when value is null.'),
                        series: zod
                            .array(zod.number())
                            .max(signalsReportsCreateBodyMetricsItemSeriesMax)
                            .nullish()
                            .describe(
                                'Trailing per-bucket values of the live query, oldest first, saved with the value snapshot so a list row can draw the trend without running the query; at most 14 points. Null when no snapshot series is available to this viewer.'
                            ),
                        value_format: zod
                            .enum(['number', 'count', 'percentage', 'percentage_scaled', 'duration', 'currency'])
                            .describe(
                                '\* `number` - number\n\* `count` - count\n\* `percentage` - percentage\n\* `percentage_scaled` - percentage_scaled\n\* `duration` - duration\n\* `currency` - currency'
                            )
                            .default(signalsReportsCreateBodyMetricsItemValueFormatDefault)
                            .describe(
                                'How to format the numeric value; semantic meaning remains in kind. `percentage` uses percentage points, so 34 renders as 34%; `percentage_scaled` uses a 0–1 ratio, so 0.34 renders as 34%. Sessions and occurrences use count; duration uses duration with an ms\/s unit; revenue uses currency with an ISO currency unit.\n\n\* `number` - number\n\* `count` - count\n\* `percentage` - percentage\n\* `percentage_scaled` - percentage_scaled\n\* `duration` - duration\n\* `currency` - currency'
                            ),
                        unit: zod
                            .string()
                            .max(signalsReportsCreateBodyMetricsItemUnitMax)
                            .nullish()
                            .describe('Optional short suffix or currency code, such as `users`, `ms`, or `USD`.'),
                        query: zod
                            .unknown()
                            .describe(
                                'Required when authoring: a live InsightVizNode wrapping one bounded TrendsQuery. Consumers derive a BoldNumber execution for the whole-window aggregate and an ActionsBar execution for longitudinal buckets. The query must produce exactly one output series and no more than 1000 estimated longitudinal points; one formula may combine up to ten event or action source series. An affected_users metric uses exactly one source with `math: dau`; never sum its per-bucket unique-user values. A response omits this on list or redacts it to null on detail when the viewer lacks access to the definition.'
                            ),
                        caption: zod
                            .string()
                            .max(signalsReportsCreateBodyMetricsItemCaptionMax)
                            .nullish()
                            .describe(
                                'Optional context the tile cannot show, such as a filter that narrows the count or a caveat on the data. Omit it rather than restate the title, unit, or window.'
                            ),
                        comparison: zod
                            .union([
                                zod.object({
                                    value: zod
                                        .number()
                                        .describe('Baseline or previous value, formatted like the current value.'),
                                    label: zod
                                        .string()
                                        .max(signalsReportsCreateBodyMetricsItemComparisonOneLabelMax)
                                        .describe('Short context for the comparison, such as `Previous period`.'),
                                }),
                                zod.null(),
                            ])
                            .optional()
                            .describe('Legacy optional comparison. New report metrics must omit it.'),
                    })
                    .describe('Authoring shape: unlike a read response, the live query cannot be absent or redacted.')
            )
            .max(signalsReportsCreateBodyMetricsMax)
            .optional()
            .describe(
                'Optional typed impact measurements, at most 6. Mark one metric `primary` for the key observation and the rest `supporting`, for users, sessions, occurrences, conversion, latency, or revenue. Every metric needs a live `query`: an InsightVizNode wrapping one bounded TrendsQuery built only from EventsNode or ActionsNode sources, with at most 1000 estimated longitudinal points. An affected-users metric counts distinct people through one series with `math: dau`; never sum its buckets. A `value`\/`value_at` snapshot is only an optional cached fallback, and a metric without a query is invalid.'
            ),
        suggested_prompts: zod
            .array(zod.string().max(signalsReportsCreateBodySuggestedPromptsItemMax))
            .max(signalsReportsCreateBodySuggestedPromptsMax)
            .optional()
            .describe(
                "Optional follow-up prompts to offer above the report's `Ask AI` box: questions to ask, or next-step actions to request (e.g. carrying out the report's recommendation). The reader clicks one to fill the box with it, then sends or edits it. Write the prompts your own research left open, phrased as the reader would send them. The report stores at most 3 unique prompts of up to 200 characters each. A prompt past those bounds is left out, not cut, and the rest of the report is stored. `quality_hints` says which bound left a prompt out."
            ),
        links: zod
            .array(
                zod
                    .object({
                        kind: zod
                            .enum(['depends_on', 'part_of', 'follow_up_of', 'duplicate_of', 'recurrence_of'])
                            .describe(
                                '\* `depends_on` - Depends on\n\* `part_of` - Part of\n\* `follow_up_of` - Follow-up of\n\* `duplicate_of` - Duplicate of\n\* `recurrence_of` - Recurrence of'
                            )
                            .describe(
                                "How this report relates to `report_id`. `depends_on` for work that cannot land until the other report's fix does, `part_of` for one piece of a larger report, `follow_up_of` for work the other report left behind, `duplicate_of` for the same problem filed twice, and `recurrence_of` for a problem a resolved report already covered.\n\n\* `depends_on` - Depends on\n\* `part_of` - Part of\n\* `follow_up_of` - Follow-up of\n\* `duplicate_of` - Duplicate of\n\* `recurrence_of` - Recurrence of"
                            ),
                        report_id: zod
                            .string()
                            .describe('Id of the report to link to. Must be another report in this project.'),
                        reason: zod
                            .string()
                            .max(signalsReportsCreateBodyLinksItemReasonMax)
                            .optional()
                            .describe('Optional one-line note on why the reports are linked this way.'),
                    })
                    .describe('One typed, directed link to write on the report being emitted or edited.')
            )
            .max(signalsReportsCreateBodyLinksMax)
            .optional()
            .describe(
                'Typed, directed links from the new report to reports that already exist. Send them here, not in a later `edit-report` call, because autostart reads them when the report is created: a `duplicate_of` link to a report that already has a pull request, or a `depends_on` link to a report with no pull request yet, stops a second draft PR. Only the new report gets a row, so link from the side the sentence starts at. Links of the same kind must stay acyclic and every report must be in this project.'
            ),
        source_issues: zod
            .array(
                zod
                    .object({
                        url: zod
                            .string()
                            .max(signalsReportsCreateBodySourceIssuesItemUrlMax)
                            .describe(
                                "The issue's URL, `https:\/\/github.com\/<owner>\/<repo>\/issues\/<number>`. Only GitHub issues are accepted today. Pull request URLs are rejected."
                            ),
                    })
                    .describe('One external issue the report is about.')
            )
            .max(signalsReportsCreateBodySourceIssuesMax)
            .optional()
            .describe(
                'The GitHub issues this report is about, when the finding came from an issue tracker. Pass the issue whenever the report is about one, so the report links back to it: a GitHub issue signal for the same issue then joins this report instead of opening a second one. When the project turned on GitHub issue comments, the issue gets one comment that links the report once its GitHub source ingests the issue. At most 5 per call.'
            ),
        tags: zod
            .array(zod.string())
            .max(signalsReportsCreateBodyTagsMax)
            .optional()
            .describe(
                'Optional slug tags that group the report with related ones, at most 10. Write lowercase kebab-case slugs that name the category of the report (`cost-spike`, `tracking-gap`), not the specific entity. Reuse a slug the project already uses before you coin a new one. Near-miss formats are normalized to slugs, and a tag that is empty or longer than 50 characters after normalization is rejected.'
            ),
        idempotency_key: zod
            .string()
            .max(signalsReportsCreateBodyIdempotencyKeyMax)
            .nullish()
            .describe(
                "Optional name for this emission, unique within a scout's run or within a person's own reports. Reuse it verbatim to retry a call whose outcome you don't know (a timeout, a dropped connection): the retry returns the report the first call authored, with `idempotent_replay` true, instead of a second report. Omit it and the report's own content is the key, which covers a retry of the identical call — pass one when a retry might reword the report."
            ),
    })
    .describe(
        'Request body for the scout `emit-report` action and the inbox report `create` action. A scout run is\ntaken from the URL path; a person is the authenticated caller.'
    )

/**
 * Edit the human-facing title and/or summary (description) of a signal report, addressed by id. Both fields are optional — supply only the ones you want to change; at least one is required. Every other report field (status, weights, judgments) is managed by the signals pipeline and cannot be set here. Returns the full updated report.
 * @summary Edit a report's title or summary
 */
export const signalsReportsPartialUpdateBodyTitleMax = 300

export const signalsReportsPartialUpdateBodySummaryMax = 10000

export const SignalsReportsPartialUpdateBody = /* @__PURE__ */ zod
    .object({
        title: zod
            .string()
            .min(1)
            .max(signalsReportsPartialUpdateBodyTitleMax)
            .optional()
            .describe('New human-facing title for the report. Omit to leave the title unchanged.'),
        summary: zod
            .string()
            .min(1)
            .max(signalsReportsPartialUpdateBodySummaryMax)
            .optional()
            .describe(
                "New summary (the report's description) explaining what the report is about. Omit to leave the summary unchanged."
            ),
    })
    .describe(
        'Editable human-facing fields on a signal report (PATCH).\n\nBoth fields are optional so a caller can change either independently, but at least one\nmust be supplied. Every other report field — status, weights, judgments — is owned by the\nsignals pipeline and is deliberately not writable here.'
    )

/**
 * Set whether the report can be acted on now, and whether its issue is already addressed. Appends an attributed actionability_judgment artefact, so the work log keeps the previous judgment, and later agent runs keep the person's values. A new actionability moves a Ready or Needs input report: `requires_human_input` to Needs input, `immediately_actionable` or `not_actionable` to Ready. A report in any other status keeps it. The change does not start an implementation. Setting the current values again changes nothing.
 * @summary Change a report's actionability or already addressed
 */
export const SignalsReportsActionabilityUpdateBody = /* @__PURE__ */ zod.object({
    actionability: zod
        .string()
        .optional()
        .describe(
            '`immediately_actionable`, `requires_human_input`, or `not_actionable`. Omit to keep the current value. Required when the report has no actionability yet.'
        ),
    already_addressed: zod
        .boolean()
        .optional()
        .describe(
            'Whether the issue is already fixed, or has a fix in flight that someone else is working on. Omit to keep the current value.'
        ),
})

/**
 * Create a task linked to the report and start its first run in the background, with the instructions the inbox uses for the same action. `ask` sends your own message with the framing of the inbox's Ask AI. `implement` starts the run the inbox's Implement button starts: it claims the report, and the pull request it opens is attached to the report. The run shows in the report's runs and counts toward the report's task limit. Nobody can answer questions in a background run, so the agent writes a note to the report's work log when it needs a decision. A task sandbox cannot start an action, except a scout run that a person granted the action in the scout's settings.
 * @summary Start a report action as a background agent run
 */
export const signalsReportsActionsRunCreateBodySuggestedPromptIndexMin = 0

export const signalsReportsActionsRunCreateBodyMessageMax = 2000

export const signalsReportsActionsRunCreateBodyRepositoryMax = 140

export const SignalsReportsActionsRunCreateBody = /* @__PURE__ */ zod.object({
    action: zod
        .enum(['get_it_merged', 'make_it_green', 'resolve_conflicts', 'implement', 'suggested_prompt', 'ask'])
        .describe(
            '\* `get_it_merged` - Get it merged\n\* `make_it_green` - Make it green\n\* `resolve_conflicts` - Resolve conflicts\n\* `implement` - Implement\n\* `suggested_prompt` - Suggested prompt\n\* `ask` - Ask'
        )
        .describe(
            'The action to run. Use a value from the actions list, or `ask` to send your own `message`.\n\n\* `get_it_merged` - Get it merged\n\* `make_it_green` - Make it green\n\* `resolve_conflicts` - Resolve conflicts\n\* `implement` - Implement\n\* `suggested_prompt` - Suggested prompt\n\* `ask` - Ask'
        ),
    suggested_prompt_index: zod
        .number()
        .min(signalsReportsActionsRunCreateBodySuggestedPromptIndexMin)
        .optional()
        .describe('Required for `suggested_prompt`: the `suggested_prompt_index` from the actions list.'),
    message: zod
        .string()
        .max(signalsReportsActionsRunCreateBodyMessageMax)
        .optional()
        .describe(
            "Your own request for the run. Required for `ask`, where it is the question or the work you want done on the report. Optional for `get_it_merged`, `make_it_green`, and `resolve_conflicts`, where it replaces the action's fixed request and keeps its instructions and gates: pass it when you know something the report does not, such as a merge order, a failure that is already on the base branch, or an expected conflict. Optional for `implement`, where it is added to the prompt as extra instructions. Not accepted for `suggested_prompt`."
        ),
    repository: zod
        .string()
        .min(1)
        .max(signalsReportsActionsRunCreateBodyRepositoryMax)
        .optional()
        .describe(
            "Only for `implement`: the repository to implement in, in 'owner\/repo' format (case-insensitive). It must be connected to the project, and it becomes the report's repo selection. Omit it to use the report's own repository. A report whose repository cannot be resolved returns `report_implementation_repository_unresolved`."
        ),
})

/**
 * Start or update work for the current user, internal task, or external agent. Supply claim_id to resume, pull_requests to add PRs, takeover=true to explicitly take ownership, or release=true to end ownership while preserving work history and PR links. Adding PRs needs task:write as well as inbox:write.
 * @summary Claim or release a signal report
 */
export const signalsReportsClaimBodyPullRequestsItemMax = 2048

export const signalsReportsClaimBodyPullRequestsMax = 50

export const signalsReportsClaimBodyTakeoverDefault = false
export const signalsReportsClaimBodyReleaseDefault = false

export const SignalsReportsClaimBody = /* @__PURE__ */ zod.object({
    claim_id: zod.uuid().optional().describe('Active claim ID returned by an earlier call. Stale claims are rejected.'),
    pull_requests: zod
        .array(zod.url().max(signalsReportsClaimBodyPullRequestsItemMax))
        .max(signalsReportsClaimBodyPullRequestsMax)
        .optional()
        .describe("GitHub PR URLs to add to this report's work. Additive and deduplicated; may span repositories."),
    takeover: zod
        .boolean()
        .default(signalsReportsClaimBodyTakeoverDefault)
        .describe("Explicitly end another actor's claim and take ownership."),
    takeover_claim_id: zod
        .uuid()
        .optional()
        .describe(
            'With takeover, the claim the caller expects to replace. The takeover is rejected when a different claim is active, so a takeover based on a stale read cannot replace a newer claim. Required to take over a claim that another person holds, directly or through their agent. That person is notified.'
        ),
    pr_url: zod
        .url()
        .optional()
        .describe('Compatibility alias for adding one PR. Prefer pull_requests for new callers.'),
    release: zod
        .boolean()
        .default(signalsReportsClaimBodyReleaseDefault)
        .describe('Release ownership while preserving any attached pull request.'),
})

/**
 * Record the thumbs rating at the end of a report, with an optional note. For browser-session requests the rating is persisted as a per-person report action, which counts as consumption evidence for the scout that authored the report (scouts whose output nobody consumes are eventually paused); requests authenticated any other way record no action. When a note is present and the report was authored by a scout, the note is also forwarded to that scout as a steering note it reads on its next run; for any other report there is nothing to steer. The report's state is never changed.
 * @summary Leave feedback on a report
 */
export const signalsReportsFeedbackCreateBodyNoteDefault = ``
export const signalsReportsFeedbackCreateBodyNoteMax = 4000

export const SignalsReportsFeedbackCreateBody = /* @__PURE__ */ zod.object({
    sentiment: zod
        .union([
            zod.enum(['positive', 'negative']).describe('\* `positive` - positive\n\* `negative` - negative'),
            zod.null(),
        ])
        .describe(
            "The report rating: 'positive' (thumbs up), 'negative' (thumbs down), or null to clear it.\n\n\* `positive` - positive\n\* `negative` - negative"
        ),
    note: zod
        .string()
        .max(signalsReportsFeedbackCreateBodyNoteMax)
        .default(signalsReportsFeedbackCreateBodyNoteDefault)
        .describe(
            'Free-form note explaining the rating. Capped at 4000 characters. Optional — a bare thumb carries none. When present and the report was authored by a scout, the note is forwarded to that scout as a steering note.'
        ),
})

/**
 * Fold one or more duplicate reports into this report, which survives. The sources' signals, work-log artefacts, pull requests, task runs and checks move onto the survivor, the survivor's signal counters take on theirs, and each source is archived with a 'duplicate of' link back to the survivor. A source's open pull request stays open, because the survivor holds it after the move. Pick the survivor deliberately: prefer the older report, and prefer the one with an open implementation PR or an active claim. Any active claim on a source is released, so re-claim the survivor if you were working on one. Titles and summaries are not combined, so edit it afterwards if it needs a rewrite. A merged report keeps its URL but cannot be restored, because its signals now belong to the survivor.
 * @summary Merge duplicate reports into this one
 */
export const signalsReportsMergeCreateBodySourceReportIdsMax = 10

export const signalsReportsMergeCreateBodyReasonMax = 500

export const SignalsReportsMergeCreateBody = /* @__PURE__ */ zod.object({
    source_report_ids: zod
        .array(zod.uuid())
        .min(1)
        .max(signalsReportsMergeCreateBodySourceReportIdsMax)
        .describe(
            "Ids of the duplicate reports to fold into this one (1–10). Each must be a live report in this project: a resolved, archived or deleted report is rejected with 409, as is the survivor's own id. Duplicates in the list are de-duplicated. The whole merge applies or none of it does."
        ),
    reason: zod
        .string()
        .max(signalsReportsMergeCreateBodyReasonMax)
        .optional()
        .describe(
            "Optional one-line explanation of why these reports are the same issue. Recorded on each source's 'duplicate of' link and on the note left on the survivor. Capped at 500 characters."
        ),
})

/**
 * Link an existing report to this report as a plan step, with `part_of`. A report becomes a plan when it gets its first step. The step goes last in plan order. When the step is already resolved or archived and every other step is too, the plan closes the same way a plan closes when its last step does.
 * @summary Add a step to this plan
 */
export const signalsReportsPlanStepsCreateBodyDependsOnMax = 10

export const signalsReportsPlanStepsCreateBodyReasonMax = 500

export const SignalsReportsPlanStepsCreateBody = /* @__PURE__ */ zod.object({
    report_id: zod
        .uuid()
        .describe(
            'Id of the report to add as a step of this plan. It must be a live report in this project that is not already a step of a plan. The report itself is unchanged.'
        ),
    depends_on: zod
        .array(zod.uuid())
        .max(signalsReportsPlanStepsCreateBodyDependsOnMax)
        .optional()
        .describe(
            'Ids of steps already in this plan that the new step builds on. Omit when it builds on none. At most 10.'
        ),
    reason: zod
        .string()
        .max(signalsReportsPlanStepsCreateBodyReasonMax)
        .optional()
        .describe(
            'Optional one-line note on why. Recorded on the links this call writes, or on the work-log note it leaves. Capped at 500 characters.'
        ),
})

/**
 * Replace the step's `depends_on` links to the other steps of this plan with the given set. The step's links to reports outside the plan are unchanged. A note on the step records removed links.
 * @summary Replace what a plan step builds on
 */
export const signalsReportsPlanStepsDependsOnUpdateBodyDependsOnMax = 10

export const signalsReportsPlanStepsDependsOnUpdateBodyReasonMax = 500

export const SignalsReportsPlanStepsDependsOnUpdateBody = /* @__PURE__ */ zod.object({
    depends_on: zod
        .array(zod.uuid())
        .max(signalsReportsPlanStepsDependsOnUpdateBodyDependsOnMax)
        .describe(
            'Ids of the other steps of this plan that this step builds on, replacing the current set. Pass an empty list for a step that builds on none. At most 10.'
        ),
    reason: zod
        .string()
        .max(signalsReportsPlanStepsDependsOnUpdateBodyReasonMax)
        .optional()
        .describe(
            'Optional one-line note on why. Recorded on the links this call writes, or on the work-log note it leaves. Capped at 500 characters.'
        ),
})

/**
 * Post an inline review comment on the report's implementation pull request, attributed to the requesting user's own GitHub identity via their personal GitHub connection. Either replies to an existing thread (`in_reply_to`) or starts a new thread on a diff line (`path` + `line`).
 * @summary Post an inline review comment on a report's implementation PR
 */
export const signalsReportPrReviewCommentsCreateBodyBodyMax = 65536

export const signalsReportPrReviewCommentsCreateBodyInReplyToRegExp = new RegExp('^[0-9]+$')

export const SignalsReportPrReviewCommentsCreateBody = /* @__PURE__ */ zod
    .object({
        body: zod
            .string()
            .max(signalsReportPrReviewCommentsCreateBodyBodyMax)
            .describe('Comment body (GitHub-flavored markdown).'),
        in_reply_to: zod
            .string()
            .regex(signalsReportPrReviewCommentsCreateBodyInReplyToRegExp)
            .nullish()
            .describe('Numeric id of the thread root comment to reply to. When set, path\/line\/side are ignored.'),
        path: zod
            .string()
            .nullish()
            .describe('File path to anchor a new comment thread to (required when starting a new thread).'),
        line: zod
            .number()
            .min(1)
            .nullish()
            .describe('Diff line to anchor a new comment thread to (required when starting a new thread).'),
        side: zod
            .union([zod.enum(['LEFT', 'RIGHT']).describe('\* `LEFT` - LEFT\n\* `RIGHT` - RIGHT'), zod.null()])
            .optional()
            .describe(
                "Diff side of the anchor line: 'LEFT' = deletions, 'RIGHT' = additions. Defaults to 'RIGHT'.\n\n\* `LEFT` - LEFT\n\* `RIGHT` - RIGHT"
            ),
    })
    .describe(
        'Request body for posting an inline PR review comment as the requesting user.\n\nTwo shapes: a reply to an existing thread (only `body` + `in_reply_to`), or a new\nthread on a diff line (`body` + `path` + `line`, optionally `side`).'
    )

/**
 * @summary Edit one of the requesting user's own review comments
 */
export const signalsReportPrReviewCommentUpdateBodyBodyMax = 65536

export const SignalsReportPrReviewCommentUpdateBody = /* @__PURE__ */ zod
    .object({
        body: zod
            .string()
            .max(signalsReportPrReviewCommentUpdateBodyBodyMax)
            .optional()
            .describe('New comment body (GitHub-flavored markdown).'),
    })
    .describe("Request body for editing a review comment's markdown body.")

/**
 * @summary React to a review comment as the requesting user
 */
export const SignalsReportPrReviewCommentReactionsCreateBody = /* @__PURE__ */ zod
    .object({
        content: zod
            .enum(['+1', '-1', 'laugh', 'hooray', 'confused', 'heart', 'rocket', 'eyes'])
            .describe(
                '\* `+1` - +1\n\* `-1` - -1\n\* `laugh` - laugh\n\* `hooray` - hooray\n\* `confused` - confused\n\* `heart` - heart\n\* `rocket` - rocket\n\* `eyes` - eyes'
            )
            .describe(
                "Reaction to add: one of '+1', '-1', 'laugh', 'hooray', 'confused', 'heart', 'rocket', 'eyes'.\n\n\* `+1` - +1\n\* `-1` - -1\n\* `laugh` - laugh\n\* `hooray` - hooray\n\* `confused` - confused\n\* `heart` - heart\n\* `rocket` - rocket\n\* `eyes` - eyes"
            ),
    })
    .describe('Request body for adding an emoji reaction to a review comment.')

/**
 * Append an attributed priority correction, preserving the previous judgment for future learning.
 * @summary Change a report's priority
 */
export const SignalsReportsPriorityUpdateBody = /* @__PURE__ */ zod.object({
    priority: zod
        .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
        .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4')
        .describe(
            'New report priority, from P0 (critical) to P4 (minimal).\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'
        ),
})

/**
 * Refund the flat charge for this report's implementation PR and archive the report. Refunds auto-approve: the charge is either excluded from usage before it is ever reported to billing (refund on the same UTC day as the PR run) or returned as a Stripe customer-balance credit on the next invoice. A refunded PR does not count toward the free monthly PR allowance. One refund per report, ever — repeat calls return the existing refund with already_refunded=true. The report is archived as part of the refund (a resolved report stays resolved) and can't be restored afterwards.
 * @summary Refund a report's implementation PR
 */
export const signalsReportsRefundCreateBodyNoteMax = 4000

export const SignalsReportsRefundCreateBody = /* @__PURE__ */ zod.object({
    reason: zod
        .enum(['pr_incorrect', 'pr_not_useful', 'duplicate', 'other'])
        .describe(
            '\* `pr_incorrect` - PR incorrect\n\* `pr_not_useful` - PR not useful\n\* `duplicate` - Duplicate\n\* `other` - Other'
        )
        .describe(
            "Why this PR is being refunded. One of: pr_incorrect (the PR doesn't address what the report promised), pr_not_useful (technically fine but not worth paying for), duplicate (covers work already charged elsewhere), other. Required — refund reviews key on it.\n\n\* `pr_incorrect` - PR incorrect\n\* `pr_not_useful` - PR not useful\n\* `duplicate` - Duplicate\n\* `other` - Other"
        ),
    note: zod
        .string()
        .max(signalsReportsRefundCreateBodyNoteMax)
        .optional()
        .describe(
            "Optional free-form context for the refund; stored on the refund and echoed in the report's dismissal artefact. Capped at 4000 characters."
        ),
})

/**
 * Set the repository the report's work targets. Appends an attributed repo_selection artefact, so the report's work log keeps the previous selection and records who changed it. Later implementation runs use the new repository. A run that already started keeps its repository. Setting the current repository again changes nothing.
 * @summary Change a report's repository
 */
export const signalsReportsRepositoryUpdateBodyRepositoryMax = 140

export const SignalsReportsRepositoryUpdateBody = /* @__PURE__ */ zod.object({
    repository: zod
        .string()
        .min(1)
        .max(signalsReportsRepositoryUpdateBodyRepositoryMax)
        .describe(
            "Repository the report's work targets, in 'owner\/repo' format (case-insensitive). It must be a repository the project's GitHub integration can reach. Later implementation runs use it."
        ),
})

/**
 * Apply a human reviewer edit, including on reports without a reviewer artefact.
 * @summary Set a report's suggested reviewers
 */
export const signalsReportsReviewersUpdateBodyActionDefault = `replace`
export const signalsReportsReviewersUpdateBodyContentItemGithubLoginMax = 200

export const signalsReportsReviewersUpdateBodyContentItemGithubNameMax = 200

export const signalsReportsReviewersUpdateBodyContentItemReasonMax = 500

export const signalsReportsReviewersUpdateBodyContentMax = 10

export const signalsReportsReviewersUpdateBodyTargetsItemGithubLoginMax = 200

export const signalsReportsReviewersUpdateBodyTargetsItemGithubNameMax = 200

export const signalsReportsReviewersUpdateBodyTargetsItemReasonMax = 500

export const signalsReportsReviewersUpdateBodyTargetsMax = 10

export const signalsReportsReviewersUpdateBodyRemovalNoteMax = 500

export const SignalsReportsReviewersUpdateBody = /* @__PURE__ */ zod.object({
    action: zod
        .enum(['add', 'remove', 'replace', 'confirm'])
        .describe('\* `add` - Add\n\* `remove` - Remove\n\* `replace` - Replace\n\* `confirm` - Confirm')
        .default(signalsReportsReviewersUpdateBodyActionDefault)
        .describe(
            'Add or remove only the supplied people, replace the list, or explicitly confirm it.\n\n\* `add` - Add\n\* `remove` - Remove\n\* `replace` - Replace\n\* `confirm` - Confirm'
        ),
    expected_reviewers: zod
        .object({
            reviewers_id: zod
                .uuid()
                .nullable()
                .describe('Current reviewer artefact ID, or null before the first list.'),
            corrections_id: zod
                .uuid()
                .nullable()
                .describe('Current corrections artefact ID, or null before corrections are stored.'),
        })
        .optional()
        .describe('State from the last read. Required for replacement and confirmation when corrections are enabled.'),
    content: zod
        .array(
            zod
                .object({
                    github_login: zod
                        .string()
                        .max(signalsReportsReviewersUpdateBodyContentItemGithubLoginMax)
                        .optional()
                        .describe(
                            'GitHub login (case-insensitive). Stored lowercased. Required unless `user_uuid` is given.'
                        ),
                    user_uuid: zod
                        .uuid()
                        .optional()
                        .describe(
                            "PostHog user UUID. Must be an org member on this team; a linked GitHub account is not required. Required unless `github_login` is given. If supplied together with `github_login`, the user's own identity wins."
                        ),
                    github_name: zod
                        .string()
                        .max(signalsReportsReviewersUpdateBodyContentItemGithubNameMax)
                        .optional()
                        .describe('Optional human-readable display name. Not backfilled from GitHub by the server.'),
                    reason: zod
                        .string()
                        .max(signalsReportsReviewersUpdateBodyContentItemReasonMax)
                        .nullish()
                        .describe(
                            'Optional short evidence for why this reviewer was chosen. Omitted entries keep the prior reason for reviewers already on the report.'
                        ),
                })
                .describe(
                    'Single entry in a PUT body for a `suggested_reviewers` artefact.\n\nEach entry must identify a reviewer by at least one of `github_login` or `user_uuid`. A\n`user_uuid` only has to name an org member on this team — a member with no linked GitHub\naccount is stored by uuid and routes like any other reviewer.'
                )
        )
        .max(signalsReportsReviewersUpdateBodyContentMax)
        .describe('People to add, remove, or keep in a replacement. Send an empty list for confirmation.'),
    targets: zod
        .array(
            zod
                .object({
                    github_login: zod
                        .string()
                        .max(signalsReportsReviewersUpdateBodyTargetsItemGithubLoginMax)
                        .optional()
                        .describe(
                            'GitHub login (case-insensitive). Stored lowercased. Required unless `user_uuid` is given.'
                        ),
                    user_uuid: zod
                        .uuid()
                        .optional()
                        .describe(
                            "PostHog user UUID. Must be an org member on this team; a linked GitHub account is not required. Required unless `github_login` is given. If supplied together with `github_login`, the user's own identity wins."
                        ),
                    github_name: zod
                        .string()
                        .max(signalsReportsReviewersUpdateBodyTargetsItemGithubNameMax)
                        .optional()
                        .describe('Optional human-readable display name. Not backfilled from GitHub by the server.'),
                    reason: zod
                        .string()
                        .max(signalsReportsReviewersUpdateBodyTargetsItemReasonMax)
                        .nullish()
                        .describe(
                            'Optional short evidence for why this reviewer was chosen. Omitted entries keep the prior reason for reviewers already on the report.'
                        ),
                })
                .describe(
                    'Single entry in a PUT body for a `suggested_reviewers` artefact.\n\nEach entry must identify a reviewer by at least one of `github_login` or `user_uuid`. A\n`user_uuid` only has to name an org member on this team — a member with no linked GitHub\naccount is stored by uuid and routes like any other reviewer.'
                )
        )
        .max(signalsReportsReviewersUpdateBodyTargetsMax)
        .optional()
        .describe('Explicit add or remove targets. When supplied, content is only a fallback for older servers.'),
    removal_reason: zod
        .enum(['wrong_area', 'already_covered', 'unavailable', 'other'])
        .describe(
            '\* `wrong_area` - Not their area\n\* `already_covered` - Someone else is on it\n\* `unavailable` - No bandwidth\n\* `other` - Other'
        )
        .optional()
        .describe(
            "Why the people in `targets` are removed. Remove action only. 'wrong_area': the work should not be on them, because it is outside their area, they moved off it, or someone else owns it. 'already_covered': another reviewer already covers the report. 'unavailable': they do not have bandwidth right now. The last two say nothing about ownership. 'other': explain in removal_note. Research and scouts read the reason when they pick reviewers for later reports.\n\n\* `wrong_area` - Not their area\n\* `already_covered` - Someone else is on it\n\* `unavailable` - No bandwidth\n\* `other` - Other"
        ),
    removal_note: zod
        .string()
        .max(signalsReportsReviewersUpdateBodyRemovalNoteMax)
        .optional()
        .describe(
            'Optional context for the removal, such as the area the person does not work on. Remove action only.'
        ),
})

/**
 * Take the calling user off this report's suggested reviewers, and record why. The other reviewers stay, and the report stays open. Succeeds whether or not the caller was on the list.
 * @summary Step off a report's suggested reviewers, with a reason
 */
export const signalsReportsReviewersMeCreateBodyRemovalNoteMax = 500

export const SignalsReportsReviewersMeCreateBody = /* @__PURE__ */ zod.object({
    removal_reason: zod
        .enum(['wrong_area', 'already_covered', 'unavailable', 'other'])
        .describe(
            '\* `wrong_area` - Not their area\n\* `already_covered` - Someone else is on it\n\* `unavailable` - No bandwidth\n\* `other` - Other'
        )
        .optional()
        .describe(
            "Why the user steps off. 'wrong_area': the work should not be on them, for example they moved off the area or left the team. 'already_covered': someone else is on it. 'unavailable': they do not have bandwidth right now. 'other': explain in removal_note. Research reads the reason when it picks reviewers for later reports.\n\n\* `wrong_area` - Not their area\n\* `already_covered` - Someone else is on it\n\* `unavailable` - No bandwidth\n\* `other` - Other"
        ),
    removal_note: zod
        .string()
        .max(signalsReportsReviewersMeCreateBodyRemovalNoteMax)
        .optional()
        .describe(
            'The user\'s own words for why, such as \"I\'m not on the payments team any more\". Scouts read it when they route later reports.'
        ),
})

/**
 * Transition a report to a new state. The model validates allowed transitions, except that a
 * verdict the report already holds (dismissing a suppressed report, resolving a resolved one)
 * is a 200 that records the dismissal feedback without touching the status.
 *
 * The request body is validated by SignalReportStateRequestSerializer — only the
 * fields it declares (state, dismissal_reason, dismissal_note, corrected_repository,
 * snooze_for) are read, and only snooze_for is ever forwarded to transition_to. Any
 * other key is ignored, so internal transition_to kwargs (reset_weight, error, ...)
 * can't be injected.
 *
 * Body: {
 *     "state": "suppressed" | "potential" | "resolved" | "monitoring" | "ready",
 *     # Optional dismissal feedback (honored when state == "suppressed", "potential", or "resolved"):
 *     "dismissal_reason": "<canonical reason code, see SIGNAL_REPORT_DISMISSAL_REASON_CHOICES>",
 *     "dismissal_note": "free-form text",
 *     # Optional, only allowed with dismissal_reason == "wrong_repo":
 *     "corrected_repository": "owner/repo the report should have targeted",
 *     # Optional, only honored for state == "potential":
 *     "snooze_for": <number of additional signals before re-promotion>,
 * }
 */
export const signalsReportsStateCreateBodyDismissalNoteMax = 4000

export const signalsReportsStateCreateBodyCorrectedRepositoryMax = 140

export const signalsReportsStateCreateBodySnoozeForMax = 100000

export const SignalsReportsStateCreateBody = /* @__PURE__ */ zod.object({
    state: zod
        .enum(['suppressed', 'potential', 'resolved', 'monitoring', 'ready'])
        .describe(
            '\* `suppressed` - suppressed\n\* `potential` - potential\n\* `resolved` - resolved\n\* `monitoring` - monitoring\n\* `ready` - ready'
        )
        .describe(
            "Target state for the report. Use 'suppressed' to dismiss the report from the inbox, 'potential' to snooze it or restore it from the archive, or 'resolved' when the report is finished. Resolving is allowed from ready, pending_input, failed, closed, or monitoring, or from a suppressed report that previously held one of those statuses or resolved. Resolving an already resolved report succeeds. Other statuses return 409 (skipped in bulk). Dismissing or resolving closes the report's open implementation PR, if it has one. Use 'monitoring' when implementation is complete and outcome verification is pending. Entry requires the organization rollout and snapshots this report's pending or active, unexpired checks. Without applicable checks the report resolves directly. Manual completion records caller attribution, stops remaining follow-up checks, and does not claim automatic verification or an evidence amendment. Use 'ready' to reopen a report in monitoring or closed. It returns to ready with its research, pull requests, and follow-up checks kept, and its Monitoring period ends. Completing implementation again starts a new period. Reopening is refused for other statuses and for refunded reports.\n\n\* `suppressed` - suppressed\n\* `potential` - potential\n\* `resolved` - resolved\n\* `monitoring` - monitoring\n\* `ready` - ready"
        ),
    dismissal_reason: zod
        .enum([
            'already_fixed',
            'report_unclear',
            'analysis_wrong',
            'wrong_assignee',
            'wrong_repo',
            'wontfix_intentional',
            'wontfix_irrelevant',
            'fixed_outside_posthog',
            'verified_manually',
            'no_action_needed',
            'pr_merged',
            'other',
        ])
        .describe(
            "\* `already_fixed` - Already fixed\n\* `report_unclear` - Report is unclear to me\n\* `analysis_wrong` - Agent's analysis is wrong\n\* `wrong_assignee` - Wrong assignee\n\* `wrong_repo` - Agent picked the wrong repository\n\* `wontfix_intentional` - Won't fix - intentional behavior\n\* `wontfix_irrelevant` - Not relevant to this project\n\* `fixed_outside_posthog` - Fixed outside PostHog\n\* `verified_manually` - Verified manually\n\* `no_action_needed` - No action needed\n\* `pr_merged` - PR was merged\n\* `other` - Something else…"
        )
        .optional()
        .describe(
            "Optional canonical reason code recorded with the transition. Must be one of: already_fixed, report_unclear, analysis_wrong, wrong_assignee, wrong_repo, wontfix_intentional, wontfix_irrelevant, fixed_outside_posthog, verified_manually, no_action_needed, pr_merged, other — these match the inbox UI so the rationale renders as a labelled chip rather than a raw code. When the work this report asked for is done, the honest transition is state='resolved' with 'fixed_outside_posthog' (the fix landed without a pull request), 'pr_merged' (a pull request with the fix was merged but did not resolve the report on its own), or 'already_fixed' (it was fixed before the report was filed). Use 'no_action_needed' with state='resolved' when the report was useful but needs no implementation. A report that failed in processing resolves too, so a fix that landed is recorded as a fix rather than as a dismissal. These three codes claim the issue is gone, so a later signal about the same issue starts a fresh report linked to this one. Fixed reason codes require state='suppressed' or state='resolved', not 'potential'. The dismissal codes go with state='suppressed'. Only 'wontfix_intentional' and 'wontfix_irrelevant' say the issue itself is unwanted, so later matching signals join the dismissed report silently. Every other code leaves the issue open: the next matching signal starts a fresh report linked to this one, and further signals join that report. 'wrong_assignee' is accepted from older clients, but a report sent to the wrong person still holds work: remove the person from the report's reviewers with a removal_reason instead of suppressing it. 'wrong_repo' when the agent picked the wrong repository for this report, ideally with corrected_repository naming the right one. The report stays suppressed, but a later matching signal starts a fresh linked report with a new repository selection informed by the project's correction feedback, even when no corrected_repository was supplied. Use 'verified_manually' with state='resolved' to stop Monitoring after manual verification. It requires Monitoring to be enabled and a report with a Monitoring period, and records no automatic verification result or evidence amendment. Use 'other' together with a dismissal_note for anything that doesn't fit a code.\n\n\* `already_fixed` - Already fixed\n\* `report_unclear` - Report is unclear to me\n\* `analysis_wrong` - Agent's analysis is wrong\n\* `wrong_assignee` - Wrong assignee\n\* `wrong_repo` - Agent picked the wrong repository\n\* `wontfix_intentional` - Won't fix - intentional behavior\n\* `wontfix_irrelevant` - Not relevant to this project\n\* `fixed_outside_posthog` - Fixed outside PostHog\n\* `verified_manually` - Verified manually\n\* `no_action_needed` - No action needed\n\* `pr_merged` - PR was merged\n\* `other` - Something else…"
        ),
    dismissal_note: zod
        .string()
        .max(signalsReportsStateCreateBodyDismissalNoteMax)
        .optional()
        .describe('Optional free-form note explaining the dismissal. Capped at 4000 characters.'),
    corrected_repository: zod
        .string()
        .min(1)
        .max(signalsReportsStateCreateBodyCorrectedRepositoryMax)
        .optional()
        .describe(
            "Optional, only allowed with dismissal_reason='wrong_repo'. The repository this report should have targeted, in 'owner\/repo' format (case-insensitive). It is recorded with the dismissal and fed into future repository selection for this project. When the repository is connected to the project, it also becomes the report's corrected repo selection, so restoring the report re-researches against it."
        ),
    snooze_for: zod
        .number()
        .min(1)
        .max(signalsReportsStateCreateBodySnoozeForMax)
        .optional()
        .describe(
            "Optional, only honored when state is 'potential'. Number of additional signals the report must accumulate before it is re-promoted into the pipeline — effectively snoozing it until then. Omit to let the report re-enter the pipeline on the next matching signal."
        ),
})

/**
 * Append an artefact to a report (see artefact_type for the writable types). Everything is append-only: log entries (code reference, commit, task run, note) accumulate, while status types (safety / actionability / priority judgments, repo selection, suggested reviewers, channel assignments) are latest-wins — appending a new version supersedes the previous one as the report's canonical status. Content is validated against the type's schema.
 * @summary Append an artefact to a report
 */
export const signalsReportArtefactsCreateBodyReviewerRetryReasonMax = 500

export const SignalsReportArtefactsCreateBody = /* @__PURE__ */ zod
    .object({
        expected_reviewers: zod
            .object({
                reviewers_id: zod
                    .uuid()
                    .nullable()
                    .describe('Current reviewer artefact ID, or null before the first list.'),
                corrections_id: zod
                    .uuid()
                    .nullable()
                    .describe('Current corrections artefact ID, or null before corrections are stored.'),
            })
            .optional()
            .describe(
                'Report reviewer_assignment.state read before selection began. Required when reviewer corrections are enabled.'
            ),
        reviewer_outcome: zod
            .enum(['selected', 'no_suitable_owner', 'lookup_failed'])
            .describe(
                '\* `selected` - Selected\n\* `no_suitable_owner` - No suitable owner\n\* `lookup_failed` - Lookup failed'
            )
            .optional()
            .describe(
                'A successful selection, a deliberate empty result, or an unavailable lookup. Defaults to selected when omitted.\n\n\* `selected` - Selected\n\* `no_suitable_owner` - No suitable owner\n\* `lookup_failed` - Lookup failed'
            ),
        reviewer_retry_reason: zod
            .string()
            .max(signalsReportArtefactsCreateBodyReviewerRetryReasonMax)
            .optional()
            .describe('Reason the reviewer lookup failed.'),
        claim_id: zod
            .uuid()
            .optional()
            .describe('Active claim to attribute this work to. Must belong to the caller and report.'),
        artefact_type: zod
            .string()
            .describe(
                "The artefact type. One of: actionability_judgment, channel_assignment, code_reference, commit, dismissal, note, priority_judgment, related_to, repo_selection, safety_judgment, signal_finding, source_suggestion, suggested_reviewers. Log types accumulate; status types (safety_judgment, actionability_judgment, priority_judgment, repo_selection, suggested_reviewers, channel_assignment, source_suggestion) are latest-wins — appending a new version supersedes the previous one as the report's canonical status."
            ),
        content: zod
            .unknown()
            .describe(
                'The artefact payload as a JSON object or array; shape depends on artefact_type and is validated against its schema.'
            ),
    })
    .describe(
        "Body for appending an artefact to a report.\n\nEverything is append-only: log artefacts accumulate, status artefacts supersede the previous\nversion (latest-wins). The `content` shape depends on `artefact_type` and is validated\nagainst the type's schema (see `products\/signals\/backend\/artefact_schemas.py`)."
    )

/**
 * Replace the content of an existing artefact, addressed by id. The new content is validated against the artefact's type schema. Editing the latest row of a status type changes the report's canonical status (latest-wins); to re-assess while keeping history, append a new artefact instead. Attribution is creation-time only — edits don't reassign it.
 * @summary Replace an artefact's content
 */
export const SignalsReportArtefactsPartialUpdateBody = /* @__PURE__ */ zod
    .object({
        content: zod
            .unknown()
            .optional()
            .describe("The new artefact payload as a JSON object or array, matching the artefact type's schema."),
    })
    .describe(
        "Body for replacing the content of an existing artefact (addressed by id).\n\nPer-type schema validation happens in the view, which knows the artefact's type."
    )

/**
 * Atomically replace an open agent or metric check with a metric check. The old check stays live if the new one is invalid.
 * @summary Replace a follow-up check with a metric
 */
export const signalsReportChecksReplaceCreateBodyTitleMax = 200

export const signalsReportChecksReplaceCreateBodyRationaleMax = 2000

export const signalsReportChecksReplaceCreateBodyConfigOneMonitoringPurposeDefault = `expectation`
export const signalsReportChecksReplaceCreateBodyConfigOneMonitoringReferencePeriodMinutesExclusiveMin = 0
export const signalsReportChecksReplaceCreateBodyConfigOneMonitoringReferencePeriodMinutesMax = 527040

export const signalsReportChecksReplaceCreateBodyConfigOneMonitoringBaselinePeriodMinutesOneExclusiveMin = 0
export const signalsReportChecksReplaceCreateBodyConfigOneMonitoringBaselinePeriodMinutesOneMax = 527040

export const signalsReportChecksReplaceCreateBodyConfigOneUnitOneMax = 40

export const signalsReportChecksReplaceCreateBodySoakMinutesMin = 0
export const signalsReportChecksReplaceCreateBodySoakMinutesMax = 43200

export const signalsReportChecksReplaceCreateBodyRunIntervalMinutesMin = 360
export const signalsReportChecksReplaceCreateBodyRunIntervalMinutesMax = 129600

export const signalsReportChecksReplaceCreateBodyRunsRemainingMax = 1

export const SignalsReportChecksReplaceCreateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(signalsReportChecksReplaceCreateBodyTitleMax).describe('Label for the new metric check.'),
    rationale: zod
        .string()
        .max(signalsReportChecksReplaceCreateBodyRationaleMax)
        .optional()
        .describe('Why this check is better.'),
    config: zod
        .object({
            metric_id: zod
                .union([zod.string(), zod.null()])
                .optional()
                .describe(
                    "Identifier of a metric on the report whose query this check measures. The metric's query is copied into `query` when the check is created."
                ),
            query: zod
                .union([zod.record(zod.string(), zod.unknown()), zod.null()])
                .optional()
                .describe(
                    'Live InsightVizNode wrapping one TrendsQuery: supplied by the caller, or copied from the named metric when the check is created. `dateRange.date_from` must be a relative window such as `-13d`, and `date_to` must be empty, so the check measures the days before each run rather than the days before it was written. The query must produce exactly one output series: use one event or action series, or combine up to ten of them with exactly one formula. Use no breakdown and no compare mode. A `trendsFilter.display` of `Metric` turns compare mode on, so `metricShowChange` is switched off for you unless `metricSummary` is `latest`, which keeps compare mode off already.'
                ),
            monitoring: zod
                .object({
                    purpose: zod
                        .enum(['expectation', 'minimum_evidence'])
                        .default(signalsReportChecksReplaceCreateBodyConfigOneMonitoringPurposeDefault)
                        .describe(
                            '`expectation` evaluates whether the implementation met its target. `minimum_evidence` checks a fixed minimum sample count: meeting it passes the guard; missing it is inconclusive and requires assessment, never an implementation failure. Use a positive whole-number `gte` target on one unsampled raw count.'
                        ),
                    reference_period_minutes: zod
                        .number()
                        .gt(signalsReportChecksReplaceCreateBodyConfigOneMonitoringReferencePeriodMinutesExclusiveMin)
                        .max(signalsReportChecksReplaceCreateBodyConfigOneMonitoringReferencePeriodMinutesMax)
                        .describe(
                            'The period the comparison target describes, in minutes. Independent of the soak and run schedule.'
                        ),
                    threshold_scaling: zod
                        .enum(['linear', 'fixed'])
                        .describe(
                            'How the target applies to a measurement from Monitoring start to the observation time. `linear` multiplies the target by elapsed minutes \/ reference_period_minutes and requires an additive event count or property sum. `fixed` keeps the target unchanged, including for rates and averages. This definition does not enable Monitoring execution.'
                        ),
                    baseline_period_minutes: zod
                        .union([
                            zod
                                .number()
                                .gt(
                                    signalsReportChecksReplaceCreateBodyConfigOneMonitoringBaselinePeriodMinutesOneExclusiveMin
                                )
                                .max(
                                    signalsReportChecksReplaceCreateBodyConfigOneMonitoringBaselinePeriodMinutesOneMax
                                ),
                            zod.null(),
                        ])
                        .optional()
                        .describe(
                            'The actual period measured by baseline_value, in minutes. Required when a baseline is supplied.'
                        ),
                })
                .describe(
                    'Monitoring definition for the replacement, including the target reference period and scaling policy.'
                ),
            comparison: zod
                .object({
                    operator: zod.enum(['lte', 'gte', 'between']).describe('`lte`, `gte`, or `between`.'),
                    value: zod
                        .union([zod.number(), zod.null()])
                        .optional()
                        .describe('The bound for `lte` and `gte`; unused by `between`.'),
                    bounds: zod
                        .union([
                            zod.object({
                                lower: zod.number(),
                                upper: zod.number(),
                            }),
                            zod.null(),
                        ])
                        .optional()
                        .describe('The inclusive range for `between`; unused by `lte` and `gte`.'),
                })
                .describe('What the measured value must satisfy to pass.'),
            baseline_value: zod
                .union([zod.number(), zod.null()])
                .optional()
                .describe('The value observed when the check was written, recorded on each result for context.'),
            metric_kind: zod
                .union([
                    zod.enum([
                        'affected_users',
                        'affected_sessions',
                        'occurrences',
                        'conversion_rate',
                        'error_rate',
                        'duration',
                        'revenue',
                        'custom',
                    ]),
                    zod.null(),
                ])
                .optional()
                .describe('How to draw this measurement; copied from a referenced metric.'),
            value_format: zod
                .union([
                    zod.enum(['number', 'count', 'percentage', 'percentage_scaled', 'duration', 'currency']),
                    zod.null(),
                ])
                .optional()
                .describe('How to format measured values; copied from a referenced metric.'),
            unit: zod
                .union([zod.string().max(signalsReportChecksReplaceCreateBodyConfigOneUnitOneMax), zod.null()])
                .optional()
                .describe('Optional value suffix.'),
        })
        .describe(
            'Metric threshold configuration, including a bounded query, comparison, and required Monitoring definition.'
        ),
    soak_minutes: zod
        .number()
        .min(signalsReportChecksReplaceCreateBodySoakMinutesMin)
        .max(signalsReportChecksReplaceCreateBodySoakMinutesMax)
        .optional()
        .describe(
            'Observation window in minutes from Monitoring start. Omission preserves the existing window, including zero. Replacing a check during Monitoring restarts the period for all open checks.'
        ),
    run_interval_minutes: zod
        .number()
        .min(signalsReportChecksReplaceCreateBodyRunIntervalMinutesMin)
        .max(signalsReportChecksReplaceCreateBodyRunIntervalMinutesMax)
        .optional()
        .describe(
            'Minutes between interim Monitoring measurements. Must be at least six hours and shorter than the observation window. Omit to use a quarter of the window, bounded to six hours through one day. Windows of six hours or less have no interim samples.'
        ),
    runs_remaining: zod
        .number()
        .min(1)
        .max(signalsReportChecksReplaceCreateBodyRunsRemainingMax)
        .optional()
        .describe(
            'Monitoring performs one terminal evaluation. Omit or set to 1; higher counts are not supported. Interim measurements do not consume this count.'
        ),
})

/**
 * Transition many reports to a new state in one call.
 *
 * Each id is processed independently: a report whose transition isn't allowed from its
 * current status is reported as `skipped` (a 409 on the single-report endpoint) and the
 * rest still go through. Returns one result per requested id (in request order, after
 * de-duplication) plus per-outcome counts. The whole call is 200 even on partial failure —
 * inspect `results` / the counts to see what happened.
 */
export const signalsReportsBulkStateCreateBodyDismissalNoteMax = 4000

export const signalsReportsBulkStateCreateBodyCorrectedRepositoryMax = 140

export const signalsReportsBulkStateCreateBodySnoozeForMax = 100000

export const signalsReportsBulkStateCreateBodyIdsMax = 100

export const SignalsReportsBulkStateCreateBody = /* @__PURE__ */ zod.object({
    state: zod
        .enum(['suppressed', 'potential', 'resolved', 'monitoring', 'ready'])
        .describe(
            '\* `suppressed` - suppressed\n\* `potential` - potential\n\* `resolved` - resolved\n\* `monitoring` - monitoring\n\* `ready` - ready'
        )
        .describe(
            "Target state for the report. Use 'suppressed' to dismiss the report from the inbox, 'potential' to snooze it or restore it from the archive, or 'resolved' when the report is finished. Resolving is allowed from ready, pending_input, failed, closed, or monitoring, or from a suppressed report that previously held one of those statuses or resolved. Resolving an already resolved report succeeds. Other statuses return 409 (skipped in bulk). Dismissing or resolving closes the report's open implementation PR, if it has one. Use 'monitoring' when implementation is complete and outcome verification is pending. Entry requires the organization rollout and snapshots this report's pending or active, unexpired checks. Without applicable checks the report resolves directly. Manual completion records caller attribution, stops remaining follow-up checks, and does not claim automatic verification or an evidence amendment. Use 'ready' to reopen a report in monitoring or closed. It returns to ready with its research, pull requests, and follow-up checks kept, and its Monitoring period ends. Completing implementation again starts a new period. Reopening is refused for other statuses and for refunded reports.\n\n\* `suppressed` - suppressed\n\* `potential` - potential\n\* `resolved` - resolved\n\* `monitoring` - monitoring\n\* `ready` - ready"
        ),
    dismissal_reason: zod
        .enum([
            'already_fixed',
            'report_unclear',
            'analysis_wrong',
            'wrong_assignee',
            'wrong_repo',
            'wontfix_intentional',
            'wontfix_irrelevant',
            'fixed_outside_posthog',
            'verified_manually',
            'no_action_needed',
            'pr_merged',
            'other',
        ])
        .describe(
            "\* `already_fixed` - Already fixed\n\* `report_unclear` - Report is unclear to me\n\* `analysis_wrong` - Agent's analysis is wrong\n\* `wrong_assignee` - Wrong assignee\n\* `wrong_repo` - Agent picked the wrong repository\n\* `wontfix_intentional` - Won't fix - intentional behavior\n\* `wontfix_irrelevant` - Not relevant to this project\n\* `fixed_outside_posthog` - Fixed outside PostHog\n\* `verified_manually` - Verified manually\n\* `no_action_needed` - No action needed\n\* `pr_merged` - PR was merged\n\* `other` - Something else…"
        )
        .optional()
        .describe(
            "Optional canonical reason code recorded with the transition. Must be one of: already_fixed, report_unclear, analysis_wrong, wrong_assignee, wrong_repo, wontfix_intentional, wontfix_irrelevant, fixed_outside_posthog, verified_manually, no_action_needed, pr_merged, other — these match the inbox UI so the rationale renders as a labelled chip rather than a raw code. When the work this report asked for is done, the honest transition is state='resolved' with 'fixed_outside_posthog' (the fix landed without a pull request), 'pr_merged' (a pull request with the fix was merged but did not resolve the report on its own), or 'already_fixed' (it was fixed before the report was filed). Use 'no_action_needed' with state='resolved' when the report was useful but needs no implementation. A report that failed in processing resolves too, so a fix that landed is recorded as a fix rather than as a dismissal. These three codes claim the issue is gone, so a later signal about the same issue starts a fresh report linked to this one. Fixed reason codes require state='suppressed' or state='resolved', not 'potential'. The dismissal codes go with state='suppressed'. Only 'wontfix_intentional' and 'wontfix_irrelevant' say the issue itself is unwanted, so later matching signals join the dismissed report silently. Every other code leaves the issue open: the next matching signal starts a fresh report linked to this one, and further signals join that report. 'wrong_assignee' is accepted from older clients, but a report sent to the wrong person still holds work: remove the person from the report's reviewers with a removal_reason instead of suppressing it. 'wrong_repo' when the agent picked the wrong repository for this report, ideally with corrected_repository naming the right one. The report stays suppressed, but a later matching signal starts a fresh linked report with a new repository selection informed by the project's correction feedback, even when no corrected_repository was supplied. Use 'verified_manually' with state='resolved' to stop Monitoring after manual verification. It requires Monitoring to be enabled and a report with a Monitoring period, and records no automatic verification result or evidence amendment. Use 'other' together with a dismissal_note for anything that doesn't fit a code.\n\n\* `already_fixed` - Already fixed\n\* `report_unclear` - Report is unclear to me\n\* `analysis_wrong` - Agent's analysis is wrong\n\* `wrong_assignee` - Wrong assignee\n\* `wrong_repo` - Agent picked the wrong repository\n\* `wontfix_intentional` - Won't fix - intentional behavior\n\* `wontfix_irrelevant` - Not relevant to this project\n\* `fixed_outside_posthog` - Fixed outside PostHog\n\* `verified_manually` - Verified manually\n\* `no_action_needed` - No action needed\n\* `pr_merged` - PR was merged\n\* `other` - Something else…"
        ),
    dismissal_note: zod
        .string()
        .max(signalsReportsBulkStateCreateBodyDismissalNoteMax)
        .optional()
        .describe('Optional free-form note explaining the dismissal. Capped at 4000 characters.'),
    corrected_repository: zod
        .string()
        .min(1)
        .max(signalsReportsBulkStateCreateBodyCorrectedRepositoryMax)
        .optional()
        .describe(
            "Optional, only allowed with dismissal_reason='wrong_repo'. The repository this report should have targeted, in 'owner\/repo' format (case-insensitive). It is recorded with the dismissal and fed into future repository selection for this project. When the repository is connected to the project, it also becomes the report's corrected repo selection, so restoring the report re-researches against it."
        ),
    snooze_for: zod
        .number()
        .min(1)
        .max(signalsReportsBulkStateCreateBodySnoozeForMax)
        .optional()
        .describe(
            "Optional, only honored when state is 'potential'. Number of additional signals the report must accumulate before it is re-promoted into the pipeline — effectively snoozing it until then. Omit to let the report re-enter the pipeline on the next matching signal."
        ),
    ids: zod
        .array(zod.uuid())
        .max(signalsReportsBulkStateCreateBodyIdsMax)
        .describe(
            'Report ids to transition to `state` in one call (1–100). Duplicates are de-duplicated; each id is processed independently so one disallowed transition does not block the rest. `dismissal_reason`, `dismissal_note`, `corrected_repository` and `snooze_for` apply to every id.'
        ),
})

/**
 * Claim many reports for the current user, internal task, or external agent in one call. Each id is claimed independently, and the call is 200 even when some claims are refused: inspect `results` and the counts. Use the single-report claim endpoint to release a claim or to add pull requests.
 * @summary Claim many signal reports
 */
export const signalsReportsBulkClaimBodyIdsMax = 100

export const signalsReportsBulkClaimBodyTakeoverAgentClaimsDefault = false

export const SignalsReportsBulkClaimBody = /* @__PURE__ */ zod.object({
    ids: zod
        .array(zod.uuid())
        .min(1)
        .max(signalsReportsBulkClaimBodyIdsMax)
        .describe(
            'Report ids to claim for the caller in one call (1–100). Duplicates are de-duplicated. Each id is claimed independently, so a report that cannot be claimed does not block the rest.'
        ),
    takeover_agent_claims: zod
        .boolean()
        .default(signalsReportsBulkClaimBodyTakeoverAgentClaimsDefault)
        .describe(
            'Take over a report that an agent or an internal task holds. A report that a person holds directly is never taken over and comes back as a conflict.'
        ),
})

export const signalsReportsReadStateCreateBodyReportIdsMax = 100

export const SignalsReportsReadStateCreateBody = /* @__PURE__ */ zod.object({
    report_ids: zod
        .array(zod.uuid())
        .max(signalsReportsReadStateCreateBodyReportIdsMax)
        .describe('Reports to read or update, limited to the current project.'),
    read: zod
        .boolean()
        .optional()
        .describe('Set these reports read or unread for the current user. Omit to read their state.'),
})

/**
 * Re-run the stored metric queries of the given reports through the query cache and save the newest values as their snapshots. Call it when a person opens the inbox list or a report, with the ids on screen. Report titles and summaries are point-in-time text and never change here; only value, value_at, and series do, and legacy comparisons are cleared. A snapshot measured in the last 15 minutes is served as is. Each call runs at most 40 source series inside a 20-second budget, row metrics first; the rest keep their previous snapshot until the next open. Returns snapshot-only metrics for every requested report the caller can read whose status is ready or pending_input, or monitoring when Monitoring is enabled. A report in any other status is left out of the response, and its saved snapshots stay as they are.
 * @summary Refresh the saved metric snapshots of the reports on screen
 */
export const signalsReportsRefreshMetricsCreateBodyReportIdsMax = 20

export const SignalsReportsRefreshMetricsCreateBody = /* @__PURE__ */ zod.object({
    report_ids: zod
        .array(zod.uuid())
        .min(1)
        .max(signalsReportsRefreshMetricsCreateBodyReportIdsMax)
        .describe(
            "Reports on screen, in display order. Each report's row metric is refreshed before any report's supporting metrics. At most 20 ids per call."
        ),
})

/**
 * Read which source products contributed signals to each given report, and which scout authored it. These values come from ClickHouse, so the inbox list skips them (`include_source_metadata=false`) and calls this after the rows render. Returns one entry per requested id. An id with no signals in this project gets empty values.
 * @summary Get the source products and authoring scout of the reports on screen
 */
export const signalsReportsSourceMetadataCreateBodyReportIdsMax = 100

export const SignalsReportsSourceMetadataCreateBody = /* @__PURE__ */ zod.object({
    report_ids: zod
        .array(zod.uuid())
        .min(1)
        .max(signalsReportsSourceMetadataCreateBodyReportIdsMax)
        .describe('Reports to describe. At most 100 ids per call.'),
})

/**
 * @summary Stay off automatic reviewer selection in an area
 */
export const signalsReviewerExclusionsCreateBodyRepositoryMax = 200

export const signalsReviewerExclusionsCreateBodyPathPrefixMax = 500

export const signalsReviewerExclusionsCreateBodyInstructionMax = 2000

export const SignalsReviewerExclusionsCreateBody = /* @__PURE__ */ zod.object({
    repository: zod
        .string()
        .max(signalsReviewerExclusionsCreateBodyRepositoryMax)
        .optional()
        .describe('Repository in `owner\/name` form. Leave empty to cover every repository.'),
    path_prefix: zod
        .string()
        .max(signalsReviewerExclusionsCreateBodyPathPrefixMax)
        .optional()
        .describe('Path inside the repository, such as `src\/billing`. Needs a repository.'),
    instruction: zod
        .string()
        .max(signalsReviewerExclusionsCreateBodyInstructionMax)
        .describe('Why you stay off this area, for the people who read it later.'),
    report_id: zod
        .uuid()
        .optional()
        .describe(
            'Optional report to take you off first. The report removal and the instruction save are separate steps.'
        ),
})

/**
 * @summary Change one of your reviewer exclusions
 */
export const signalsReviewerExclusionsPartialUpdateBodyRepositoryMax = 200

export const signalsReviewerExclusionsPartialUpdateBodyPathPrefixMax = 500

export const signalsReviewerExclusionsPartialUpdateBodyInstructionMax = 2000

export const SignalsReviewerExclusionsPartialUpdateBody = /* @__PURE__ */ zod.object({
    repository: zod
        .string()
        .max(signalsReviewerExclusionsPartialUpdateBodyRepositoryMax)
        .optional()
        .describe('Repository in `owner\/name` form. Leave empty to cover every repository.'),
    path_prefix: zod
        .string()
        .max(signalsReviewerExclusionsPartialUpdateBodyPathPrefixMax)
        .optional()
        .describe('Path inside the repository, such as `src\/billing`. Needs a repository.'),
    instruction: zod
        .string()
        .max(signalsReviewerExclusionsPartialUpdateBodyInstructionMax)
        .optional()
        .describe('New text for the instruction.'),
})

/**
 * Create a scout skill and its runnable config atomically. Give it a `display_name` — the label people read, kept exactly as written — and the scout's permanent skill name is generated from it, with a numeric suffix when that name is taken, so two scouts may share a label without sharing an identity. Pass `name` instead to pick that identifier yourself; any valid skill name works, since the config row is what makes a skill a scout. The skill always receives the report-channel tools. The optional config controls schedule, enablement, dry-run posture, network access, and typed destinations such as Slack. Repeating the same definition is safe and applies any supplied config fields; reusing an explicit `name` for a different definition returns 409.
 * @summary Create a scout
 */
export const signalsScoutCreateBodyDisplayNameMax = 200

export const signalsScoutCreateBodyNameMax = 64

export const signalsScoutCreateBodyDescriptionMax = 1024

export const signalsScoutCreateBodyFilesItemPathMax = 500

export const signalsScoutCreateBodyFilesItemContentTypeDefault = `text/plain`
export const signalsScoutCreateBodyFilesItemContentTypeMax = 100

export const signalsScoutCreateBodyConfigOneModelMax = 200

export const signalsScoutCreateBodyConfigOneTagsMax = 10

export const signalsScoutCreateBodyConfigOneMcpGatewayServerIdsMax = 100

export const signalsScoutCreateBodyConfigOneRepositoriesItemMax = 255

export const signalsScoutCreateBodyConfigOneRepositoriesMax = 10

export const signalsScoutCreateBodyConfigOneWriteScopesMax = 17

export const signalsScoutCreateBodyConfigOneReportActionsMax = 2

export const signalsScoutCreateBodyConfigOneMaxReportActionsPerDayMin = 0
export const signalsScoutCreateBodyConfigOneMaxReportActionsPerDayMax = 20

export const signalsScoutCreateBodyConfigOneMaxMessagesPerDayMin = 0
export const signalsScoutCreateBodyConfigOneMaxMessagesPerDayMax = 32767

export const signalsScoutCreateBodyConfigOnePrecheckQueryMax = 10000

export const signalsScoutCreateBodyConfigOneRunIntervalMinutesMin = 30
export const signalsScoutCreateBodyConfigOneRunIntervalMinutesMax = 43200

export const signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneChannelMax = 255

export const signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneUsersItemMax = 255

export const signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneUsersItemRegExp = new RegExp(
    '^[UW][A-Z0-9]{4,}\\s\*(\\|.\*)?$'
)
export const signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneUsersMax = 5

export const signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneThreadReportsDefault = true
export const signalsScoutCreateBodyConfigOneRunCronScheduleMax = 100

export const signalsScoutCreateBodySuggestionIdMax = 64

export const SignalsScoutCreateBody = /* @__PURE__ */ zod
    .object({
        display_name: zod
            .string()
            .max(signalsScoutCreateBodyDisplayNameMax)
            .optional()
            .describe(
                "Name shown wherever people identify this scout, written however you want it — spaces, capitalization, and acronyms are kept as typed, and two scouts may share one. It does not change the scout's skill name, which stays its identity, so renaming a scout keeps its schedule, run history, notes, memory, and links. At most 200 characters; blank means the scout has no name of its own and is labelled from its skill name instead."
            ),
        name: zod
            .string()
            .max(signalsScoutCreateBodyNameMax)
            .optional()
            .describe(
                'Optional skill name for the scout — its permanent identifier, containing only lowercase letters, numbers, and hyphens. Omit it and one is generated from `display_name` (`My APM scout` becomes `my-apm-scout`), with a numeric suffix when that name is taken. Pass it to pick the identifier yourself, or to keep a client written before display names working unchanged. The `signals-scout-` prefix is optional.'
            ),
        description: zod
            .string()
            .max(signalsScoutCreateBodyDescriptionMax)
            .describe('Short description of the signal or behavior this scout investigates.'),
        body: zod
            .string()
            .describe(
                'Complete markdown prompt executed on every scout run. Include any project-specific signal names, thresholds, investigation steps, and report criteria here.'
            ),
        files: zod
            .array(
                zod.object({
                    path: zod
                        .string()
                        .max(signalsScoutCreateBodyFilesItemPathMax)
                        .describe(
                            "File path relative to skill root, e.g. 'scripts\/setup.sh' or 'references\/guide.md'."
                        ),
                    content: zod.string().describe('Text content of the file.'),
                    content_type: zod
                        .string()
                        .max(signalsScoutCreateBodyFilesItemContentTypeMax)
                        .default(signalsScoutCreateBodyFilesItemContentTypeDefault)
                        .describe('MIME type of the file content.'),
                })
            )
            .optional()
            .describe('Optional reference files bundled with the scout prompt.'),
        config: zod
            .object({
                model: zod
                    .string()
                    .max(signalsScoutCreateBodyConfigOneModelMax)
                    .nullish()
                    .describe(
                        "Optional model id this scout's runs are pinned to, e.g. `claude-opus-4-5`. Must be one of the platform's agent models; an invalid id is rejected with the available ones listed. Null keeps the default model, chosen by the platform. Early access: the pin can only be set on projects enrolled in the scout model preview, and only takes effect there. Set null to clear it."
                    ),
                custom_image_id: zod
                    .uuid()
                    .nullish()
                    .describe(
                        "ID of a project-shared custom sandbox image this scout's runs start from. Null uses the project's default scout image, or the standard image when no default is set. Only the scout's author or a project admin can change it. Setting an image requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access), since the image can supply agent instructions. An image that is missing or not ready at run time falls back to the standard image."
                    ),
                tags: zod
                    .array(zod.string())
                    .max(signalsScoutCreateBodyConfigOneTagsMax)
                    .optional()
                    .describe(
                        'Free-form labels for grouping the fleet, e.g. `[\"revenue\", \"on-call\"]`. Normalized to lowercase kebab-case (`On Call` and `on_call` both become `on-call`), deduped, and stored sorted; at most 10 tags, each at most 50 characters once normalized. Pass the full desired set — a write replaces the existing tags rather than merging into them. Filter the config list with the `tags` query parameter.'
                    ),
                structured_output_schema: zod
                    .record(zod.string(), zod.unknown())
                    .nullish()
                    .describe(
                        'Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{\"type\": \"object\", \"properties\": {\"verdict\": {\"enum\": [\"good\", \"bad\", \"unsure\"]}, \"reason\": {\"type\": \"string\"}}, \"required\": [\"verdict\", \"reason\"]}`). The root must be `\"type\": \"object\"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout\'s call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.'
                    ),
                mcp_gateway_server_ids: zod
                    .array(zod.uuid())
                    .max(signalsScoutCreateBodyConfigOneMcpGatewayServerIdsMax)
                    .optional()
                    .describe(
                        "MCP gateway servers (by id) this scout's runs may use, chosen from the connections members shared to the whole team. Selection is per scout: an empty list gives the scout no MCP servers. Applies from the scout's next run."
                    ),
                repositories: zod
                    .array(zod.string().max(signalsScoutCreateBodyConfigOneRepositoriesItemMax))
                    .max(signalsScoutCreateBodyConfigOneRepositoriesMax)
                    .optional()
                    .describe(
                        "GitHub repositories this scout clones into its sandbox, each in `organization\/repo` format. Set them for a scout that reads code, so it can search the tree and run the project's own tests instead of reading files one API call at a time. Empty (the default) leaves the sandbox without a checkout. The scout's GitHub access stays read-only either way, so a repository listed here is never writable from a run. At most 10, each reachable through the project's GitHub connection. Applies from the scout's next run."
                    ),
                write_scopes: zod
                    .array(zod.string())
                    .max(signalsScoutCreateBodyConfigOneWriteScopesMax)
                    .optional()
                    .describe(
                        "Write access granted to this one scout, as scope strings. The grantable set is `account_note:write`, `alert:write`, `annotation:write`, `canvas:write`, `customer_task:write`, `dashboard:write`, `event_definition:write`, `experiment:write`, `feature_request:write`, `hog_flow_proposal:write`, `insight:write`, `llm_skill:write`, `notebook:write`, `replay_scanner:write`, `ticket:write`, `warehouse_table:write`, `warehouse_view:write`. A new scout starts with `notebook:write` when this field is omitted. Empty means the scout reads the project and writes only its findings and its own memory. Each scope is project-wide, so a scout holding `dashboard:write` can change any dashboard in the project, not only ones it made. `ticket:write` lets the scout update tickets, manage saved views, and add private notes. Scouts cannot send public replies, compose emails, change existing notes, or change customer identity fields. Ticket changes can start workflows that message customers. `event_definition:write` lets the scout change the tags on event definitions and nothing else. `account_note:write` lets the scout write and retag notes on Customer analytics accounts. Its notes are always tagged `scout` and with its skill name, and the account notes API refuses its deletes. Account notes are also notebooks, so `notebook:write` can still edit or trash one. Grant only what this scout maintains. Only the person the scout's runs act as (whoever authored it) or a project admin can set it, and a scoped API key must itself carry each scope it grants. A dry run (`emit=false`) never holds the grant, and a run that acts as a project member other than the author holds only the default scopes. Applies from the scout's next run."
                    ),
                report_actions: zod
                    .array(zod.string())
                    .max(signalsScoutCreateBodyConfigOneReportActionsMax)
                    .optional()
                    .describe(
                        "Report actions this scout may start on inbox reports, from `make_it_green` and `resolve_conflicts`. Empty by default. A scout cannot send its own message with an action. Each action starts an agent run with the full access of the person the scout's runs act as, so only that person can add one. A project admin can remove one. A scoped API key needs `inbox:write` and `task:write`. A dry run never holds the grant. Applies from the scout's next run."
                    ),
                max_report_actions_per_day: zod
                    .number()
                    .min(signalsScoutCreateBodyConfigOneMaxReportActionsPerDayMin)
                    .max(signalsScoutCreateBodyConfigOneMaxReportActionsPerDayMax)
                    .optional()
                    .describe(
                        "Report actions this scout may start per rolling 24 hours, across all its runs. Defaults to 3. Only the person the scout's runs act as can raise it. A project admin can lower it."
                    ),
                max_messages_per_day: zod
                    .number()
                    .min(signalsScoutCreateBodyConfigOneMaxMessagesPerDayMin)
                    .max(signalsScoutCreateBodyConfigOneMaxMessagesPerDayMax)
                    .nullish()
                    .describe(
                        'Messages this scout may send in any 24 hours. Null uses the project default, 0 stops sending. At most the project ceiling. Changing it needs skill editor access.'
                    ),
                lifecycle_locked: zod
                    .boolean()
                    .optional()
                    .describe(
                        "Opt-in guard on this scout's lifecycle. Off by default, so anyone with scout write access may pause, resume, switch the scout to dry run, or delete it. On, only the person the scout's runs act as or a project admin may do any of those, or change this flag. Use it on a scout whose output people depend on: `signal_scout:write` is a project-wide scope held by people and by unattended agents alike, and a resume has to pass the project's enabled-scout maximum that a pause does not, so a bulk pause is not undone in one step. The lock never stops an automatic pause, such as the inactivity sweep or the repeated-failure breaker."
                    ),
                allowed_mcp_tools: zod
                    .array(zod.string())
                    .nullish()
                    .describe(
                        'Exact MCP tool names selected for this scout, excluding its built-in run context tools. Null means no tool restriction; an empty list selects no additional tools. Write access is derived from selected write tools. Clearing to null preserves the last write scopes. Send this field or tool_preset, never both. Requires the scouts-tool-access feature flag.'
                    ),
                tool_preset: zod
                    .enum(['read_only', 'support_notes'])
                    .describe('\* `read_only` - Read only\n\* `support_notes` - Support notes')
                    .optional()
                    .describe(
                        'Expand this named preset into a saved tool list. Later preset changes do not alter the saved list. Send this field or allowed_mcp_tools, never both. Requires the scouts-tool-access feature flag.\n\n\* `read_only` - Read only\n\* `support_notes` - Support notes'
                    ),
                precheck_query: zod
                    .string()
                    .max(signalsScoutCreateBodyConfigOnePrecheckQueryMax)
                    .nullish()
                    .describe(
                        "Optional HogQL `SELECT` a scheduled run evaluates before it starts. When it returns no rows, or one row with one false value (`false`, `0`, null or empty), the run is skipped: no sandbox, no model call, and no run row. Any other result starts the run, and the scout reads the rows. A query error also starts the run. Use `{since}` (the start of the last run that ran, or when the scout was created) and `{now}` to look only at what is new, e.g. `SELECT count() FROM events WHERE event = '$exception' AND timestamp > {since}`. To run at least once a week however quiet it is, add `OR {since} < {now} - INTERVAL 7 DAY` to the condition. Only scheduled runs evaluate it: a manual or workflow run always starts. `{interval_minutes}` is the gap between two scheduled runs, so a backstop can follow the schedule: `{since} < {now} - toIntervalMinute(greatest(1440, 2 \* {interval_minutes}))` runs at least daily and never more often than every two intervals. The query stops after 10 seconds and reads at most 50 rows. Try a query with `scout-config-precheck-test` before you save it. Null or blank uses the default pre-check the scout's skill ships, if any. To turn every pre-check off, set `precheck_disabled`."
                    ),
                enabled: zod
                    .boolean()
                    .optional()
                    .describe('Whether this scout runs on its schedule. Defaults to true.'),
                emit: zod
                    .boolean()
                    .optional()
                    .describe(
                        'Whether the scout writes findings to the inbox. False = dry-run: it runs and logs but emits nothing. Defaults to true.'
                    ),
                run_interval_minutes: zod
                    .number()
                    .min(signalsScoutCreateBodyConfigOneRunIntervalMinutesMin)
                    .max(signalsScoutCreateBodyConfigOneRunIntervalMinutesMax)
                    .optional()
                    .describe('Minutes between runs (30–43200). Defaults to 1440 (every 24 hours).'),
                output_destinations: zod
                    .object({
                        slack: zod
                            .union([
                                zod.object({
                                    integration_id: zod
                                        .number()
                                        .min(1)
                                        .describe(
                                            "ID of the Slack integration whose bot posts this scout's findings and reports."
                                        ),
                                    channel: zod
                                        .string()
                                        .max(signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneChannelMax)
                                        .nullish()
                                        .describe(
                                            "Slack channel target in the channel picker's `channel_id|#channel-name` format. Null while choosing a channel; no messages are sent until a channel or user is set."
                                        ),
                                    users: zod
                                        .array(
                                            zod
                                                .string()
                                                .max(
                                                    signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneUsersItemMax
                                                )
                                                .regex(
                                                    signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneUsersItemRegExp
                                                )
                                        )
                                        .min(1)
                                        .max(signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneUsersMax)
                                        .nullish()
                                        .describe(
                                            'Slack members to send output to as direct messages, each in `member_id|@display-name` format (a bare member ID like `U0123ABC456` also works). Each member gets their own DM from the PostHog app; at most 5. Set either this or `channel`, not both. Useful for personal scouts where a DM beats a channel.'
                                        ),
                                    thread_reports: zod
                                        .boolean()
                                        .default(
                                            signalsScoutCreateBodyConfigOneOutputDestinationsOneSlackOneThreadReportsDefault
                                        )
                                        .describe(
                                            "When true, post a report as a thread: a short lead in the channel and the rest split into replies at the summary's section labels, which can be Markdown headings or bold labels. Keeps a long summary from being clipped at Slack's section limit. On by default; set it false to post a single message, which can truncate a long summary. It does not change how findings post."
                                        ),
                                }),
                                zod.null(),
                            ])
                            .optional()
                            .describe(
                                'Slack destination for each emitted scout finding or report. Null or omitted disables Slack delivery.'
                            ),
                        webhook: zod
                            .union([
                                zod.object({
                                    hog_function_id: zod
                                        .string()
                                        .describe(
                                            "Id of the CDP destination delivering this scout's reports. Set by the product that provisioned it, so it can find that destination again to update or remove it."
                                        ),
                                }),
                                zod.null(),
                            ])
                            .optional()
                            .describe(
                                "The CDP destination another product provisioned for this scout's reports. Null or omitted means no webhook. Unlike Slack, Signals does not deliver this itself: the reference lives here so the owning product can manage the destination's lifecycle."
                            ),
                        inbox: zod
                            .boolean()
                            .optional()
                            .describe(
                                "Whether this scout's reports appear in the shared inbox. Defaults to true. Set false to keep the reports this scout authors out of the inbox and its Slack notifications, for example for a digest scout read in Slack. Reports this scout only edits are not affected. An update that omits this key keeps the stored value."
                            ),
                    })
                    .optional()
                    .describe('Destinations that receive each finding or report this scout emits. Empty by default.'),
                network_access: zod
                    .enum(['trusted', 'full'])
                    .describe('\* `trusted` - Trusted domains only\n\* `full` - Full')
                    .optional()
                    .describe(
                        "What the scout's sandbox can reach over the network while it runs. Defaults to `trusted`, the platform's trusted-domain allowlist (PostHog, GitHub, common package registries). Set `full` to let this scout reach any site, for skills that read external sources such as documentation or papers.\n\n\* `trusted` - Trusted domains only\n\* `full` - Full"
                    ),
                auto_pause_exempt: zod
                    .boolean()
                    .optional()
                    .describe(
                        'Exempt this scout from the inactivity pause, which otherwise switches off a scout that goes a fortnight without surfacing anything anyone engages with. Set it on watchdog scouts whose value is staying quiet. Defaults to false.'
                    ),
                run_cron_schedule: zod
                    .string()
                    .max(signalsScoutCreateBodyConfigOneRunCronScheduleMax)
                    .nullish()
                    .describe(
                        "Optional five-field cron expression, e.g. '30 9 \* \* \*' (daily at 09:30), '0 9,17 \* \* \*' (twice daily), or '0 9 \* \* 1-5' (weekday mornings). Evaluated in the project timezone. Takes precedence over `run_interval_minutes`; occurrences must be at least 30 minutes apart."
                    ),
            })
            .describe('Schedule, enablement, and delivery options accepted while creating a scout.')
            .optional()
            .describe(
                'Optional schedule, enablement, dry-run posture, and delivery settings. Defaults to an enabled, emitting scout on the daily interval with no external destination.'
            ),
        suggestion_id: zod
            .string()
            .max(signalsScoutCreateBodySuggestionIdMax)
            .optional()
            .describe(
                "Optional id of the suggestion this scout was created from. The suggestion then stops being offered on this project. An id this project's batch does not hold is ignored."
            ),
    })
    .describe('Create a runnable custom scout and its config in one atomic request.')

/**
 * Create and run a cloud task for one of the fixed scout chat templates (suggest a scout, fleet overview, recent signals). The prompt is server-owned; an `author_scout` chat can carry the user's request, which the server fences inside that prompt, or the Slack channels picked in the Slack channel scout form. The response carries the task id to navigate to.
 * @summary Start a scout chat task
 */
export const signalsScoutChatTasksCreateBodySuggestionIdMax = 64

export const signalsScoutChatTasksCreateBodyUserPromptMax = 2000

export const signalsScoutChatTasksCreateBodySlackChannelsOneChannelIdsItemMax = 64

export const signalsScoutChatTasksCreateBodySlackChannelsOneChannelIdsMax = 20

export const signalsScoutChatTasksCreateBodySlackChannelsOneSteerMax = 4000

export const signalsScoutChatTasksCreateBodySlackChannelsOneDisplayNameMax = 200

export const signalsScoutChatTasksCreateBodySlackChannelsOneRunCronScheduleMax = 100

export const signalsScoutChatTasksCreateBodySlackChannelsOneRunCronScheduleRegExp = new RegExp('^[0-9\*\/,\\- ]+$')

export const SignalsScoutChatTasksCreateBody = /* @__PURE__ */ zod.object({
    chat_type: zod
        .enum(['author_scout', 'fleet_overview', 'recent_signals'])
        .describe(
            '\* `author_scout` - author_scout\n\* `fleet_overview` - fleet_overview\n\* `recent_signals` - recent_signals'
        )
        .describe(
            'Which scout chat to start: `author_scout` (guided scout authoring), `fleet_overview` (health of the scout fleet), or `recent_signals` (walk through recently emitted signals). The prompt template is owned server-side.\n\n\* `author_scout` - author_scout\n\* `fleet_overview` - fleet_overview\n\* `recent_signals` - recent_signals'
        ),
    suggestion_id: zod
        .string()
        .max(signalsScoutChatTasksCreateBodySuggestionIdMax)
        .optional()
        .describe(
            "Optional id of a suggestion from this project's scout suggestion batch. The chat then opens on that draft instead of scanning from scratch. `author_scout` only."
        ),
    user_prompt: zod
        .string()
        .max(signalsScoutChatTasksCreateBodyUserPromptMax)
        .optional()
        .describe(
            "Optional description, in the user's own words, of what the new scout should watch. The chat then opens on this request instead of asking from scratch. `author_scout` only, and not together with `suggestion_id`."
        ),
    slack_channels: zod
        .object({
            source_id: zod.uuid().describe('Id of the Slack data warehouse source the scout reads.'),
            channel_ids: zod
                .array(zod.string().max(signalsScoutChatTasksCreateBodySlackChannelsOneChannelIdsItemMax))
                .min(1)
                .max(signalsScoutChatTasksCreateBodySlackChannelsOneChannelIdsMax)
                .describe(
                    'Ids of the channels the scout reads, at most 20. Every channel must already have synced its message table.'
                ),
            steer: zod
                .string()
                .max(signalsScoutChatTasksCreateBodySlackChannelsOneSteerMax)
                .optional()
                .describe("What the person typed in the form's 'What to look for' field, if anything."),
            display_name: zod
                .string()
                .max(signalsScoutChatTasksCreateBodySlackChannelsOneDisplayNameMax)
                .optional()
                .describe('The scout name the person typed in the form, if any.'),
            run_cron_schedule: zod
                .string()
                .max(signalsScoutChatTasksCreateBodySlackChannelsOneRunCronScheduleMax)
                .regex(signalsScoutChatTasksCreateBodySlackChannelsOneRunCronScheduleRegExp)
                .nullish()
                .describe(
                    'The schedule picked in the form, as a five-field cron expression. Null for the daily default.'
                ),
        })
        .optional()
        .describe(
            'Optional Slack source and channels from the Slack channel scout form. The chat then samples recent messages in those channels, drafts the scout with the user, and creates it with the Slack source as owner. `author_scout` only, and not together with `suggestion_id` or `user_prompt`.'
        ),
})

/**
 * Register the config for a skill immediately, without waiting for the coordinator to auto-register it — and the way to make a skill without the `signals-scout-` prefix a scout at all. The same call can optionally set `run_interval_minutes`, a cron `run_cron_schedule`, `enabled`, `emit`, `network_access`, and output destinations. The skill must already exist on this project. Upsert: if a config already exists for the skill, the provided fields are applied to it. Registering puts the skill's body on the schedule as the scout's prompt, so this call needs `llm_skill:write` and editor access to skills on top of `signal_scout:write`, like creating a scout.
 * @summary Create a scout config
 */
export const signalsScoutConfigCreateBodyModelMax = 200

export const signalsScoutConfigCreateBodyTagsMax = 10

export const signalsScoutConfigCreateBodyMcpGatewayServerIdsMax = 100

export const signalsScoutConfigCreateBodyRepositoriesItemMax = 255

export const signalsScoutConfigCreateBodyRepositoriesMax = 10

export const signalsScoutConfigCreateBodyWriteScopesMax = 17

export const signalsScoutConfigCreateBodyReportActionsMax = 2

export const signalsScoutConfigCreateBodyMaxReportActionsPerDayMin = 0
export const signalsScoutConfigCreateBodyMaxReportActionsPerDayMax = 20

export const signalsScoutConfigCreateBodyMaxMessagesPerDayMin = 0
export const signalsScoutConfigCreateBodyMaxMessagesPerDayMax = 32767

export const signalsScoutConfigCreateBodyPrecheckQueryMax = 10000

export const signalsScoutConfigCreateBodyRunIntervalMinutesMin = 30
export const signalsScoutConfigCreateBodyRunIntervalMinutesMax = 43200

export const signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneChannelMax = 255

export const signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneUsersItemMax = 255

export const signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneUsersItemRegExp = new RegExp(
    '^[UW][A-Z0-9]{4,}\\s\*(\\|.\*)?$'
)
export const signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneUsersMax = 5

export const signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneThreadReportsDefault = true
export const signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemKeyMax = 64

export const signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemKeyRegExp = new RegExp(
    '^[a-z0-9]+(?:-[a-z0-9]+)\*$'
)
export const signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemWhenMax = 300

export const signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemToItemUserMax = 255

export const signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemToItemChannelMax = 255

export const signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemToMax = 5

export const signalsScoutConfigCreateBodyOutputDestinationsOneMessagesMax = 10

export const signalsScoutConfigCreateBodyRunCronScheduleMax = 100

export const signalsScoutConfigCreateBodyDisplayNameMax = 200

export const signalsScoutConfigCreateBodySkillNameMax = 200

export const SignalsScoutConfigCreateBody = /* @__PURE__ */ zod
    .object({
        model: zod
            .string()
            .max(signalsScoutConfigCreateBodyModelMax)
            .nullish()
            .describe(
                "Optional model id this scout's runs are pinned to, e.g. `claude-opus-4-5`. Must be one of the platform's agent models; an invalid id is rejected with the available ones listed. Null keeps the default model, chosen by the platform. Early access: the pin can only be set on projects enrolled in the scout model preview, and only takes effect there. Set null to clear it."
            ),
        custom_image_id: zod
            .uuid()
            .nullish()
            .describe(
                "ID of a project-shared custom sandbox image this scout's runs start from. Null uses the project's default scout image, or the standard image when no default is set. Only the scout's author or a project admin can change it. Setting an image requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access), since the image can supply agent instructions. An image that is missing or not ready at run time falls back to the standard image."
            ),
        tags: zod
            .array(zod.string())
            .max(signalsScoutConfigCreateBodyTagsMax)
            .optional()
            .describe(
                'Free-form labels for grouping the fleet, e.g. `[\"revenue\", \"on-call\"]`. Normalized to lowercase kebab-case (`On Call` and `on_call` both become `on-call`), deduped, and stored sorted; at most 10 tags, each at most 50 characters once normalized. Pass the full desired set — a write replaces the existing tags rather than merging into them. Filter the config list with the `tags` query parameter.'
            ),
        structured_output_schema: zod
            .record(zod.string(), zod.unknown())
            .nullish()
            .describe(
                'Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{\"type\": \"object\", \"properties\": {\"verdict\": {\"enum\": [\"good\", \"bad\", \"unsure\"]}, \"reason\": {\"type\": \"string\"}}, \"required\": [\"verdict\", \"reason\"]}`). The root must be `\"type\": \"object\"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout\'s call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.'
            ),
        mcp_gateway_server_ids: zod
            .array(zod.uuid())
            .max(signalsScoutConfigCreateBodyMcpGatewayServerIdsMax)
            .optional()
            .describe(
                "MCP gateway servers (by id) this scout's runs may use, chosen from the connections members shared to the whole team. Selection is per scout: an empty list gives the scout no MCP servers. Applies from the scout's next run."
            ),
        repositories: zod
            .array(zod.string().max(signalsScoutConfigCreateBodyRepositoriesItemMax))
            .max(signalsScoutConfigCreateBodyRepositoriesMax)
            .optional()
            .describe(
                "GitHub repositories this scout clones into its sandbox, each in `organization\/repo` format. Set them for a scout that reads code, so it can search the tree and run the project's own tests instead of reading files one API call at a time. Empty (the default) leaves the sandbox without a checkout. The scout's GitHub access stays read-only either way, so a repository listed here is never writable from a run. At most 10, each reachable through the project's GitHub connection. Applies from the scout's next run."
            ),
        write_scopes: zod
            .array(zod.string())
            .max(signalsScoutConfigCreateBodyWriteScopesMax)
            .optional()
            .describe(
                "Write access granted to this one scout, as scope strings. The grantable set is `account_note:write`, `alert:write`, `annotation:write`, `canvas:write`, `customer_task:write`, `dashboard:write`, `event_definition:write`, `experiment:write`, `feature_request:write`, `hog_flow_proposal:write`, `insight:write`, `llm_skill:write`, `notebook:write`, `replay_scanner:write`, `ticket:write`, `warehouse_table:write`, `warehouse_view:write`. A new scout starts with `notebook:write` when this field is omitted. Empty means the scout reads the project and writes only its findings and its own memory. Each scope is project-wide, so a scout holding `dashboard:write` can change any dashboard in the project, not only ones it made. `ticket:write` lets the scout update tickets, manage saved views, and add private notes. Scouts cannot send public replies, compose emails, change existing notes, or change customer identity fields. Ticket changes can start workflows that message customers. `event_definition:write` lets the scout change the tags on event definitions and nothing else. `account_note:write` lets the scout write and retag notes on Customer analytics accounts. Its notes are always tagged `scout` and with its skill name, and the account notes API refuses its deletes. Account notes are also notebooks, so `notebook:write` can still edit or trash one. Grant only what this scout maintains. Only the person the scout's runs act as (whoever authored it) or a project admin can set it, and a scoped API key must itself carry each scope it grants. A dry run (`emit=false`) never holds the grant, and a run that acts as a project member other than the author holds only the default scopes. Applies from the scout's next run."
            ),
        report_actions: zod
            .array(zod.string())
            .max(signalsScoutConfigCreateBodyReportActionsMax)
            .optional()
            .describe(
                "Report actions this scout may start on inbox reports, from `make_it_green` and `resolve_conflicts`. Empty by default. A scout cannot send its own message with an action. Each action starts an agent run with the full access of the person the scout's runs act as, so only that person can add one. A project admin can remove one. A scoped API key needs `inbox:write` and `task:write`. A dry run never holds the grant. Applies from the scout's next run."
            ),
        max_report_actions_per_day: zod
            .number()
            .min(signalsScoutConfigCreateBodyMaxReportActionsPerDayMin)
            .max(signalsScoutConfigCreateBodyMaxReportActionsPerDayMax)
            .optional()
            .describe(
                "Report actions this scout may start per rolling 24 hours, across all its runs. Defaults to 3. Only the person the scout's runs act as can raise it. A project admin can lower it."
            ),
        max_messages_per_day: zod
            .number()
            .min(signalsScoutConfigCreateBodyMaxMessagesPerDayMin)
            .max(signalsScoutConfigCreateBodyMaxMessagesPerDayMax)
            .nullish()
            .describe(
                'Messages this scout may send in any 24 hours. Null uses the project default, 0 stops sending. At most the project ceiling. Changing it needs skill editor access.'
            ),
        lifecycle_locked: zod
            .boolean()
            .optional()
            .describe(
                "Opt-in guard on this scout's lifecycle. Off by default, so anyone with scout write access may pause, resume, switch the scout to dry run, or delete it. On, only the person the scout's runs act as or a project admin may do any of those, or change this flag. Use it on a scout whose output people depend on: `signal_scout:write` is a project-wide scope held by people and by unattended agents alike, and a resume has to pass the project's enabled-scout maximum that a pause does not, so a bulk pause is not undone in one step. The lock never stops an automatic pause, such as the inactivity sweep or the repeated-failure breaker."
            ),
        allowed_mcp_tools: zod
            .array(zod.string())
            .nullish()
            .describe(
                'Exact MCP tool names selected for this scout, excluding its built-in run context tools. Null means no tool restriction; an empty list selects no additional tools. Write access is derived from selected write tools. Clearing to null preserves the last write scopes. Send this field or tool_preset, never both. Requires the scouts-tool-access feature flag.'
            ),
        tool_preset: zod
            .enum(['read_only', 'support_notes'])
            .describe('\* `read_only` - Read only\n\* `support_notes` - Support notes')
            .optional()
            .describe(
                'Expand this named preset into a saved tool list. Later preset changes do not alter the saved list. Send this field or allowed_mcp_tools, never both. Requires the scouts-tool-access feature flag.\n\n\* `read_only` - Read only\n\* `support_notes` - Support notes'
            ),
        precheck_query: zod
            .string()
            .max(signalsScoutConfigCreateBodyPrecheckQueryMax)
            .nullish()
            .describe(
                "Optional HogQL `SELECT` a scheduled run evaluates before it starts. When it returns no rows, or one row with one false value (`false`, `0`, null or empty), the run is skipped: no sandbox, no model call, and no run row. Any other result starts the run, and the scout reads the rows. A query error also starts the run. Use `{since}` (the start of the last run that ran, or when the scout was created) and `{now}` to look only at what is new, e.g. `SELECT count() FROM events WHERE event = '$exception' AND timestamp > {since}`. To run at least once a week however quiet it is, add `OR {since} < {now} - INTERVAL 7 DAY` to the condition. Only scheduled runs evaluate it: a manual or workflow run always starts. `{interval_minutes}` is the gap between two scheduled runs, so a backstop can follow the schedule: `{since} < {now} - toIntervalMinute(greatest(1440, 2 \* {interval_minutes}))` runs at least daily and never more often than every two intervals. The query stops after 10 seconds and reads at most 50 rows. Try a query with `scout-config-precheck-test` before you save it. Null or blank uses the default pre-check the scout's skill ships, if any. To turn every pre-check off, set `precheck_disabled`."
            ),
        enabled: zod.boolean().optional().describe('Whether this scout runs on its schedule. Defaults to true.'),
        emit: zod
            .boolean()
            .optional()
            .describe(
                'Whether the scout writes findings to the inbox. False = dry-run: it runs and logs but emits nothing. Defaults to true.'
            ),
        run_interval_minutes: zod
            .number()
            .min(signalsScoutConfigCreateBodyRunIntervalMinutesMin)
            .max(signalsScoutConfigCreateBodyRunIntervalMinutesMax)
            .optional()
            .describe('Minutes between runs (30–43200). Defaults to 1440 (every 24 hours).'),
        output_destinations: zod
            .object({
                slack: zod
                    .union([
                        zod.object({
                            integration_id: zod
                                .number()
                                .min(1)
                                .describe(
                                    "ID of the Slack integration whose bot posts this scout's findings and reports."
                                ),
                            channel: zod
                                .string()
                                .max(signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneChannelMax)
                                .nullish()
                                .describe(
                                    "Slack channel target in the channel picker's `channel_id|#channel-name` format. Null while choosing a channel; no messages are sent until a channel or user is set."
                                ),
                            users: zod
                                .array(
                                    zod
                                        .string()
                                        .max(signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneUsersItemMax)
                                        .regex(signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneUsersItemRegExp)
                                )
                                .min(1)
                                .max(signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneUsersMax)
                                .nullish()
                                .describe(
                                    'Slack members to send output to as direct messages, each in `member_id|@display-name` format (a bare member ID like `U0123ABC456` also works). Each member gets their own DM from the PostHog app; at most 5. Set either this or `channel`, not both. Useful for personal scouts where a DM beats a channel.'
                                ),
                            thread_reports: zod
                                .boolean()
                                .default(signalsScoutConfigCreateBodyOutputDestinationsOneSlackOneThreadReportsDefault)
                                .describe(
                                    "When true, post a report as a thread: a short lead in the channel and the rest split into replies at the summary's section labels, which can be Markdown headings or bold labels. Keeps a long summary from being clipped at Slack's section limit. On by default; set it false to post a single message, which can truncate a long summary. It does not change how findings post."
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Slack destination for each emitted scout finding or report. Null or omitted disables Slack delivery.'
                    ),
                webhook: zod
                    .union([
                        zod.object({
                            hog_function_id: zod
                                .string()
                                .describe(
                                    "Id of the CDP destination delivering this scout's reports. Set by the product that provisioned it, so it can find that destination again to update or remove it."
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        "The CDP destination another product provisioned for this scout's reports. Null or omitted means no webhook. Unlike Slack, Signals does not deliver this itself: the reference lives here so the owning product can manage the destination's lifecycle."
                    ),
                inbox: zod
                    .boolean()
                    .optional()
                    .describe(
                        "Whether this scout's reports appear in the shared inbox. Defaults to true. Set false to keep the reports this scout authors out of the inbox and its Slack notifications, for example for a digest scout read in Slack. Reports this scout only edits are not affected. An update that omits this key keeps the stored value."
                    ),
                messages: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .max(signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemKeyMax)
                                .regex(signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemKeyRegExp)
                                .describe('Slug the scout names to send on this route.'),
                            when: zod
                                .string()
                                .max(signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemWhenMax)
                                .describe('When the scout should send, shown in its run prompt.'),
                            to: zod
                                .array(
                                    zod.object({
                                        type: zod
                                            .enum(['slack_dm', 'slack_channel'])
                                            .describe(
                                                '\* `slack_dm` - Slack direct message\n\* `slack_channel` - Slack channel'
                                            ),
                                        user: zod
                                            .string()
                                            .max(
                                                signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemToItemUserMax
                                            )
                                            .optional()
                                            .describe('Slack member ID, for `slack_dm`.'),
                                        channel: zod
                                            .string()
                                            .max(
                                                signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemToItemChannelMax
                                            )
                                            .optional()
                                            .describe('Slack channel ID, for `slack_channel`. Never a shared channel.'),
                                    })
                                )
                                .min(1)
                                .max(signalsScoutConfigCreateBodyOutputDestinationsOneMessagesItemToMax),
                        })
                    )
                    .max(signalsScoutConfigCreateBodyOutputDestinationsOneMessagesMax)
                    .optional()
                    .describe(
                        'Routes the scout may message on, through `slack.integration_id`. Omit to keep, `[]` to clear.'
                    ),
            })
            .describe(
                'Output destinations plus message routes. Only the config create and update paths take routes, so the\nscout and source-product create tools keep their schemas small.'
            )
            .optional()
            .describe('Destinations that receive each finding or report this scout emits. Empty by default.'),
        network_access: zod
            .enum(['trusted', 'full'])
            .describe('\* `trusted` - Trusted domains only\n\* `full` - Full')
            .optional()
            .describe(
                "What the scout's sandbox can reach over the network while it runs. Defaults to `trusted`, the platform's trusted-domain allowlist (PostHog, GitHub, common package registries). Set `full` to let this scout reach any site, for skills that read external sources such as documentation or papers.\n\n\* `trusted` - Trusted domains only\n\* `full` - Full"
            ),
        auto_pause_exempt: zod
            .boolean()
            .optional()
            .describe(
                'Exempt this scout from the inactivity pause, which otherwise switches off a scout that goes a fortnight without surfacing anything anyone engages with. Set it on watchdog scouts whose value is staying quiet. Defaults to false.'
            ),
        run_cron_schedule: zod
            .string()
            .max(signalsScoutConfigCreateBodyRunCronScheduleMax)
            .nullish()
            .describe(
                "Optional five-field cron expression, e.g. '30 9 \* \* \*' (daily at 09:30), '0 9,17 \* \* \*' (twice daily), or '0 9 \* \* 1-5' (weekday mornings). Evaluated in the project timezone. Takes precedence over `run_interval_minutes`; occurrences must be at least 30 minutes apart."
            ),
        display_name: zod
            .string()
            .max(signalsScoutConfigCreateBodyDisplayNameMax)
            .optional()
            .describe(
                "Name shown wherever people identify this scout, written however you want it — spaces, capitalization, and acronyms are kept as typed, and two scouts may share one. It does not change the scout's skill name, which stays its identity, so renaming a scout keeps its schedule, run history, notes, memory, and links. At most 200 characters; blank means the scout has no name of its own and is labelled from its skill name instead."
            ),
        skill_name: zod
            .string()
            .max(signalsScoutConfigCreateBodySkillNameMax)
            .describe(
                'The skill to register a config for. Any valid skill name works — the config row is what makes a skill a scout. The skill must already exist on this project — author it via the skills store first.'
            ),
    })
    .describe(
        'Request body for registering a scout config without waiting for the coordinator tick.\n\nUpsert keyed on `skill_name`: if the coordinator (or a concurrent caller) already\nregistered the row, the provided tunables are applied to it instead.'
    )

/**
 * Tune one scout: change its schedule (rolling `run_interval_minutes`, or a cron `run_cron_schedule` that takes precedence when set), `enabled`, `emit` (dry-run) posture, `network_access` (trusted-domain allowlist vs full access for the scout's sandbox), or output destinations. `skill_name` is fixed. Enabling records `enabled_by` and is activity-logged since it drives spend.
 * @summary Update a scout config
 */
export const signalsScoutConfigUpdateBodyDisplayNameMax = 200

export const signalsScoutConfigUpdateBodyRunIntervalMinutesMin = 30
export const signalsScoutConfigUpdateBodyRunIntervalMinutesMax = 43200

export const signalsScoutConfigUpdateBodyRunCronScheduleMax = 100

export const signalsScoutConfigUpdateBodyOutputDestinationsOneSlackOneChannelMax = 255

export const signalsScoutConfigUpdateBodyOutputDestinationsOneSlackOneUsersItemMax = 255

export const signalsScoutConfigUpdateBodyOutputDestinationsOneSlackOneUsersItemRegExp = new RegExp(
    '^[UW][A-Z0-9]{4,}\\s\*(\\|.\*)?$'
)
export const signalsScoutConfigUpdateBodyOutputDestinationsOneSlackOneUsersMax = 5

export const signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemKeyMax = 64

export const signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemKeyRegExp = new RegExp(
    '^[a-z0-9]+(?:-[a-z0-9]+)\*$'
)
export const signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemWhenMax = 300

export const signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemToItemUserMax = 255

export const signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemToItemChannelMax = 255

export const signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemToMax = 5

export const signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesMax = 10

export const signalsScoutConfigUpdateBodyModelMax = 200

export const signalsScoutConfigUpdateBodyTagsMax = 10

export const signalsScoutConfigUpdateBodyMcpGatewayServerIdsMax = 100

export const signalsScoutConfigUpdateBodyRepositoriesItemMax = 255

export const signalsScoutConfigUpdateBodyRepositoriesMax = 10

export const signalsScoutConfigUpdateBodyWriteScopesMax = 17

export const signalsScoutConfigUpdateBodyReportActionsMax = 2

export const signalsScoutConfigUpdateBodyMaxReportActionsPerDayMin = 0
export const signalsScoutConfigUpdateBodyMaxReportActionsPerDayMax = 20

export const signalsScoutConfigUpdateBodyMaxMessagesPerDayMin = 0
export const signalsScoutConfigUpdateBodyMaxMessagesPerDayMax = 32767

export const signalsScoutConfigUpdateBodySpendLimitUsdMin = 0.01
export const signalsScoutConfigUpdateBodySpendLimitUsdExclusiveMax = 100000000

export const signalsScoutConfigUpdateBodyPrecheckQueryMax = 10000

export const signalsScoutConfigUpdateBodySuggestionIdMax = 64

export const SignalsScoutConfigUpdateBody = /* @__PURE__ */ zod
    .object({
        display_name: zod
            .string()
            .max(signalsScoutConfigUpdateBodyDisplayNameMax)
            .optional()
            .describe(
                "Name shown wherever people identify this scout, written however you want it — spaces, capitalization, and acronyms are kept as typed, and two scouts may share one. It does not change the scout's skill name, which stays its identity, so renaming a scout keeps its schedule, run history, notes, memory, and links. At most 200 characters; blank means the scout has no name of its own and is labelled from its skill name instead."
            ),
        enabled: zod
            .boolean()
            .optional()
            .describe(
                'Whether this scout runs on its schedule. Disabled scouts are skipped by the coordinator. Turning this off records a user pause (`status` becomes `paused_by_user`, which the system never overrides); turning it on resumes the scout from any pause. Only a change of value is a lifecycle action: re-sending the current value leaves the existing status and its ownership untouched.'
            ),
        emit: zod
            .boolean()
            .optional()
            .describe(
                'Whether the scout writes findings to the inbox. False = dry-run: it runs and logs but emits nothing.'
            ),
        run_interval_minutes: zod
            .number()
            .min(signalsScoutConfigUpdateBodyRunIntervalMinutesMin)
            .max(signalsScoutConfigUpdateBodyRunIntervalMinutesMax)
            .optional()
            .describe('Minutes between runs (30–43200). Use 1440 for a daily schedule.'),
        run_cron_schedule: zod
            .string()
            .max(signalsScoutConfigUpdateBodyRunCronScheduleMax)
            .nullish()
            .describe(
                "Optional five-field cron expression, e.g. '30 9 \* \* \*' (daily at 09:30), '0 9,17 \* \* \*' (twice daily), or '0 9 \* \* 1-5' (weekday mornings). Evaluated in the project timezone. Takes precedence over `run_interval_minutes`; occurrences must be at least 30 minutes apart. Set null to return to the rolling interval schedule."
            ),
        output_destinations: zod
            .object({
                slack: zod
                    .union([
                        zod.object({
                            integration_id: zod
                                .number()
                                .min(1)
                                .describe(
                                    "ID of the Slack integration whose bot posts this scout's findings and reports."
                                ),
                            channel: zod
                                .string()
                                .max(signalsScoutConfigUpdateBodyOutputDestinationsOneSlackOneChannelMax)
                                .nullish()
                                .describe(
                                    "Slack channel target in the channel picker's `channel_id|#channel-name` format. Null while choosing a channel; no messages are sent until a channel or user is set."
                                ),
                            users: zod
                                .array(
                                    zod
                                        .string()
                                        .max(signalsScoutConfigUpdateBodyOutputDestinationsOneSlackOneUsersItemMax)
                                        .regex(signalsScoutConfigUpdateBodyOutputDestinationsOneSlackOneUsersItemRegExp)
                                )
                                .min(1)
                                .max(signalsScoutConfigUpdateBodyOutputDestinationsOneSlackOneUsersMax)
                                .nullish()
                                .describe(
                                    'Slack members to send output to as direct messages, each in `member_id|@display-name` format (a bare member ID like `U0123ABC456` also works). Each member gets their own DM from the PostHog app; at most 5. Set either this or `channel`, not both. Useful for personal scouts where a DM beats a channel.'
                                ),
                            thread_reports: zod
                                .boolean()
                                .optional()
                                .describe(
                                    "When true, post a report as a thread: a short lead in the channel and the rest split into replies at the summary's section labels, which can be Markdown headings or bold labels. Keeps a long summary from being clipped at Slack's section limit. On by default; set it false to post a single message, which can truncate a long summary. It does not change how findings post."
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'Slack destination for each emitted scout finding or report. Null or omitted disables Slack delivery.'
                    ),
                webhook: zod
                    .union([
                        zod.object({
                            hog_function_id: zod
                                .string()
                                .describe(
                                    "Id of the CDP destination delivering this scout's reports. Set by the product that provisioned it, so it can find that destination again to update or remove it."
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        "The CDP destination another product provisioned for this scout's reports. Null or omitted means no webhook. Unlike Slack, Signals does not deliver this itself: the reference lives here so the owning product can manage the destination's lifecycle."
                    ),
                inbox: zod
                    .boolean()
                    .optional()
                    .describe(
                        "Whether this scout's reports appear in the shared inbox. Defaults to true. Set false to keep the reports this scout authors out of the inbox and its Slack notifications, for example for a digest scout read in Slack. Reports this scout only edits are not affected. An update that omits this key keeps the stored value."
                    ),
                messages: zod
                    .array(
                        zod.object({
                            key: zod
                                .string()
                                .max(signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemKeyMax)
                                .regex(signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemKeyRegExp)
                                .describe('Slug the scout names to send on this route.'),
                            when: zod
                                .string()
                                .max(signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemWhenMax)
                                .describe('When the scout should send, shown in its run prompt.'),
                            to: zod
                                .array(
                                    zod.object({
                                        type: zod
                                            .enum(['slack_dm', 'slack_channel'])
                                            .describe(
                                                '\* `slack_dm` - Slack direct message\n\* `slack_channel` - Slack channel'
                                            ),
                                        user: zod
                                            .string()
                                            .max(
                                                signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemToItemUserMax
                                            )
                                            .optional()
                                            .describe('Slack member ID, for `slack_dm`.'),
                                        channel: zod
                                            .string()
                                            .max(
                                                signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemToItemChannelMax
                                            )
                                            .optional()
                                            .describe('Slack channel ID, for `slack_channel`. Never a shared channel.'),
                                    })
                                )
                                .min(1)
                                .max(signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesItemToMax),
                        })
                    )
                    .max(signalsScoutConfigUpdateBodyOutputDestinationsOneMessagesMax)
                    .optional()
                    .describe(
                        'Routes the scout may message on, through `slack.integration_id`. Omit to keep, `[]` to clear.'
                    ),
            })
            .describe(
                'Output destinations plus message routes. Only the config create and update paths take routes, so the\nscout and source-product create tools keep their schemas small.'
            )
            .optional()
            .describe(
                'Destinations that receive each finding or report this scout emits. Pass an empty object to disable delivery.'
            ),
        structured_output_schema: zod
            .record(zod.string(), zod.unknown())
            .nullish()
            .describe(
                'Optional JSON Schema (draft 2020-12) describing ONE structured record this scout produces via `scout-record-output` — e.g. a per-report quality judgment (`{\"type\": \"object\", \"properties\": {\"verdict\": {\"enum\": [\"good\", \"bad\", \"unsure\"]}, \"reason\": {\"type\": \"string\"}}, \"required\": [\"verdict\", \"reason\"]}`). The root must be `\"type\": \"object\"`. Setting a schema turns the structured-output channel on: the run prompt renders the schema and every submitted record is validated against it and recorded in the project as a `$scout_structured_output` event, queryable like any event. The channel also requires emit — a dry-run scout has nowhere to record to. Cardinality is the scout\'s call (one record per run, one per judged entity, ...). Null = channel off. Setting a schema requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access) since the scout reads it verbatim in its prompt; clearing it needs only the config write. Records validate against the schema in force when the run was dispatched.'
            ),
        network_access: zod
            .enum(['trusted', 'full'])
            .describe('\* `trusted` - Trusted domains only\n\* `full` - Full')
            .optional()
            .describe(
                "What the scout's sandbox can reach over the network while it runs. `trusted` (the default) restricts runs to the platform's trusted-domain allowlist (PostHog, GitHub, common package registries). Set `full` to let this scout reach any site, for skills that read external sources such as documentation or papers. Applies from the scout's next run.\n\n\* `trusted` - Trusted domains only\n\* `full` - Full"
            ),
        model: zod
            .string()
            .max(signalsScoutConfigUpdateBodyModelMax)
            .nullish()
            .describe(
                "Optional model id this scout's runs are pinned to, e.g. `claude-opus-4-5`. Must be one of the platform's agent models; an invalid id is rejected with the available ones listed. Null keeps the default model, chosen by the platform. Early access: the pin can only be set on projects enrolled in the scout model preview, and only takes effect there. Set null to clear it."
            ),
        custom_image_id: zod
            .uuid()
            .nullish()
            .describe(
                "ID of a project-shared custom sandbox image this scout's runs start from. Null uses the project's default scout image, or the standard image when no default is set. Only the scout's author or a project admin can change it. Setting an image requires skill-authoring authorization (the `llm_skill:write` scope and skill editor access), since the image can supply agent instructions. An image that is missing or not ready at run time falls back to the standard image."
            ),
        auto_pause_exempt: zod
            .boolean()
            .optional()
            .describe(
                'Exempt this scout from the inactivity sweep, meaning both the `ignored` pause and the `no_output` quiet warning. Set it on watchdog scouts whose value is staying quiet.'
            ),
        tags: zod
            .array(zod.string())
            .max(signalsScoutConfigUpdateBodyTagsMax)
            .optional()
            .describe(
                'Free-form labels for grouping the fleet, e.g. `[\"revenue\", \"on-call\"]`. Normalized to lowercase kebab-case (`On Call` and `on_call` both become `on-call`), deduped, and stored sorted; at most 10 tags, each at most 50 characters once normalized. Pass the full desired set — a write replaces the existing tags rather than merging into them. Filter the config list with the `tags` query parameter.'
            ),
        mcp_gateway_server_ids: zod
            .array(zod.uuid())
            .max(signalsScoutConfigUpdateBodyMcpGatewayServerIdsMax)
            .optional()
            .describe(
                "MCP gateway servers (by id) this scout's runs may use, chosen from the connections members shared to the whole team. Selection is per scout: an empty list gives the scout no MCP servers. Applies from the scout's next run."
            ),
        repositories: zod
            .array(zod.string().max(signalsScoutConfigUpdateBodyRepositoriesItemMax))
            .max(signalsScoutConfigUpdateBodyRepositoriesMax)
            .optional()
            .describe(
                "GitHub repositories this scout clones into its sandbox, each in `organization\/repo` format. Set them for a scout that reads code, so it can search the tree and run the project's own tests instead of reading files one API call at a time. Empty (the default) leaves the sandbox without a checkout. The scout's GitHub access stays read-only either way, so a repository listed here is never writable from a run. At most 10, each reachable through the project's GitHub connection. Applies from the scout's next run."
            ),
        write_scopes: zod
            .array(zod.string())
            .max(signalsScoutConfigUpdateBodyWriteScopesMax)
            .optional()
            .describe(
                "Write access granted to this one scout, as scope strings. The grantable set is `account_note:write`, `alert:write`, `annotation:write`, `canvas:write`, `customer_task:write`, `dashboard:write`, `event_definition:write`, `experiment:write`, `feature_request:write`, `hog_flow_proposal:write`, `insight:write`, `llm_skill:write`, `notebook:write`, `replay_scanner:write`, `ticket:write`, `warehouse_table:write`, `warehouse_view:write`. A new scout starts with `notebook:write` when this field is omitted. Empty means the scout reads the project and writes only its findings and its own memory. Each scope is project-wide, so a scout holding `dashboard:write` can change any dashboard in the project, not only ones it made. `ticket:write` lets the scout update tickets, manage saved views, and add private notes. Scouts cannot send public replies, compose emails, change existing notes, or change customer identity fields. Ticket changes can start workflows that message customers. `event_definition:write` lets the scout change the tags on event definitions and nothing else. `account_note:write` lets the scout write and retag notes on Customer analytics accounts. Its notes are always tagged `scout` and with its skill name, and the account notes API refuses its deletes. Account notes are also notebooks, so `notebook:write` can still edit or trash one. Grant only what this scout maintains. Only the person the scout's runs act as (whoever authored it) or a project admin can set it, and a scoped API key must itself carry each scope it grants. A dry run (`emit=false`) never holds the grant, and a run that acts as a project member other than the author holds only the default scopes. Applies from the scout's next run."
            ),
        report_actions: zod
            .array(zod.string())
            .max(signalsScoutConfigUpdateBodyReportActionsMax)
            .optional()
            .describe(
                "Report actions this scout may start on inbox reports, from `make_it_green` and `resolve_conflicts`. Empty by default. A scout cannot send its own message with an action. Each action starts an agent run with the full access of the person the scout's runs act as, so only that person can add one. A project admin can remove one. A scoped API key needs `inbox:write` and `task:write`. A dry run never holds the grant. Applies from the scout's next run."
            ),
        max_report_actions_per_day: zod
            .number()
            .min(signalsScoutConfigUpdateBodyMaxReportActionsPerDayMin)
            .max(signalsScoutConfigUpdateBodyMaxReportActionsPerDayMax)
            .optional()
            .describe(
                "Report actions this scout may start per rolling 24 hours, across all its runs. Defaults to 3. Only the person the scout's runs act as can raise it. A project admin can lower it."
            ),
        max_messages_per_day: zod
            .number()
            .min(signalsScoutConfigUpdateBodyMaxMessagesPerDayMin)
            .max(signalsScoutConfigUpdateBodyMaxMessagesPerDayMax)
            .nullish()
            .describe(
                'Messages this scout may send in any 24 hours. Null uses the project default, 0 stops sending. At most the project ceiling. Changing it needs skill editor access.'
            ),
        spend_limit_usd: zod
            .number()
            .min(signalsScoutConfigUpdateBodySpendLimitUsdMin)
            .lt(signalsScoutConfigUpdateBodySpendLimitUsdExclusiveMax)
            .nullish()
            .describe(
                'The most this scout may spend in its window, in USD. Null means no limit. The limit is soft: it is checked before each run starts, so one run can take the scout over it. Set it together with `spend_limit_window`, or set both to null.'
            ),
        spend_limit_window: zod
            .union([
                zod.enum(['day', 'week', 'month']).describe('\* `day` - Day\n\* `week` - Week\n\* `month` - Month'),
                zod.null(),
            ])
            .optional()
            .describe(
                'The rolling window `spend_limit_usd` covers: `day` (the last 24 hours), `week` (the last 7 days), or `month` (the last 30 days). Set it together with `spend_limit_usd`, or set both to null.\n\n\* `day` - Day\n\* `week` - Week\n\* `month` - Month'
            ),
        precheck_query: zod
            .string()
            .max(signalsScoutConfigUpdateBodyPrecheckQueryMax)
            .nullish()
            .describe(
                "Optional HogQL `SELECT` a scheduled run evaluates before it starts. When it returns no rows, or one row with one false value (`false`, `0`, null or empty), the run is skipped: no sandbox, no model call, and no run row. Any other result starts the run, and the scout reads the rows. A query error also starts the run. Use `{since}` (the start of the last run that ran, or when the scout was created) and `{now}` to look only at what is new, e.g. `SELECT count() FROM events WHERE event = '$exception' AND timestamp > {since}`. To run at least once a week however quiet it is, add `OR {since} < {now} - INTERVAL 7 DAY` to the condition. Only scheduled runs evaluate it: a manual or workflow run always starts. `{interval_minutes}` is the gap between two scheduled runs, so a backstop can follow the schedule: `{since} < {now} - toIntervalMinute(greatest(1440, 2 \* {interval_minutes}))` runs at least daily and never more often than every two intervals. The query stops after 10 seconds and reads at most 50 rows. Try a query with `scout-config-precheck-test` before you save it. Null or blank uses the default pre-check the scout's skill ships, if any. To turn every pre-check off, set `precheck_disabled`."
            ),
        precheck_disabled: zod
            .boolean()
            .optional()
            .describe(
                'True turns off the pre-check, both `precheck_query` and the default the skill ships, so every scheduled run starts. False (the default) uses `precheck_query`, or the skill default when that is null.'
            ),
        suggestion_id: zod
            .string()
            .max(signalsScoutConfigUpdateBodySuggestionIdMax)
            .optional()
            .describe(
                "Optional id of the canonical scout suggestion this request turns on. It records that the scout came from that suggestion. An id this project's batch does not hold is ignored."
            ),
        lifecycle_locked: zod
            .boolean()
            .optional()
            .describe(
                "Opt-in guard on this scout's lifecycle. Off by default, so anyone with scout write access may pause, resume, switch the scout to dry run, or delete it. On, only the person the scout's runs act as or a project admin may do any of those, or change this flag. Use it on a scout whose output people depend on: `signal_scout:write` is a project-wide scope held by people and by unattended agents alike, and a resume has to pass the project's enabled-scout maximum that a pause does not, so a bulk pause is not undone in one step. The lock never stops an automatic pause, such as the inactivity sweep or the repeated-failure breaker."
            ),
        allowed_mcp_tools: zod
            .array(zod.string())
            .nullish()
            .describe(
                'Exact MCP tool names selected for this scout, excluding its built-in run context tools. Null means no tool restriction; an empty list selects no additional tools. Write access is derived from selected write tools. Clearing to null preserves the last write scopes. Send this field or tool_preset, never both. Requires the scouts-tool-access feature flag.'
            ),
        tool_preset: zod
            .enum(['read_only', 'support_notes'])
            .describe('\* `read_only` - Read only\n\* `support_notes` - Support notes')
            .optional()
            .describe(
                'Expand this named preset into a saved tool list. Later preset changes do not alter the saved list. Send this field or allowed_mcp_tools, never both. Requires the scouts-tool-access feature flag.\n\n\* `read_only` - Read only\n\* `support_notes` - Support notes'
            ),
    })
    .describe('Editable display name, schedule, enablement, and emit posture for one scout config.')

/**
 * Run a scout's pre-check query once and return its rows, without starting a run and without saving anything. The query gets the same `{since}` and `{now}` values the next scheduled run would get, so the result says whether that run would start or skip. Pass `precheck_query` to try a query before you save it, or omit it to try the effective one: the saved query, or the default the scout's skill ships. A query error comes back in the `error` field with a 200, because a scheduled run treats it as a reason to run.
 * @summary Test a scout pre-check
 */
export const signalsScoutConfigPrecheckTestBodyPrecheckQueryMax = 10000

export const SignalsScoutConfigPrecheckTestBody = /* @__PURE__ */ zod.object({
    precheck_query: zod
        .string()
        .max(signalsScoutConfigPrecheckTestBodyPrecheckQueryMax)
        .nullish()
        .describe(
            "HogQL `SELECT` to try, with the same `{since}`, `{now}` and `{interval_minutes}` placeholders a saved pre-check gets. Omit it, or pass null or blank, to try the scout's effective query: its own `precheck_query`, or the default its skill ships."
        ),
})

/**
 * Dispatch one on-demand run of this scout immediately, regardless of its schedule. Useful to test a scout right after authoring it, or to refresh its findings on demand. The run executes asynchronously on the worker and inherits every guard the scheduled path has: it is forbidden if scouts are not enabled for the project (403), and skipped if self-driving is paused at the project's pull request limit, or the project is over its daily report limit or daily run budget (429), or a run for this scout is already in progress (409). A manual run counts against the same daily run budget as scheduled runs, so repeated manual runs of the same scout can exhaust the project's daily allowance. A manual run does not change the scout's schedule or `last_run_at`. A disabled scout can still be run this way (to test before enabling). Pass an optional `note` to steer this one run without leaving a scout note that would steer every later run too. Returns immediately with the workflow id: poll the scout's runs for the result.
 * @summary Run a scout now
 */
export const signalsScoutConfigRunBodyNoteMax = 1000

export const SignalsScoutConfigRunBody = /* @__PURE__ */ zod
    .object({
        note: zod
            .string()
            .max(signalsScoutConfigRunBodyNoteMax)
            .optional()
            .describe(
                "Optional steering for this run only, such as 'focus on the checkout regression' or 'skip the staging traffic today'. The agent reads it alongside the scout's durable notes and weighs it the same way: it directs attention, it never forces a finding. Use it instead of leaving a scout note that would also steer every later scheduled run. The note is kept on the run for history and is never read by another run. Because the agent reads it verbatim while holding privileged tools, a run that carries one needs `llm_skill:write` on top of `signal_scout:write`, plus editor access to skills, the same bar as leaving a note."
            ),
    })
    .describe(
        'Request body for an on-demand (`run now`) scout dispatch.\n\nEvery field is optional: a plain trigger sends no body at all.'
    )

/**
 * Run a prompt, model, or effort variant against live data with private memory and report capture.
 * @summary Run a private scout variant
 */
export const signalsScoutConfigTrialBodyVariantMax = 100

export const signalsScoutConfigTrialBodySkillBodyMax = 100000

export const signalsScoutConfigTrialBodyModelMax = 200

export const signalsScoutConfigTrialBodyReasoningEffortMax = 20

export const signalsScoutConfigTrialBodyNoteMax = 1000

export const SignalsScoutConfigTrialBody = /* @__PURE__ */ zod.object({
    launch_id: zod.uuid().describe('Unique launch ID. Reuse it only when retrying this exact request.'),
    context_id: zod.uuid().optional().describe('Saved starting context from a previous launch in this comparison.'),
    variant: zod
        .string()
        .max(signalsScoutConfigTrialBodyVariantMax)
        .optional()
        .describe('Operator label for this variant.'),
    skill_body: zod
        .string()
        .max(signalsScoutConfigTrialBodySkillBodyMax)
        .optional()
        .describe('Replacement skill body for this run. Supporting files and tool permissions stay pinned.'),
    model: zod.string().max(signalsScoutConfigTrialBodyModelMax).optional().describe('Model identifier for this run.'),
    reasoning_effort: zod
        .string()
        .max(signalsScoutConfigTrialBodyReasoningEffortMax)
        .optional()
        .describe(
            'Reasoning effort supported by the selected model. Required when the saved source has no pinned effort.'
        ),
    note: zod
        .string()
        .max(signalsScoutConfigTrialBodyNoteMax)
        .optional()
        .describe('Common investigation note, saved before applying any variant overrides.'),
})

/**
 * Freeze variants and the reviewed rubric, then run scouts and judge their results in the background.
 * @summary Run and judge a private scout comparison
 */
export const signalsScoutConfigTrialComparisonCreateBodyVariantsItemLabelMax = 100

export const signalsScoutConfigTrialComparisonCreateBodyVariantsItemLaunchIdsMax = 20

export const signalsScoutConfigTrialComparisonCreateBodyVariantsItemModelMax = 200

export const signalsScoutConfigTrialComparisonCreateBodyVariantsItemReasoningEffortMax = 20

export const signalsScoutConfigTrialComparisonCreateBodyVariantsItemSkillBodyMax = 100000

export const signalsScoutConfigTrialComparisonCreateBodyNoteMax = 1000

export const SignalsScoutConfigTrialComparisonCreateBody = /* @__PURE__ */ zod.object({
    comparison_id: zod.uuid().describe('Stable comparison ID. Reuse for an exact request retry.'),
    baseline_variant_id: zod.uuid().describe('Variant used as the comparison baseline.'),
    variants: zod
        .array(
            zod.object({
                id: zod.uuid().describe('Stable variant identity within this comparison.'),
                label: zod
                    .string()
                    .max(signalsScoutConfigTrialComparisonCreateBodyVariantsItemLabelMax)
                    .describe('Variant name shown in the report.'),
                launch_ids: zod
                    .array(zod.uuid())
                    .min(1)
                    .max(signalsScoutConfigTrialComparisonCreateBodyVariantsItemLaunchIdsMax)
                    .describe("Stable run IDs for this variant's repeats."),
                model: zod
                    .string()
                    .max(signalsScoutConfigTrialComparisonCreateBodyVariantsItemModelMax)
                    .describe('Scout model to run.'),
                reasoning_effort: zod
                    .string()
                    .max(signalsScoutConfigTrialComparisonCreateBodyVariantsItemReasoningEffortMax)
                    .describe('Reasoning effort supported by this model.'),
                skill_body: zod
                    .string()
                    .max(signalsScoutConfigTrialComparisonCreateBodyVariantsItemSkillBodyMax)
                    .optional()
                    .describe('Replacement scout instructions. Omit to use the saved source instructions.'),
            })
        )
        .describe('Up to 20 variants, each with up to 20 scout runs.'),
    note: zod
        .string()
        .max(signalsScoutConfigTrialComparisonCreateBodyNoteMax)
        .optional()
        .describe('Shared investigation note.'),
    expected_skill_version: zod
        .number()
        .min(1)
        .optional()
        .describe('Source version shown in the editor. Refuse a new trial if the instructions changed since setup.'),
})

/**
 * Hide a finished trial from history or restore it without deleting results or starting any work.
 * @summary Archive or restore a saved scout trial
 */
export const SignalsScoutConfigTrialComparisonArchiveBody = /* @__PURE__ */ zod.object({
    comparison_id: zod.uuid().describe('Saved comparison identity.'),
    archived: zod.boolean().describe('Hide a finished trial from history, or restore it without rerunning it.'),
})

/**
 * Recover the same comparison without repeating saved scout runs or judge attempts.
 * @summary Resume a saved scout comparison
 */
export const SignalsScoutConfigTrialComparisonResumeBody = /* @__PURE__ */ zod.object({
    comparison_id: zod.uuid().describe('Saved comparison identity.'),
})

/**
 * Freeze rubric and evidence, then judge explicit variant groups without changing production scouts.
 * @summary Score a private scout comparison
 */
export const signalsScoutConfigTrialEvaluationCreateBodyVariantsItemLabelMax = 100

export const signalsScoutConfigTrialEvaluationCreateBodyVariantsItemLaunchIdsMax = 20

export const SignalsScoutConfigTrialEvaluationCreateBody = /* @__PURE__ */ zod.object({
    evaluation_id: zod.uuid().describe('Stable evaluation identity. Reuse for retries of this exact request.'),
    baseline_variant_id: zod.uuid().describe('Variant to use as the baseline for descriptive differences.'),
    variants: zod
        .array(
            zod.object({
                id: zod.uuid().describe('Stable identity for this variant, independent of its display label.'),
                label: zod
                    .string()
                    .max(signalsScoutConfigTrialEvaluationCreateBodyVariantsItemLabelMax)
                    .describe('Name shown in the comparison report.'),
                launch_ids: zod
                    .array(zod.uuid())
                    .min(1)
                    .max(signalsScoutConfigTrialEvaluationCreateBodyVariantsItemLaunchIdsMax)
                    .describe("Trial launches forming this variant's repeats."),
            })
        )
        .describe('Up to 20 variant groups, each with up to 20 trial runs.'),
    rubric_source: zod
        .enum(['saved'])
        .describe('\* `saved` - Saved')
        .describe(
            "Judge every run against the scout's saved rubric, frozen when the trial starts.\n\n\* `saved` - Saved"
        ),
})

/**
 * Leave a steering note the scout fleet reads on its next runs. Address it to one scout via `skill_name` (a configured scout), to one stage of the report pipeline via a reserved audience (`pipeline:report-research`), or omit it for a general note every scout sees. Each call creates a new note (no upsert); delete retires one. Attributed to the authenticated user.
 * @summary Leave a note for the scouts
 */
export const signalsScoutNotesCreateBodyContentMax = 10000

export const signalsScoutNotesCreateBodySkillNameMax = 200

export const SignalsScoutNotesCreateBody = /* @__PURE__ */ zod
    .object({
        content: zod
            .string()
            .max(signalsScoutNotesCreateBodyContentMax)
            .describe(
                "The note's prose — feedback, a pointer, or a nudge for the scout(s) to weigh on their next runs (e.g. 'we shipped a new checkout on Tuesday, watch conversion closely', 'stop flagging the staging traffic spike'). Write it in Markdown; the run reads it verbatim."
            ),
        skill_name: zod
            .string()
            .max(signalsScoutNotesCreateBodySkillNameMax)
            .optional()
            .describe(
                'Address the note to one scout by its skill name (exact match against a configured scout on the project — check `scout-config-list` for the roster), or to one stage of the report pipeline by its reserved audience (`pipeline:report-research`); any other `pipeline:\*` value is rejected. Use a pipeline audience for guidance about how reports get researched, judged, and routed rather than about what the scouts watch, so it reaches that stage and no scout. Omit or leave blank for a general note every scout sees.'
            ),
        report_id: zod
            .uuid()
            .nullish()
            .describe(
                "Optional id of the inbox report this note is about. The note then names the report so a scout can fetch it, and the report's activity log records that the note was left. Requires edit access to inbox reports, and the report must belong to this project. The report reference shares the note's character budget, so `content` is capped at 9938 characters when this is set."
            ),
        expires_at: zod
            .string()
            .nullish()
            .describe(
                "Optional ISO-8601 expiry. After this time the note drops out of the default list view, so time-boxed steering ('watch closely this week') retires itself. Omit for a note that stays active until deleted. Best-effort — a value that can't be parsed or is already in the past is dropped (the note stays active), not rejected, so the note is never lost."
            ),
    })
    .describe('Request body for `notes-create`.')

export const signalsScoutRubricsUpdateBodyRevisionMin = 0

export const signalsScoutRubricsUpdateBodyCriteriaItemIdMax = 80

export const signalsScoutRubricsUpdateBodyCriteriaItemIdRegExp = new RegExp('^[a-z][a-z0-9_-]{0,79}$')
export const signalsScoutRubricsUpdateBodyCriteriaItemTitleMax = 120

export const signalsScoutRubricsUpdateBodyCriteriaItemDescriptionMax = 1000

export const signalsScoutRubricsUpdateBodyCriteriaItemPassConditionMax = 2000

export const signalsScoutRubricsUpdateBodyCriteriaItemApplicabilityMax = 1000

export const SignalsScoutRubricsUpdateBody = /* @__PURE__ */ zod.object({
    revision: zod
        .number()
        .min(signalsScoutRubricsUpdateBodyRevisionMin)
        .describe('Revision read by the editor; stale saves return 409.'),
    criteria: zod
        .array(
            zod.object({
                id: zod
                    .string()
                    .max(signalsScoutRubricsUpdateBodyCriteriaItemIdMax)
                    .regex(signalsScoutRubricsUpdateBodyCriteriaItemIdRegExp)
                    .describe('Stable criterion identifier.'),
                title: zod
                    .string()
                    .max(signalsScoutRubricsUpdateBodyCriteriaItemTitleMax)
                    .describe('Short name for the criterion.'),
                description: zod
                    .string()
                    .max(signalsScoutRubricsUpdateBodyCriteriaItemDescriptionMax)
                    .describe('What this criterion measures.'),
                pass_condition: zod
                    .string()
                    .max(signalsScoutRubricsUpdateBodyCriteriaItemPassConditionMax)
                    .describe('The evidence needed to pass this criterion.'),
                applicability: zod
                    .string()
                    .max(signalsScoutRubricsUpdateBodyCriteriaItemApplicabilityMax)
                    .describe('When this criterion applies or cannot be assessed.'),
                enabled: zod.boolean().describe('Whether future evaluations should use this criterion.'),
                source: zod
                    .enum(['default', 'custom'])
                    .describe('\* `default` - Default\n\* `custom` - Custom')
                    .describe(
                        'Shared default or scout-specific criterion.\n\n\* `default` - Default\n\* `custom` - Custom'
                    ),
            })
        )
        .describe('Complete set of criteria to save.'),
    adopt_generation_id: zod
        .uuid()
        .nullish()
        .describe(
            "Use this completed generation's governing source for the whole saved rubric. Omit to keep its source."
        ),
})

export const signalsScoutRubricsGenerateBodyContextDefault = ``
export const signalsScoutRubricsGenerateBodyContextMax = 2000

export const SignalsScoutRubricsGenerateBody = /* @__PURE__ */ zod.object({
    context: zod
        .string()
        .max(signalsScoutRubricsGenerateBodyContextMax)
        .default(signalsScoutRubricsGenerateBodyContextDefault)
        .describe("Optional priorities for this generation. Suggestions still cover the scout's full job."),
})

/**
 * Close the follow-up check this run was dispatched to answer. The run note carries the check id and what to establish; this call is the only thing that records the answer, so a run that investigates and says nothing leaves the check unanswered. The verdict lands on the report as a `check_result` entry people read in the inbox. `failed` retires the check, `passed` re-arms a recurring one, and `errored` retries it. `inconclusive` with the `awaiting_data` reason looks again later, and any other reason ends the check. Send the outcome you actually reached rather than the one that closes the loop. A run may close the check it was dispatched for, or a check on its own scout that is due or waiting on a run.
 * @summary Record the verdict on a report check
 */
export const signalsScoutRecordCheckResultBodyExplanationMax = 1000

export const SignalsScoutRecordCheckResultBody = /* @__PURE__ */ zod
    .object({
        check_id: zod.uuid().describe('The check this run was dispatched to answer, as given in the run note.'),
        outcome: zod
            .enum(['passed', 'failed', 'errored', 'inconclusive'])
            .describe(
                '\* `passed` - Passed\n\* `failed` - Failed\n\* `errored` - Errored\n\* `inconclusive` - Inconclusive'
            )
            .describe(
                "`passed` when the evidence meets the check's stated bar and the expectation holds, `failed` when the evidence meets the bar and the expectation does not hold. `inconclusive` when your tools worked but the evidence cannot settle the question; give a `reason`. `errored` only when a tool, query, or model call failed. Reserve `failed` for a conclusion, not a suspicion.\n\n\* `passed` - Passed\n\* `failed` - Failed\n\* `errored` - Errored\n\* `inconclusive` - Inconclusive"
            ),
        reason: zod
            .union([
                zod
                    .enum(['awaiting_data', 'unmeasurable', 'needs_manual_verification', 'no_fix_to_measure'])
                    .describe(
                        '\* `awaiting_data` - Awaiting Data\n\* `unmeasurable` - Unmeasurable\n\* `needs_manual_verification` - Needs Manual Verification\n\* `no_fix_to_measure` - No Fix To Measure'
                    ),
                zod.null(),
            ])
            .optional()
            .describe(
                'Required with `inconclusive`, and refused with any other outcome. `awaiting_data`: the data can still arrive (a rollout lag, a soak not complete, too few samples so far). `unmeasurable`: the data the check needs is not captured. `needs_manual_verification`: only a person or another environment can verify it. `no_fix_to_measure`: nothing was changed to fix the claim, so no window after a fix exists. A report resolved without a pull request still has a window that starts when it resolved.\n\n\* `awaiting_data` - Awaiting Data\n\* `unmeasurable` - Unmeasurable\n\* `needs_manual_verification` - Needs Manual Verification\n\* `no_fix_to_measure` - No Fix To Measure'
            ),
        explanation: zod
            .string()
            .max(signalsScoutRecordCheckResultBodyExplanationMax)
            .describe(
                'One or two sentences on what you looked at and what it showed. This is what a person reads on the report, so write it for them, with the numbers or entities you checked.'
            ),
        observed_value: zod
            .number()
            .nullish()
            .describe('The number you measured, when the check came down to one. Leave it out otherwise.'),
    })
    .describe('Request body for `scout-check-record-result`: the verdict on one dispatched report check.')

/**
 * Rewrite a report's title/summary, append a note or fresh evidence, set its suggested reviewers, and/or point it at another repository. Can target ANY of the project's inbox reports, not just scout-authored ones — so the edit is attributed to this scout. Reviewers and repository are how you rescue a report that surfaced routed to no one or against the wrong codebase: each replaces what the report holds and re-runs autostart, so a report that was missing a qualifying reviewer or a repository can open a draft PR. The response carries the repository the report holds after the edit, and the call fails when a repository it named did not land. Set `actionability` and/or `priority` (each with its explanation) when new evidence changed your judgment: each replaces the report's decision and re-runs autostart, without changing the report's inbox status. `tags` replaces the report's slug tags, and an omitted `tags` keeps them. Title/summary edits are best-effort: the pipeline may later re-research them. Set `supersedes_implementation` alongside a rewrite when the fix changed. Verified automated predecessor PRs close only after the replacement completes with verified open PRs. Set `pull_requests` to link a fix that already exists, so the report resolves when it merges.
 * @summary Edit an existing report for a run
 */
export const signalsScoutEditReportBodyReviewerRetryReasonMax = 500

export const signalsScoutEditReportBodyReviewerOutcomeReasonMax = 500

export const signalsScoutEditReportBodyTitleMax = 300

export const signalsScoutEditReportBodySummaryMax = 20000

export const signalsScoutEditReportBodyAppendNoteMax = 10000

export const signalsScoutEditReportBodyAppendEvidenceItemDescriptionMax = 4000

export const signalsScoutEditReportBodyAppendEvidenceMax = 50

export const signalsScoutEditReportBodySuggestedReviewersItemGithubLoginMax = 200

export const signalsScoutEditReportBodySuggestedReviewersItemReasonMax = 500

export const signalsScoutEditReportBodySuggestedReviewersMax = 10

export const signalsScoutEditReportBodyChartsItemChartIdMax = 100

export const signalsScoutEditReportBodyChartsItemTitleMax = 200

export const signalsScoutEditReportBodyChartsItemCaptionMax = 500

export const signalsScoutEditReportBodyChartsMax = 20

export const signalsScoutEditReportBodyMetricsItemMetricIdMax = 100

export const signalsScoutEditReportBodyMetricsItemTitleMax = 200

export const signalsScoutEditReportBodyMetricsItemRoleDefault = `supporting`
export const signalsScoutEditReportBodyMetricsItemSeriesMax = 14

export const signalsScoutEditReportBodyMetricsItemValueFormatDefault = `number`
export const signalsScoutEditReportBodyMetricsItemUnitMax = 40

export const signalsScoutEditReportBodyMetricsItemCaptionMax = 500

export const signalsScoutEditReportBodyMetricsItemComparisonOneLabelMax = 40

export const signalsScoutEditReportBodyMetricsMax = 6

export const signalsScoutEditReportBodySuggestedPromptsItemMax = 2000

export const signalsScoutEditReportBodySuggestedPromptsMax = 10

export const signalsScoutEditReportBodyLinksItemReasonMax = 500

export const signalsScoutEditReportBodyLinksMax = 10

export const signalsScoutEditReportBodySourceIssuesItemUrlMax = 500

export const signalsScoutEditReportBodySourceIssuesMax = 5

export const signalsScoutEditReportBodyPullRequestsItemMax = 2048

export const signalsScoutEditReportBodyPullRequestsMax = 5

export const signalsScoutEditReportBodyTagsMax = 10

export const SignalsScoutEditReportBody = /* @__PURE__ */ zod
    .object({
        expected_reviewers: zod
            .object({
                reviewers_id: zod
                    .uuid()
                    .nullable()
                    .describe('Current reviewer artefact ID, or null before the first list.'),
                corrections_id: zod
                    .uuid()
                    .nullable()
                    .describe('Current corrections artefact ID, or null before corrections are stored.'),
            })
            .optional()
            .describe(
                'Report reviewer_assignment.state read before selection began. Required when reviewer corrections are enabled.'
            ),
        reviewer_outcome: zod
            .enum(['selected', 'no_suitable_owner', 'lookup_failed'])
            .describe(
                '\* `selected` - Selected\n\* `no_suitable_owner` - No suitable owner\n\* `lookup_failed` - Lookup failed'
            )
            .optional()
            .describe(
                'A successful selection, a deliberate empty result, or an unavailable lookup. Defaults to selected when omitted.\n\n\* `selected` - Selected\n\* `no_suitable_owner` - No suitable owner\n\* `lookup_failed` - Lookup failed'
            ),
        reviewer_retry_reason: zod
            .string()
            .max(signalsScoutEditReportBodyReviewerRetryReasonMax)
            .optional()
            .describe('Reason the reviewer lookup failed.'),
        reviewer_outcome_reason: zod
            .string()
            .max(signalsScoutEditReportBodyReviewerOutcomeReasonMax)
            .optional()
            .describe(
                "Why no suitable owner exists, with `reviewer_outcome: no_suitable_owner`. Required to clear a report that already has suggested reviewers: without it the current reviewers stay and the response carries a warning. The reason is recorded in the report's work log."
            ),
        report_id: zod.string().describe('Id of the report to edit (must belong to this project).'),
        title: zod
            .string()
            .max(signalsScoutEditReportBodyTitleMax)
            .nullish()
            .describe(
                'Optional new title. Conventional-commit style (`type(scope): description`) renders with type\/scope styling. The pipeline may later re-research and overwrite it.'
            ),
        summary: zod
            .string()
            .max(signalsScoutEditReportBodySummaryMax)
            .nullish()
            .describe(
                'Optional new summary. Markdown is supported (headings, lists, code, links; images are not rendered); lead with one plain declarative sentence — it becomes the inbox card headline. A heading, or a bold label on a line of its own with a blank line above it, marks a section that a threaded Slack delivery splits into its own reply. The pipeline may later re-research and overwrite it.'
            ),
        append_note: zod
            .string()
            .max(signalsScoutEditReportBodyAppendNoteMax)
            .nullish()
            .describe(
                "Optional free-form note to append to the report's work log, attributed to this scout. Prefer it over rewriting a report you did not author: a note is additive and keeps the audit trail."
            ),
        corroboration_only: zod
            .boolean()
            .optional()
            .describe(
                "Set only when `append_note` confirms the finding with no new information. The first four confirmations stay in the work log as entries; later ones only raise the report's corroboration count. Other notes always stay in the work log."
            ),
        append_evidence: zod
            .array(
                zod
                    .object({
                        description: zod
                            .string()
                            .max(signalsScoutEditReportBodyAppendEvidenceItemDescriptionMax)
                            .describe(
                                'Prose for this observation. Embedded and rendered to the safety\/research surfaces.'
                            ),
                        source_id: zod
                            .string()
                            .describe(
                                'Stable id for this observation within the report (lets a later edit address it).'
                            ),
                    })
                    .describe('One observation backing an authored report — becomes a bound signal row on the report.')
            )
            .max(signalsScoutEditReportBodyAppendEvidenceMax)
            .nullish()
            .describe(
                "Optional observations to add to the report's evidence rail, each becoming a bound signal attributed to this scout — adds to the report's evidence rather than replacing it. Use this for a new observation a reader should be able to check, and `append_note` for commentary (the owning team knows, a deploy fixed it). The report's signal count and weight move with the appended rows. Emit plus every append share a cap of 50 signals per report."
            ),
        suggested_reviewers: zod
            .array(
                zod
                    .object({
                        github_login: zod
                            .string()
                            .max(signalsScoutEditReportBodySuggestedReviewersItemGithubLoginMax)
                            .optional()
                            .describe(
                                'GitHub login (case-insensitive, stored lowercased) — e.g. `octocat`, no `@`, no display name. Resolve one via `scout-members-list` (each member row carries a resolved `github_login`) or git history when you only have a name.'
                            ),
                        user_uuid: zod
                            .uuid()
                            .optional()
                            .describe(
                                "PostHog user UUID (e.g. from `scout-members-list`, or an entity's `created_by`). Use this when you know the PostHog user, whether or not they have a GitHub handle — every member is routable this way. Must be a concrete UUID; the `@me` alias is not valid here."
                            ),
                        reason: zod
                            .string()
                            .max(signalsScoutEditReportBodySuggestedReviewersItemReasonMax)
                            .nullish()
                            .describe(
                                "One sentence of evidence for WHY this person: what ties them to the affected surface (e.g. 'authored 4 of the last 10 commits touching products\/tracing\/mcp\/', 'human correction routed the prior tracing report to them'). Persisted on the report so the routing is auditable — always set it when you can name the evidence; 'precedent' alone is weak, prefer code-derived ownership."
                            ),
                    })
                    .describe(
                        "One suggested reviewer — identified by `github_login`, `user_uuid`, or both.\n\nA reviewer is a PostHog user, so a `user_uuid` only has to name an org member of this team: a\nmember with no linked GitHub account routes the report like anyone else. A `user_uuid` that\nisn't an org member of this team is rejected — so a reviewer is never silently dropped."
                    )
            )
            .max(signalsScoutEditReportBodySuggestedReviewersMax)
            .optional()
            .describe(
                'Optional reviewers to set on the report (each a `github_login` and\/or `user_uuid`), replacing any existing list. Use this to route a report that surfaced with no reviewer — it re-runs autostart, so a report that was missing a qualifying reviewer can now open a draft PR. An empty list clears automatic reviewers when correction rules are enabled. Pins, exclusions, and confirmed lists are preserved. Pass expected_reviewers from the report reviewer_assignment.state read before selection.'
            ),
        repository: zod
            .string()
            .nullish()
            .describe(
                "Optional repository to point the report at, as `owner\/repo` — the fix for a report that surfaced against the wrong codebase, so you correct it in place instead of filing a duplicate. It replaces the report's current target and re-runs autostart, so a report that had no repository to open a PR against can now open a draft PR. Omit the field to leave the target as it is, and pass the `NO_REPO` sentinel for a report where nothing under version control could change. The response's `repository` reads the target back from the report, and the call fails when the target you named did not land."
            ),
        charts: zod
            .array(
                zod
                    .object({
                        chart_id: zod
                            .string()
                            .max(signalsScoutEditReportBodyChartsItemChartIdMax)
                            .describe(
                                "Stable slug for this chart within the report (lowercase letters, numbers, underscores, hyphens; must start with a letter or number). Reference it from `summary` as a markdown link with a `chart:` target — `[Daily signups](chart:signups-drop)` — to place the chart at that point in the body. A chart you don't reference still renders, below the summary."
                            ),
                        title: zod
                            .string()
                            .max(signalsScoutEditReportBodyChartsItemTitleMax)
                            .describe('Short heading shown above the chart.'),
                        query: zod
                            .unknown()
                            .describe(
                                'The query node to render. `kind` must be `InsightVizNode` (an ad-hoc product analytics chart), `DataVisualizationNode` (a SQL series — a `HogQLQuery` source plus a `display`), or `SavedInsightNode` (an existing insight by `shortId`). Pin the window to absolute dates where the node supports it, so the reader sees the data you wrote about rather than whatever a relative range resolves to when they open the report.'
                            ),
                        caption: zod
                            .string()
                            .max(signalsScoutEditReportBodyChartsItemCaptionMax)
                            .nullish()
                            .describe('Optional one-line note on what to look at in the chart.'),
                        size: zod
                            .union([
                                zod
                                    .enum(['small', 'medium', 'large'])
                                    .describe('\* `small` - small\n\* `medium` - medium\n\* `large` - large'),
                                zod.null(),
                            ])
                            .optional()
                            .describe(
                                'How much height the chart gets: `small` for a single number or a short series, `medium` for an ordinary graph, `large` when there are rows or a grid to read (retention, paths, a wide breakdown). Leave it out unless the default looks wrong — the inbox sizes a chart from its query, and two charts referenced from the same paragraph sit side by side.\n\n\* `small` - small\n\* `medium` - medium\n\* `large` - large'
                            ),
                    })
                    .describe(
                        'One chart attached to a report — rendered in the inbox and referenceable from the summary.'
                    )
            )
            .max(signalsScoutEditReportBodyChartsMax)
            .nullish()
            .describe(
                "The full set of charts the report should show. Replaces the report's charts rather than adding to them, the way `summary` replaces the summary — so read the report first and send every chart you want kept. Omit the field (or send null) to leave the report's existing charts untouched, and send an empty list to take them all down."
            ),
        metrics: zod
            .array(
                zod
                    .object({
                        metric_id: zod
                            .string()
                            .max(signalsScoutEditReportBodyMetricsItemMetricIdMax)
                            .describe(
                                'Stable slug for this metric within the report: lowercase letters, numbers, underscores, and hyphens, starting with a letter or number.'
                            ),
                        title: zod
                            .string()
                            .max(signalsScoutEditReportBodyMetricsItemTitleMax)
                            .describe('Short human-readable label for the measurement.'),
                        kind: zod
                            .enum([
                                'affected_users',
                                'affected_sessions',
                                'occurrences',
                                'conversion_rate',
                                'error_rate',
                                'duration',
                                'revenue',
                                'custom',
                            ])
                            .describe(
                                '\* `affected_users` - affected_users\n\* `affected_sessions` - affected_sessions\n\* `occurrences` - occurrences\n\* `conversion_rate` - conversion_rate\n\* `error_rate` - error_rate\n\* `duration` - duration\n\* `revenue` - revenue\n\* `custom` - custom'
                            )
                            .describe(
                                'What the value measures, independent of how it is formatted or drawn.\n\n\* `affected_users` - affected_users\n\* `affected_sessions` - affected_sessions\n\* `occurrences` - occurrences\n\* `conversion_rate` - conversion_rate\n\* `error_rate` - error_rate\n\* `duration` - duration\n\* `revenue` - revenue\n\* `custom` - custom'
                            ),
                        role: zod
                            .enum(['primary', 'supporting'])
                            .describe('\* `primary` - primary\n\* `supporting` - supporting')
                            .default(signalsScoutEditReportBodyMetricsItemRoleDefault)
                            .describe(
                                "`primary` for the report's key observation, otherwise `supporting`.\n\n\* `primary` - primary\n\* `supporting` - supporting"
                            ),
                        value: zod
                            .number()
                            .nullish()
                            .describe(
                                'Latest saved snapshot, initially observed during authoring and replaced when a person opens the inbox or the report. Null means no snapshot is available to this viewer; it never means zero. The required live query remains the source of truth.'
                            ),
                        value_at: zod.iso
                            .datetime({ offset: true })
                            .nullish()
                            .describe('When the visible snapshot value was measured; null when value is null.'),
                        series: zod
                            .array(zod.number())
                            .max(signalsScoutEditReportBodyMetricsItemSeriesMax)
                            .nullish()
                            .describe(
                                'Trailing per-bucket values of the live query, oldest first, saved with the value snapshot so a list row can draw the trend without running the query; at most 14 points. Null when no snapshot series is available to this viewer.'
                            ),
                        value_format: zod
                            .enum(['number', 'count', 'percentage', 'percentage_scaled', 'duration', 'currency'])
                            .describe(
                                '\* `number` - number\n\* `count` - count\n\* `percentage` - percentage\n\* `percentage_scaled` - percentage_scaled\n\* `duration` - duration\n\* `currency` - currency'
                            )
                            .default(signalsScoutEditReportBodyMetricsItemValueFormatDefault)
                            .describe(
                                'How to format the numeric value; semantic meaning remains in kind. `percentage` uses percentage points, so 34 renders as 34%; `percentage_scaled` uses a 0–1 ratio, so 0.34 renders as 34%. Sessions and occurrences use count; duration uses duration with an ms\/s unit; revenue uses currency with an ISO currency unit.\n\n\* `number` - number\n\* `count` - count\n\* `percentage` - percentage\n\* `percentage_scaled` - percentage_scaled\n\* `duration` - duration\n\* `currency` - currency'
                            ),
                        unit: zod
                            .string()
                            .max(signalsScoutEditReportBodyMetricsItemUnitMax)
                            .nullish()
                            .describe('Optional short suffix or currency code, such as `users`, `ms`, or `USD`.'),
                        query: zod
                            .unknown()
                            .describe(
                                'Required when authoring: a live InsightVizNode wrapping one bounded TrendsQuery. Consumers derive a BoldNumber execution for the whole-window aggregate and an ActionsBar execution for longitudinal buckets. The query must produce exactly one output series and no more than 1000 estimated longitudinal points; one formula may combine up to ten event or action source series. An affected_users metric uses exactly one source with `math: dau`; never sum its per-bucket unique-user values. A response omits this on list or redacts it to null on detail when the viewer lacks access to the definition.'
                            ),
                        caption: zod
                            .string()
                            .max(signalsScoutEditReportBodyMetricsItemCaptionMax)
                            .nullish()
                            .describe(
                                'Optional context the tile cannot show, such as a filter that narrows the count or a caveat on the data. Omit it rather than restate the title, unit, or window.'
                            ),
                        comparison: zod
                            .union([
                                zod.object({
                                    value: zod
                                        .number()
                                        .describe('Baseline or previous value, formatted like the current value.'),
                                    label: zod
                                        .string()
                                        .max(signalsScoutEditReportBodyMetricsItemComparisonOneLabelMax)
                                        .describe('Short context for the comparison, such as `Previous period`.'),
                                }),
                                zod.null(),
                            ])
                            .optional()
                            .describe('Legacy optional comparison. New report metrics must omit it.'),
                    })
                    .describe('Authoring shape: unlike a read response, the live query cannot be absent or redacted.')
            )
            .max(signalsScoutEditReportBodyMetricsMax)
            .nullish()
            .describe(
                "The report's full impact-metric set, at most 6. Omit it or send null to keep the current set, send an empty list to clear it, or send the complete replacement. Mark one metric `primary` for the key observation and the rest `supporting`, for users, sessions, occurrences, conversion, latency, or revenue. Every metric needs a live `query`: an InsightVizNode wrapping one bounded TrendsQuery built only from EventsNode or ActionsNode sources, with at most 1000 estimated longitudinal points. An affected-users metric counts distinct people through one series with `math: dau`; never sum its buckets. A `value`\/`value_at` snapshot is only an optional cached fallback, and a metric without a query is invalid."
            ),
        suggested_prompts: zod
            .array(zod.string().max(signalsScoutEditReportBodySuggestedPromptsItemMax))
            .max(signalsScoutEditReportBodySuggestedPromptsMax)
            .nullish()
            .describe(
                "The full set of follow-up prompts (questions or next-step actions) the report should offer above its `Ask AI` box. Replaces the report's prompts rather than adding to them, so send every one you want kept. Omit the field (or send null) to leave them untouched, and send an empty list to take them down, which is what you want once a rewrite has left them pointing at the old report. The report stores at most 3 unique prompts of up to 200 characters each. A prompt past those bounds is left out, not cut, and the rest of the report is stored. `quality_hints` says which bound left a prompt out. When every prompt you send is left out, the stored prompts stay as they were."
            ),
        links: zod
            .array(
                zod
                    .object({
                        kind: zod
                            .enum(['depends_on', 'part_of', 'follow_up_of', 'duplicate_of', 'recurrence_of'])
                            .describe(
                                '\* `depends_on` - Depends on\n\* `part_of` - Part of\n\* `follow_up_of` - Follow-up of\n\* `duplicate_of` - Duplicate of\n\* `recurrence_of` - Recurrence of'
                            )
                            .describe(
                                "How this report relates to `report_id`. `depends_on` for work that cannot land until the other report's fix does, `part_of` for one piece of a larger report, `follow_up_of` for work the other report left behind, `duplicate_of` for the same problem filed twice, and `recurrence_of` for a problem a resolved report already covered.\n\n\* `depends_on` - Depends on\n\* `part_of` - Part of\n\* `follow_up_of` - Follow-up of\n\* `duplicate_of` - Duplicate of\n\* `recurrence_of` - Recurrence of"
                            ),
                        report_id: zod
                            .string()
                            .describe('Id of the report to link to. Must be another report in this project.'),
                        reason: zod
                            .string()
                            .max(signalsScoutEditReportBodyLinksItemReasonMax)
                            .optional()
                            .describe('Optional one-line note on why the reports are linked this way.'),
                    })
                    .describe('One typed, directed link to write on the report being emitted or edited.')
            )
            .max(signalsScoutEditReportBodyLinksMax)
            .optional()
            .describe(
                "Typed, directed links from this report to others, recording how the work relates. Use `depends_on` when you split one finding into a stack and the second report's fix cannot land until the first one's does, so the order is recorded rather than left to a reader of the diffs. Additive: links join what the report already has rather than replacing them, and only this report gets a row, so link from the side the sentence starts at. Links of the same kind must stay acyclic and every report must be in this project."
            ),
        source_issues: zod
            .array(
                zod
                    .object({
                        url: zod
                            .string()
                            .max(signalsScoutEditReportBodySourceIssuesItemUrlMax)
                            .describe(
                                "The issue's URL, `https:\/\/github.com\/<owner>\/<repo>\/issues\/<number>`. Only GitHub issues are accepted today. Pull request URLs are rejected."
                            ),
                    })
                    .describe('One external issue the report is about.')
            )
            .max(signalsScoutEditReportBodySourceIssuesMax)
            .optional()
            .describe(
                'The GitHub issues this report is about, when the finding came from an issue tracker. Pass the issue whenever the report is about one, so the report links back to it: a GitHub issue signal for the same issue then joins this report instead of opening a second one. When the project turned on GitHub issue comments, the issue gets one comment that links the report once its GitHub source ingests the issue. At most 5 per call. Additive: issues join the ones the report already names, and an issue it already names is skipped. Only a newly added issue gets a comment.'
            ),
        pull_requests: zod
            .array(zod.url().max(signalsScoutEditReportBodyPullRequestsItemMax))
            .max(signalsScoutEditReportBodyPullRequestsMax)
            .optional()
            .describe(
                "GitHub pull request URLs (`https:\/\/github.com\/<owner>\/<repo>\/pull\/<number>`) that fix what this report describes, when you found a fix that a person or another agent already opened. A linked pull request is the report's implementation: the report resolves on its own when every linked pull request is closed or merged and at least one merged, and a merged pull request resolves it at once. Additive: a pull request the report already links is skipped. Linking does not claim the report and does not change the pull request itself (no labels, reviewers, or ready-for-review). Link only a pull request whose diff targets this report's cause. The edit refuses a pull request outside the report's repository, one GitHub cannot read, and one closed without merging. At most 5 per call."
            ),
        tags: zod
            .array(zod.string())
            .max(signalsScoutEditReportBodyTagsMax)
            .nullish()
            .describe(
                "The report's full set of slug tags, at most 10. Replaces the report's tags rather than adding to them, so send every tag you want kept. Omit the field (or send null) to leave them untouched, and send an empty list to remove them. Reuse a slug the project already uses before you coin a new one."
            ),
        supersedes_implementation: zod
            .boolean()
            .optional()
            .describe(
                "Set this only when your rewrite changes what the fix should be: a different root cause, a different file or layer, a materially wider or narrower scope. More evidence for the same fix is not a reason, because the report's open pull request already implements it: put that in `append_note`. Setting it true records a replacement decision for a ready report. Policy and eligibility checks gate the replacement. The existing pull request closes only after a successful, verified replacement. Technical failures retry automatically; policy blocks wait for a new edit or research trigger. Only honored alongside a `title` or `summary` that actually changes, and only within the first four content revisions, including revisions that did not request replacement. When the flag is not applied, `warnings` says why."
            ),
        actionability: zod
            .union([
                zod
                    .enum(['immediately_actionable', 'requires_human_input', 'not_actionable'])
                    .describe(
                        '\* `immediately_actionable` - immediately_actionable\n\* `requires_human_input` - requires_human_input\n\* `not_actionable` - not_actionable'
                    ),
                zod.null(),
            ])
            .optional()
            .describe(
                "Optional new actionability call, for when new evidence changed your judgment. Replaces the report's actionability decision and re-runs autostart: `immediately_actionable` can open a draft PR, `requires_human_input` and `not_actionable` stop autostart from opening one. The report's inbox status does not change. Send it with `actionability_explanation`, and with `already_addressed` when the issue is handled, since the three replace the decision as one unit.\n\n\* `immediately_actionable` - immediately_actionable\n\* `requires_human_input` - requires_human_input\n\* `not_actionable` - not_actionable"
            ),
        actionability_explanation: zod
            .string()
            .nullish()
            .describe('2-3 sentence evidence-grounded justification for `actionability`. Required when you set it.'),
        already_addressed: zod
            .boolean()
            .nullish()
            .describe(
                'Whether the issue is already handled: fixed, or with a fix in flight. Part of the actionability decision, so it requires `actionability` and `actionability_explanation` too; omitted means false. Set it when a fix lands or starts, so autostart does not open a duplicate PR.'
            ),
        priority: zod
            .union([
                zod
                    .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
                    .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'),
                zod.null(),
            ])
            .optional()
            .describe(
                "Optional new priority (`P0`-`P4`), for when the issue escalated or eased. Replaces the report's priority and re-runs autostart, which needs a priority to open a draft PR. Requires `priority_explanation`.\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4"
            ),
        priority_explanation: zod
            .string()
            .nullish()
            .describe('2-3 sentence justification for `priority`. Required when `priority` is set.'),
    })
    .describe(
        "Request body for `edit-report`. Can target ANY of the team's inbox reports, not just scout-authored ones."
    )

/**
 * The second emit channel: author a complete `SignalReport` directly instead of emitting a weak signal. The report passes the safety judge, then surfaces at the status the scout's `actionability` call implies (or is suppressed). Backing `evidence` is written as bound signals so the report behaves like a pipeline report. Safe to retry: resending an emission returns the report the first call authored (`idempotent_replay` true) rather than a second one, keyed on `idempotency_key` or, without one, on the report's content. Use `reports` to find a report from an earlier run and `edit-report` to update it instead of authoring a near-duplicate. A report for a GitHub issue that an open report already names is refused with `source_issue_already_reported` and that report's id, unless a `follow_up_of`, `part_of`, `depends_on` or `recurrence_of` link names it.
 * @summary Author a full report for a run
 */
export const signalsScoutEmitReportBodyTitleMax = 300

export const signalsScoutEmitReportBodyEvidenceItemDescriptionMax = 4000

export const signalsScoutEmitReportBodyAlreadyAddressedDefault = false
export const signalsScoutEmitReportBodySuggestedReviewersItemGithubLoginMax = 200

export const signalsScoutEmitReportBodySuggestedReviewersItemReasonMax = 500

export const signalsScoutEmitReportBodySuggestedReviewersMax = 10

export const signalsScoutEmitReportBodyChartsItemChartIdMax = 100

export const signalsScoutEmitReportBodyChartsItemTitleMax = 200

export const signalsScoutEmitReportBodyChartsItemCaptionMax = 500

export const signalsScoutEmitReportBodyChartsMax = 20

export const signalsScoutEmitReportBodyMetricsItemMetricIdMax = 100

export const signalsScoutEmitReportBodyMetricsItemTitleMax = 200

export const signalsScoutEmitReportBodyMetricsItemRoleDefault = `supporting`
export const signalsScoutEmitReportBodyMetricsItemSeriesMax = 14

export const signalsScoutEmitReportBodyMetricsItemValueFormatDefault = `number`
export const signalsScoutEmitReportBodyMetricsItemUnitMax = 40

export const signalsScoutEmitReportBodyMetricsItemCaptionMax = 500

export const signalsScoutEmitReportBodyMetricsItemComparisonOneLabelMax = 40

export const signalsScoutEmitReportBodyMetricsMax = 6

export const signalsScoutEmitReportBodySuggestedPromptsItemMax = 2000

export const signalsScoutEmitReportBodySuggestedPromptsMax = 10

export const signalsScoutEmitReportBodyLinksItemReasonMax = 500

export const signalsScoutEmitReportBodyLinksMax = 10

export const signalsScoutEmitReportBodySourceIssuesItemUrlMax = 500

export const signalsScoutEmitReportBodySourceIssuesMax = 5

export const signalsScoutEmitReportBodyTagsMax = 10

export const signalsScoutEmitReportBodyIdempotencyKeyMax = 200

export const SignalsScoutEmitReportBody = /* @__PURE__ */ zod
    .object({
        title: zod
            .string()
            .max(signalsScoutEmitReportBodyTitleMax)
            .describe(
                'One-line report title the inbox shows. Conventional-commit style (`type(scope): description`, e.g. `fix(insights): missing series color`) renders with type\/scope styling.'
            ),
        summary: zod
            .string()
            .describe(
                'The report body the inbox shows. Markdown is supported (headings, lists, code, links; images are not rendered). Lead with one plain declarative sentence — the inbox card uses your first line verbatim as the headline (~140 chars, emphasis stripped), then renders the full markdown in the detail view. A heading, or a bold label on a line of its own with a blank line above it, marks a section that a threaded Slack delivery splits into its own reply.'
            ),
        evidence: zod
            .array(
                zod
                    .object({
                        description: zod
                            .string()
                            .max(signalsScoutEmitReportBodyEvidenceItemDescriptionMax)
                            .describe(
                                'Prose for this observation. Embedded and rendered to the safety\/research surfaces.'
                            ),
                        source_id: zod
                            .string()
                            .describe(
                                'Stable id for this observation within the report (lets a later edit address it).'
                            ),
                    })
                    .describe('One observation backing an authored report — becomes a bound signal row on the report.')
            )
            .min(1)
            .describe('The observations backing the report — each becomes a bound signal. At least one.'),
        actionability_explanation: zod
            .string()
            .describe('2-3 sentence evidence-grounded justification for the actionability call below.'),
        actionability: zod
            .enum(['immediately_actionable', 'requires_human_input', 'not_actionable'])
            .describe(
                '\* `immediately_actionable` - immediately_actionable\n\* `requires_human_input` - requires_human_input\n\* `not_actionable` - not_actionable'
            )
            .describe(
                "The scout's actionability call: `immediately_actionable` -> the report surfaces READY; `requires_human_input` -> PENDING_INPUT; `not_actionable` -> suppressed. A safety-judge failure suppresses the report regardless. A root cause you have not found is not human input: a report that names the evidence, the code surface, or a reproducible failure path is `immediately_actionable`, because investigating it is the action. Reserve `requires_human_input` for a report blocked on a decision only a person can make.\n\n\* `immediately_actionable` - immediately_actionable\n\* `requires_human_input` - requires_human_input\n\* `not_actionable` - not_actionable"
            ),
        already_addressed: zod
            .boolean()
            .default(signalsScoutEmitReportBodyAlreadyAddressedDefault)
            .describe(
                'Whether the issue is already being handled — fixed in recent changes, or with a fix in flight (an open PR, a recently active branch, an assigned \/ in-progress issue or agent task). Gates autostart of a scout report, so a wrong `false` opens a duplicate PR. Tracked separately.'
            ),
        repository: zod
            .string()
            .nullish()
            .describe(
                "Optional repo for opening a draft PR, by autostart of a scout report or by a person from the inbox. Pass `owner\/repo` whenever you can say where a fix would land. Nothing selects a repository for you: omit the field when you can't tell, and the report records no repository unless its text links exactly one connected repo, so it cannot autostart a draft PR. Keep the `NO_REPO` sentinel for the rare report where nothing under version control could change, since a skill body, a config file, or a doc still lives in a repo."
            ),
        priority: zod
            .union([
                zod
                    .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
                    .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'),
                zod.null(),
            ])
            .optional()
            .describe(
                'Optional priority (`P0`-`P4`). Required for autostart; pair with `priority_explanation`.\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'
            ),
        priority_explanation: zod
            .string()
            .nullish()
            .describe('2-3 sentence justification for `priority`. Required when `priority` is set.'),
        suggested_reviewers: zod
            .array(
                zod
                    .object({
                        github_login: zod
                            .string()
                            .max(signalsScoutEmitReportBodySuggestedReviewersItemGithubLoginMax)
                            .optional()
                            .describe(
                                'GitHub login (case-insensitive, stored lowercased) — e.g. `octocat`, no `@`, no display name. Resolve one via `scout-members-list` (each member row carries a resolved `github_login`) or git history when you only have a name.'
                            ),
                        user_uuid: zod
                            .uuid()
                            .optional()
                            .describe(
                                "PostHog user UUID (e.g. from `scout-members-list`, or an entity's `created_by`). Use this when you know the PostHog user, whether or not they have a GitHub handle — every member is routable this way. Must be a concrete UUID; the `@me` alias is not valid here."
                            ),
                        reason: zod
                            .string()
                            .max(signalsScoutEmitReportBodySuggestedReviewersItemReasonMax)
                            .nullish()
                            .describe(
                                "One sentence of evidence for WHY this person: what ties them to the affected surface (e.g. 'authored 4 of the last 10 commits touching products\/tracing\/mcp\/', 'human correction routed the prior tracing report to them'). Persisted on the report so the routing is auditable — always set it when you can name the evidence; 'precedent' alone is weak, prefer code-derived ownership."
                            ),
                    })
                    .describe(
                        "One suggested reviewer — identified by `github_login`, `user_uuid`, or both.\n\nA reviewer is a PostHog user, so a `user_uuid` only has to name an org member of this team: a\nmember with no linked GitHub account routes the report like anyone else. A `user_uuid` that\nisn't an org member of this team is rejected — so a reviewer is never silently dropped."
                    )
            )
            .max(signalsScoutEmitReportBodySuggestedReviewersMax)
            .optional()
            .describe(
                "Optional reviewers to route the report to (each a `github_login` and\/or `user_uuid`). This is the primary way a report reaches a human — the inbox floats a reviewer's own reports to the top of their inbox even when no PR is involved — so set it whenever you can name a plausible owner. On a scout report it also gates autostart: a PR opens only if at least one reviewer clears their autonomy threshold. A report a person files never autostarts."
            ),
        charts: zod
            .array(
                zod
                    .object({
                        chart_id: zod
                            .string()
                            .max(signalsScoutEmitReportBodyChartsItemChartIdMax)
                            .describe(
                                "Stable slug for this chart within the report (lowercase letters, numbers, underscores, hyphens; must start with a letter or number). Reference it from `summary` as a markdown link with a `chart:` target — `[Daily signups](chart:signups-drop)` — to place the chart at that point in the body. A chart you don't reference still renders, below the summary."
                            ),
                        title: zod
                            .string()
                            .max(signalsScoutEmitReportBodyChartsItemTitleMax)
                            .describe('Short heading shown above the chart.'),
                        query: zod
                            .unknown()
                            .describe(
                                'The query node to render. `kind` must be `InsightVizNode` (an ad-hoc product analytics chart), `DataVisualizationNode` (a SQL series — a `HogQLQuery` source plus a `display`), or `SavedInsightNode` (an existing insight by `shortId`). Pin the window to absolute dates where the node supports it, so the reader sees the data you wrote about rather than whatever a relative range resolves to when they open the report.'
                            ),
                        caption: zod
                            .string()
                            .max(signalsScoutEmitReportBodyChartsItemCaptionMax)
                            .nullish()
                            .describe('Optional one-line note on what to look at in the chart.'),
                        size: zod
                            .union([
                                zod
                                    .enum(['small', 'medium', 'large'])
                                    .describe('\* `small` - small\n\* `medium` - medium\n\* `large` - large'),
                                zod.null(),
                            ])
                            .optional()
                            .describe(
                                'How much height the chart gets: `small` for a single number or a short series, `medium` for an ordinary graph, `large` when there are rows or a grid to read (retention, paths, a wide breakdown). Leave it out unless the default looks wrong — the inbox sizes a chart from its query, and two charts referenced from the same paragraph sit side by side.\n\n\* `small` - small\n\* `medium` - medium\n\* `large` - large'
                            ),
                    })
                    .describe(
                        'One chart attached to a report — rendered in the inbox and referenceable from the summary.'
                    )
            )
            .max(signalsScoutEmitReportBodyChartsMax)
            .optional()
            .describe(
                'Optional charts to attach to the report — the inbox renders them inline, so a metric move is something the reader sees rather than a number they take on trust. Attach one whenever the finding rests on a trend, a spike, or a comparison you already queried. Reference a chart from `summary` as `[label](chart:<chart_id>)` to place it in the body; an unreferenced chart renders below the summary.'
            ),
        metrics: zod
            .array(
                zod
                    .object({
                        metric_id: zod
                            .string()
                            .max(signalsScoutEmitReportBodyMetricsItemMetricIdMax)
                            .describe(
                                'Stable slug for this metric within the report: lowercase letters, numbers, underscores, and hyphens, starting with a letter or number.'
                            ),
                        title: zod
                            .string()
                            .max(signalsScoutEmitReportBodyMetricsItemTitleMax)
                            .describe('Short human-readable label for the measurement.'),
                        kind: zod
                            .enum([
                                'affected_users',
                                'affected_sessions',
                                'occurrences',
                                'conversion_rate',
                                'error_rate',
                                'duration',
                                'revenue',
                                'custom',
                            ])
                            .describe(
                                '\* `affected_users` - affected_users\n\* `affected_sessions` - affected_sessions\n\* `occurrences` - occurrences\n\* `conversion_rate` - conversion_rate\n\* `error_rate` - error_rate\n\* `duration` - duration\n\* `revenue` - revenue\n\* `custom` - custom'
                            )
                            .describe(
                                'What the value measures, independent of how it is formatted or drawn.\n\n\* `affected_users` - affected_users\n\* `affected_sessions` - affected_sessions\n\* `occurrences` - occurrences\n\* `conversion_rate` - conversion_rate\n\* `error_rate` - error_rate\n\* `duration` - duration\n\* `revenue` - revenue\n\* `custom` - custom'
                            ),
                        role: zod
                            .enum(['primary', 'supporting'])
                            .describe('\* `primary` - primary\n\* `supporting` - supporting')
                            .default(signalsScoutEmitReportBodyMetricsItemRoleDefault)
                            .describe(
                                "`primary` for the report's key observation, otherwise `supporting`.\n\n\* `primary` - primary\n\* `supporting` - supporting"
                            ),
                        value: zod
                            .number()
                            .nullish()
                            .describe(
                                'Latest saved snapshot, initially observed during authoring and replaced when a person opens the inbox or the report. Null means no snapshot is available to this viewer; it never means zero. The required live query remains the source of truth.'
                            ),
                        value_at: zod.iso
                            .datetime({ offset: true })
                            .nullish()
                            .describe('When the visible snapshot value was measured; null when value is null.'),
                        series: zod
                            .array(zod.number())
                            .max(signalsScoutEmitReportBodyMetricsItemSeriesMax)
                            .nullish()
                            .describe(
                                'Trailing per-bucket values of the live query, oldest first, saved with the value snapshot so a list row can draw the trend without running the query; at most 14 points. Null when no snapshot series is available to this viewer.'
                            ),
                        value_format: zod
                            .enum(['number', 'count', 'percentage', 'percentage_scaled', 'duration', 'currency'])
                            .describe(
                                '\* `number` - number\n\* `count` - count\n\* `percentage` - percentage\n\* `percentage_scaled` - percentage_scaled\n\* `duration` - duration\n\* `currency` - currency'
                            )
                            .default(signalsScoutEmitReportBodyMetricsItemValueFormatDefault)
                            .describe(
                                'How to format the numeric value; semantic meaning remains in kind. `percentage` uses percentage points, so 34 renders as 34%; `percentage_scaled` uses a 0–1 ratio, so 0.34 renders as 34%. Sessions and occurrences use count; duration uses duration with an ms\/s unit; revenue uses currency with an ISO currency unit.\n\n\* `number` - number\n\* `count` - count\n\* `percentage` - percentage\n\* `percentage_scaled` - percentage_scaled\n\* `duration` - duration\n\* `currency` - currency'
                            ),
                        unit: zod
                            .string()
                            .max(signalsScoutEmitReportBodyMetricsItemUnitMax)
                            .nullish()
                            .describe('Optional short suffix or currency code, such as `users`, `ms`, or `USD`.'),
                        query: zod
                            .unknown()
                            .describe(
                                'Required when authoring: a live InsightVizNode wrapping one bounded TrendsQuery. Consumers derive a BoldNumber execution for the whole-window aggregate and an ActionsBar execution for longitudinal buckets. The query must produce exactly one output series and no more than 1000 estimated longitudinal points; one formula may combine up to ten event or action source series. An affected_users metric uses exactly one source with `math: dau`; never sum its per-bucket unique-user values. A response omits this on list or redacts it to null on detail when the viewer lacks access to the definition.'
                            ),
                        caption: zod
                            .string()
                            .max(signalsScoutEmitReportBodyMetricsItemCaptionMax)
                            .nullish()
                            .describe(
                                'Optional context the tile cannot show, such as a filter that narrows the count or a caveat on the data. Omit it rather than restate the title, unit, or window.'
                            ),
                        comparison: zod
                            .union([
                                zod.object({
                                    value: zod
                                        .number()
                                        .describe('Baseline or previous value, formatted like the current value.'),
                                    label: zod
                                        .string()
                                        .max(signalsScoutEmitReportBodyMetricsItemComparisonOneLabelMax)
                                        .describe('Short context for the comparison, such as `Previous period`.'),
                                }),
                                zod.null(),
                            ])
                            .optional()
                            .describe('Legacy optional comparison. New report metrics must omit it.'),
                    })
                    .describe('Authoring shape: unlike a read response, the live query cannot be absent or redacted.')
            )
            .max(signalsScoutEmitReportBodyMetricsMax)
            .optional()
            .describe(
                'Optional typed impact measurements, at most 6. Mark one metric `primary` for the key observation and the rest `supporting`, for users, sessions, occurrences, conversion, latency, or revenue. Every metric needs a live `query`: an InsightVizNode wrapping one bounded TrendsQuery built only from EventsNode or ActionsNode sources, with at most 1000 estimated longitudinal points. An affected-users metric counts distinct people through one series with `math: dau`; never sum its buckets. A `value`\/`value_at` snapshot is only an optional cached fallback, and a metric without a query is invalid.'
            ),
        suggested_prompts: zod
            .array(zod.string().max(signalsScoutEmitReportBodySuggestedPromptsItemMax))
            .max(signalsScoutEmitReportBodySuggestedPromptsMax)
            .optional()
            .describe(
                "Optional follow-up prompts to offer above the report's `Ask AI` box: questions to ask, or next-step actions to request (e.g. carrying out the report's recommendation). The reader clicks one to fill the box with it, then sends or edits it. Write the prompts your own research left open, phrased as the reader would send them. The report stores at most 3 unique prompts of up to 200 characters each. A prompt past those bounds is left out, not cut, and the rest of the report is stored. `quality_hints` says which bound left a prompt out."
            ),
        links: zod
            .array(
                zod
                    .object({
                        kind: zod
                            .enum(['depends_on', 'part_of', 'follow_up_of', 'duplicate_of', 'recurrence_of'])
                            .describe(
                                '\* `depends_on` - Depends on\n\* `part_of` - Part of\n\* `follow_up_of` - Follow-up of\n\* `duplicate_of` - Duplicate of\n\* `recurrence_of` - Recurrence of'
                            )
                            .describe(
                                "How this report relates to `report_id`. `depends_on` for work that cannot land until the other report's fix does, `part_of` for one piece of a larger report, `follow_up_of` for work the other report left behind, `duplicate_of` for the same problem filed twice, and `recurrence_of` for a problem a resolved report already covered.\n\n\* `depends_on` - Depends on\n\* `part_of` - Part of\n\* `follow_up_of` - Follow-up of\n\* `duplicate_of` - Duplicate of\n\* `recurrence_of` - Recurrence of"
                            ),
                        report_id: zod
                            .string()
                            .describe('Id of the report to link to. Must be another report in this project.'),
                        reason: zod
                            .string()
                            .max(signalsScoutEmitReportBodyLinksItemReasonMax)
                            .optional()
                            .describe('Optional one-line note on why the reports are linked this way.'),
                    })
                    .describe('One typed, directed link to write on the report being emitted or edited.')
            )
            .max(signalsScoutEmitReportBodyLinksMax)
            .optional()
            .describe(
                'Typed, directed links from the new report to reports that already exist. Send them here, not in a later `edit-report` call, because autostart reads them when the report is created: a `duplicate_of` link to a report that already has a pull request, or a `depends_on` link to a report with no pull request yet, stops a second draft PR. Only the new report gets a row, so link from the side the sentence starts at. Links of the same kind must stay acyclic and every report must be in this project.'
            ),
        source_issues: zod
            .array(
                zod
                    .object({
                        url: zod
                            .string()
                            .max(signalsScoutEmitReportBodySourceIssuesItemUrlMax)
                            .describe(
                                "The issue's URL, `https:\/\/github.com\/<owner>\/<repo>\/issues\/<number>`. Only GitHub issues are accepted today. Pull request URLs are rejected."
                            ),
                    })
                    .describe('One external issue the report is about.')
            )
            .max(signalsScoutEmitReportBodySourceIssuesMax)
            .optional()
            .describe(
                'The GitHub issues this report is about, when the finding came from an issue tracker. Pass the issue whenever the report is about one, so the report links back to it: a GitHub issue signal for the same issue then joins this report instead of opening a second one. When the project turned on GitHub issue comments, the issue gets one comment that links the report once its GitHub source ingests the issue. At most 5 per call.'
            ),
        tags: zod
            .array(zod.string())
            .max(signalsScoutEmitReportBodyTagsMax)
            .optional()
            .describe(
                'Optional slug tags that group the report with related ones, at most 10. Write lowercase kebab-case slugs that name the category of the report (`cost-spike`, `tracking-gap`), not the specific entity. Reuse a slug the project already uses before you coin a new one. Near-miss formats are normalized to slugs, and a tag that is empty or longer than 50 characters after normalization is rejected.'
            ),
        idempotency_key: zod
            .string()
            .max(signalsScoutEmitReportBodyIdempotencyKeyMax)
            .nullish()
            .describe(
                "Optional name for this emission, unique within a scout's run or within a person's own reports. Reuse it verbatim to retry a call whose outcome you don't know (a timeout, a dropped connection): the retry returns the report the first call authored, with `idempotent_replay` true, instead of a second report. Omit it and the report's own content is the key, which covers a retry of the identical call — pass one when a retry might reword the report."
            ),
    })
    .describe(
        'Request body for the scout `emit-report` action and the inbox report `create` action. A scout run is\ntaken from the URL path; a person is the authenticated caller.'
    )

/**
 * Fire `emit_signal` with `source_product = signals_scout`. The `finding_id` is baked into the deterministic `Signal.source_id = run:<id>:finding:<id>` for traceability, but this is NOT idempotent — a second call with the same `finding_id` emits a second signal, so do not retry an emit that may have already succeeded.
 * @summary Emit a finding for a run
 */
export const signalsScoutEmitSignalBodyDescriptionMax = 50000

export const signalsScoutEmitSignalBodyEvidenceMax = 20

export const signalsScoutEmitSignalBodyTagsItemMax = 50

export const signalsScoutEmitSignalBodyTagsMax = 10

export const signalsScoutEmitSignalBodyFindingIdMax = 100

export const SignalsScoutEmitSignalBody = /* @__PURE__ */ zod
    .object({
        description: zod
            .string()
            .max(signalsScoutEmitSignalBodyDescriptionMax)
            .describe("Canonical evidence-bundle prose. Becomes the signal's `description`."),
        evidence: zod
            .array(
                zod
                    .object({
                        source_product: zod
                            .string()
                            .describe(
                                'Source the citation came from (`error_tracking`, `session_replay`, `logs`, ...).'
                            ),
                        summary: zod
                            .string()
                            .describe('One-sentence prose about why this evidence supports the finding.'),
                        entity_id: zod
                            .string()
                            .nullish()
                            .describe('Optional ID of the cited entity (issue id, recording id, log query id).'),
                    })
                    .describe('One citation attached to a finding. Mirrors `SignalsScoutEvidenceEntry`.')
            )
            .max(signalsScoutEmitSignalBodyEvidenceMax)
            .describe('Citations supporting the finding. Capped at 20 entries.'),
        hypothesis: zod.string().nullish().describe('Optional one-line hypothesis the finding tests.'),
        severity: zod
            .union([
                zod
                    .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
                    .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'),
                zod.null(),
            ])
            .optional()
            .describe(
                'Optional severity tag — one of P0, P1, P2, P3, P4. Informational only.\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'
            ),
        dedupe_keys: zod
            .array(zod.string())
            .optional()
            .describe('Optional keys for downstream dedupe (e.g. `error_tracking_issue:<id>`).'),
        tags: zod
            .array(zod.string().max(signalsScoutEmitSignalBodyTagsItemMax))
            .max(signalsScoutEmitSignalBodyTagsMax)
            .optional()
            .describe(
                "Optional category tags as lowercase kebab-case slugs (e.g. `cost-spike`, `silent-failure`), max 10. Reuse the vocabulary in your `tags:<domain>:taxonomy` scratchpad entry when a tag fits; coin a new slug when a genuinely new category emerges. Near-miss formats are normalized to slugs; persisted in the signal's `extra.tags` and on the emission row."
            ),
        time_range: zod
            .union([
                zod.object({
                    date_from: zod.string().describe("ISO-8601 inclusive lower bound for the finding's window."),
                    date_to: zod.string().describe("ISO-8601 inclusive upper bound for the finding's window."),
                }),
                zod.null(),
            ])
            .optional()
            .describe('Optional time window the finding refers to.'),
        mcp_trace_id: zod.string().nullish().describe('Optional MCP trace id for cross-system debugging.'),
        finding_id: zod
            .string()
            .max(signalsScoutEmitSignalBodyFindingIdMax)
            .nullish()
            .describe(
                "Stable id for this finding, baked into the signal's source_id for traceability. NOT a dedupe key — re-emitting the same id creates another signal."
            ),
    })
    .describe('Request body for `emit-finding`. Run attribution is taken from the URL path.')

/**
 * Load one page in a real browser and return what makes it slow — most usefully the element the browser chose as the Largest Contentful Paint, and where the LCP time went. Field data says a route is slow; this says which element and why, so a finding can name it instead of guessing from source. Restricted to public PostHog pages: the browser signs in to nothing, so a page behind a login would report the login screen's numbers. One throttled cold load is not a p75 over real users — corroborate a field finding with it, never replace one. Capped at 5 audits per run.
 * @summary Run a Lighthouse audit for a run
 */
export const signalsScoutLighthouseAuditBodyUrlMax = 2000

export const signalsScoutLighthouseAuditBodyFormFactorDefault = `desktop`

export const SignalsScoutLighthouseAuditBody = /* @__PURE__ */ zod
    .object({
        url: zod
            .url()
            .max(signalsScoutLighthouseAuditBodyUrlMax)
            .describe(
                "The page to audit. Must be an https url on an allowed host — public PostHog pages only. Pages behind a login cannot be audited: the browser signs in to nothing, so it would measure the login screen and report its numbers as the page's. A url that redirects off the allowed hosts is rejected for the same reason."
            ),
        form_factor: zod
            .enum(['desktop', 'mobile'])
            .describe('\* `desktop` - desktop\n\* `mobile` - mobile')
            .default(signalsScoutLighthouseAuditBodyFormFactorDefault)
            .describe(
                'Which device profile to emulate. Desktop and mobile produce different numbers, so audit the one whose field data you are explaining.\n\n\* `desktop` - desktop\n\* `mobile` - mobile'
            ),
    })
    .describe('Request body for `scout-lighthouse-audit`: one page, one device profile.')

/**
 * Submit the assigned Monitoring check's evidence and verdict while the scout is running. Only the owning Monitoring scout can call this endpoint. The server derives the check, attempt, definition, and fixed window from the run. Validation errors record nothing: correct the fields and retry in the same run. An identical accepted submission is idempotent. This records an evaluation and leaves the report in Monitoring.
 * @summary Submit the result of an authored Monitoring check
 */
export const signalsScoutSubmitMonitoringResultBodyEvidenceReasonMax = 2000

export const signalsScoutSubmitMonitoringResultBodyExplanationMax = 16000

export const signalsScoutSubmitMonitoringResultBodyEvidenceRefsMax = 50

export const SignalsScoutSubmitMonitoringResultBody = /* @__PURE__ */ zod.object({
    evidence_status: zod
        .enum(['sufficient', 'insufficient', 'unsupported', 'errored'])
        .describe(
            '\* `sufficient` - Sufficient\n\* `insufficient` - Insufficient\n\* `unsupported` - Unsupported\n\* `errored` - Errored'
        )
        .describe(
            'Whether the fixed-window evidence is sufficient, insufficient, unsupported, or errored.\n\n\* `sufficient` - Sufficient\n\* `insufficient` - Insufficient\n\* `unsupported` - Unsupported\n\* `errored` - Errored'
        ),
    evidence_reason: zod
        .string()
        .min(1)
        .max(signalsScoutSubmitMonitoringResultBodyEvidenceReasonMax)
        .describe('Explain why the evidence supports this qualification. Must not be blank.'),
    expectation_matches: zod
        .boolean()
        .nullable()
        .describe(
            'Whether the authored expectation holds: a boolean for sufficient evidence, null for unsupported or errored evidence.'
        ),
    explanation: zod
        .string()
        .min(1)
        .max(signalsScoutSubmitMonitoringResultBodyExplanationMax)
        .describe("Explain the conclusion using evidence from the assignment's fixed window."),
    evidence_refs: zod
        .array(zod.string().min(1))
        .max(signalsScoutSubmitMonitoringResultBodyEvidenceRefsMax)
        .describe('Evidence references supporting the conclusion, or an empty list when none are available.'),
})

/**
 * The structured-output channel: record schema-validated records this run produced. Opt-in via the scout config's `structured_output_schema` (a JSON Schema describing one record) — without it the call fails closed, as it does for a dry-run scout (emit off). All-or-nothing: any invalid record fails the whole call with nothing written, so fix and resubmit the batch. Each accepted record lands in the project's event stream as a `$scout_structured_output` event — query them like any event (insights, SQL over `events`). Recording is idempotent: event ids are deterministic, so resubmitting an identical batch (e.g. retrying after a 503) cannot double-count.
 * @summary Record structured output for a run
 */
export const signalsScoutRecordOutputBodyRecordsItemSubjectMax = 200

export const signalsScoutRecordOutputBodyRecordsMax = 100

export const SignalsScoutRecordOutputBody = /* @__PURE__ */ zod
    .object({
        records: zod
            .array(
                zod
                    .object({
                        payload: zod
                            .record(zod.string(), zod.unknown())
                            .describe(
                                "The record itself, as a JSON object. Must validate against the scout config's `structured_output_schema` (shown in the run prompt); any invalid record fails the whole call with nothing written."
                            ),
                        subject: zod
                            .string()
                            .max(signalsScoutRecordOutputBodyRecordsItemSubjectMax)
                            .nullish()
                            .describe(
                                "Optional key naming what this record is about — a report id, URL, account key — so per-entity lookups don't need to parse `payload`. Omit for a run-level record."
                            ),
                    })
                    .describe('One record submitted through `scout-record-output`.')
            )
            .min(1)
            .max(signalsScoutRecordOutputBodyRecordsMax)
            .describe(
                "Records to record, each validated against the scout config's `structured_output_schema`. All-or-nothing: if any record fails validation, nothing is written and the error names the failing records. Capped at 100 per call; batch per-entity judgments rather than calling once per record."
            ),
    })
    .describe('Request body for `scout-record-output`: a batch of schema-validated records.')

/**
 * Stop a check that is no longer worth running — the claim it re-measures has changed, or a better check replaces it. Results it already recorded stay on the report. A check that has already finished cannot be cancelled.
 * @summary Cancel a follow-up check
 */
export const SignalsScoutReportCheckCancelBody = /* @__PURE__ */ zod
    .object({
        check_id: zod.uuid().describe('The check to stop. Its recorded results stay on the report.'),
    })
    .describe('Request body for `scout-report-check-cancel`.')

/**
 * Schedule a re-measurement of a report's claim, so whether the fix held becomes a stored fact instead of something a future run has to remember to look for. A `metric_threshold` check runs one bounded Trends query and compares the result. An `agent` check runs a scout instead, for a claim no single number settles.
 * @summary Write a follow-up check on a report
 */
export const signalsScoutReportCheckCreateBodyTitleMax = 200

export const signalsScoutReportCheckCreateBodyRationaleMax = 2000

export const signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOnePurposeDefault = `expectation`
export const signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOneReferencePeriodMinutesExclusiveMin = 0
export const signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOneReferencePeriodMinutesMax = 527040

export const signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOneBaselinePeriodMinutesOneExclusiveMin = 0
export const signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOneBaselinePeriodMinutesOneMax = 527040

export const signalsScoutReportCheckCreateBodyConfigOneOneUnitOneMax = 40

export const signalsScoutReportCheckCreateBodyConfigOneTwoInstructionsMax = 2000

export const signalsScoutReportCheckCreateBodyConfigOneTwoSkillNameOneMax = 200

export const signalsScoutReportCheckCreateBodyConfigOneTwoProbeHintsMax = 5

export const signalsScoutReportCheckCreateBodyRunIntervalMinutesMin = 360
export const signalsScoutReportCheckCreateBodyRunIntervalMinutesMax = 129600

export const signalsScoutReportCheckCreateBodyRunsRemainingMax = 10

export const SignalsScoutReportCheckCreateBody = /* @__PURE__ */ zod
    .object({
        title: zod
            .string()
            .max(signalsScoutReportCheckCreateBodyTitleMax)
            .describe('Short label for the expectation, e.g. `Checkout 500s stay below 10 a day`.'),
        rationale: zod
            .string()
            .max(signalsScoutReportCheckCreateBodyRationaleMax)
            .optional()
            .describe('Why the check is worth running.'),
        kind: zod
            .enum(['metric_threshold', 'agent'])
            .describe('\* `metric_threshold` - Metric Threshold\n\* `agent` - Agent')
            .describe('How the check is evaluated.\n\n\* `metric_threshold` - Metric Threshold\n\* `agent` - Agent'),
        config: zod
            .union([
                zod
                    .object({
                        metric_id: zod
                            .union([zod.string(), zod.null()])
                            .optional()
                            .describe(
                                "Identifier of a metric on the report whose query this check measures. The metric's query is copied into `query` when the check is created."
                            ),
                        query: zod
                            .union([zod.record(zod.string(), zod.unknown()), zod.null()])
                            .optional()
                            .describe(
                                'Live InsightVizNode wrapping one TrendsQuery: supplied by the caller, or copied from the named metric when the check is created. `dateRange.date_from` must be a relative window such as `-13d`, and `date_to` must be empty, so the check measures the days before each run rather than the days before it was written. The query must produce exactly one output series: use one event or action series, or combine up to ten of them with exactly one formula. Use no breakdown and no compare mode. A `trendsFilter.display` of `Metric` turns compare mode on, so `metricShowChange` is switched off for you unless `metricSummary` is `latest`, which keeps compare mode off already.'
                            ),
                        monitoring: zod
                            .union([
                                zod.object({
                                    purpose: zod
                                        .enum(['expectation', 'minimum_evidence'])
                                        .default(
                                            signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOnePurposeDefault
                                        )
                                        .describe(
                                            '`expectation` evaluates whether the implementation met its target. `minimum_evidence` checks a fixed minimum sample count: meeting it passes the guard; missing it is inconclusive and requires assessment, never an implementation failure. Use a positive whole-number `gte` target on one unsampled raw count.'
                                        ),
                                    reference_period_minutes: zod
                                        .number()
                                        .gt(
                                            signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOneReferencePeriodMinutesExclusiveMin
                                        )
                                        .max(
                                            signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOneReferencePeriodMinutesMax
                                        )
                                        .describe(
                                            'The period the comparison target describes, in minutes. Independent of the soak and run schedule.'
                                        ),
                                    threshold_scaling: zod
                                        .enum(['linear', 'fixed'])
                                        .describe(
                                            'How the target applies to a measurement from Monitoring start to the observation time. `linear` multiplies the target by elapsed minutes \/ reference_period_minutes and requires an additive event count or property sum. `fixed` keeps the target unchanged, including for rates and averages. This definition does not enable Monitoring execution.'
                                        ),
                                    baseline_period_minutes: zod
                                        .union([
                                            zod
                                                .number()
                                                .gt(
                                                    signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOneBaselinePeriodMinutesOneExclusiveMin
                                                )
                                                .max(
                                                    signalsScoutReportCheckCreateBodyConfigOneOneMonitoringOneBaselinePeriodMinutesOneMax
                                                ),
                                            zod.null(),
                                        ])
                                        .optional()
                                        .describe(
                                            'The actual period measured by baseline_value, in minutes. Required when a baseline is supplied.'
                                        ),
                                }),
                                zod.null(),
                            ])
                            .optional()
                            .describe(
                                "Optional Monitoring measurement definition, available only with the organization's Monitoring rollout. Measurements cover Monitoring start through the observation time. Omit for existing whole-window checks."
                            ),
                        comparison: zod
                            .object({
                                operator: zod.enum(['lte', 'gte', 'between']).describe('`lte`, `gte`, or `between`.'),
                                value: zod
                                    .union([zod.number(), zod.null()])
                                    .optional()
                                    .describe('The bound for `lte` and `gte`; unused by `between`.'),
                                bounds: zod
                                    .union([
                                        zod.object({
                                            lower: zod.number(),
                                            upper: zod.number(),
                                        }),
                                        zod.null(),
                                    ])
                                    .optional()
                                    .describe('The inclusive range for `between`; unused by `lte` and `gte`.'),
                            })
                            .describe('What the measured value must satisfy to pass.'),
                        baseline_value: zod
                            .union([zod.number(), zod.null()])
                            .optional()
                            .describe(
                                'The value observed when the check was written, recorded on each result for context.'
                            ),
                        metric_kind: zod
                            .union([
                                zod.enum([
                                    'affected_users',
                                    'affected_sessions',
                                    'occurrences',
                                    'conversion_rate',
                                    'error_rate',
                                    'duration',
                                    'revenue',
                                    'custom',
                                ]),
                                zod.null(),
                            ])
                            .optional()
                            .describe('How to draw this measurement; copied from a referenced metric.'),
                        value_format: zod
                            .union([
                                zod.enum([
                                    'number',
                                    'count',
                                    'percentage',
                                    'percentage_scaled',
                                    'duration',
                                    'currency',
                                ]),
                                zod.null(),
                            ])
                            .optional()
                            .describe('How to format measured values; copied from a referenced metric.'),
                        unit: zod
                            .union([
                                zod.string().max(signalsScoutReportCheckCreateBodyConfigOneOneUnitOneMax),
                                zod.null(),
                            ])
                            .optional()
                            .describe('Optional value suffix.'),
                    })
                    .describe(
                        "A deterministic check: measure one number, compare it, record the verdict.\n\nThe number comes either from a metric the report already shows (``metric_id``) or from a query\nthe author supplies. Both end up in the same runner, so a supplied query must satisfy the live\nmetric contract — the node allowlist, the bounded window, and the single-output-series rule.\n\nA caller names one source. When it names a metric, the create path copies that metric's query\ninto ``query`` before the row is stored, so the check keeps measuring what its author saw even if\nthe report's metric is later rewritten under the same id; ``metric_id`` stays as provenance.\n\nUnknown keys are refused rather than ignored, so a misspelled field name is reported instead of\nbeing dropped in silence and stored as it arrived."
                    ),
                zod
                    .object({
                        instructions: zod
                            .string()
                            .max(signalsScoutReportCheckCreateBodyConfigOneTwoInstructionsMax)
                            .describe("What the run must establish, in the author's own words."),
                        skill_name: zod
                            .union([
                                zod.string().max(signalsScoutReportCheckCreateBodyConfigOneTwoSkillNameOneMax),
                                zod.null(),
                            ])
                            .optional()
                            .describe(
                                "Scout skill that runs the check. Omit it to run on the fleet's follow-up scout, which is the right lane for a report no scout authored."
                            ),
                        probe_hints: zod
                            .array(zod.string())
                            .max(signalsScoutReportCheckCreateBodyConfigOneTwoProbeHintsMax)
                            .optional()
                            .describe(
                                'Concrete places to look, such as an issue id, a service name, or a query to repeat.'
                            ),
                    })
                    .describe(
                        'A check a scout run answers: re-probe the report\'s claim and record one verdict.\n\nThe kind for a claim no single number settles. A resolved error-tracking report is the usual\ncase: \"did the exception stop?\" needs the issue looked up, its recent events read, and the\nstack compared against what the fix changed, which is a run rather than a comparison.\n\nEverything here is prompt material a scout reads, so it is untrusted by construction: it renders\nin the run block the agent is told to weigh, never in the instructions it is told to follow. The\nverdict still comes back through `scout-check-record-result`, so instructions cannot widen what\na check run may write.\n\n``skill_name`` names the lane. Most reports are pipeline-authored and have no scout behind them,\nso it is optional: a check that names none runs on the fleet\'s follow-up scout\n(see ``report_check_agent.FALLBACK_CHECK_SKILL_NAME``).'
                    ),
            ])
            .describe('What the check measures and what the result must satisfy; the shape depends on `kind`.'),
        next_run_at: zod.iso
            .datetime({ offset: true })
            .optional()
            .describe(
                'When to first evaluate the check. Must be in the future and within 90 days. Defaults to 7 days from now.'
            ),
        run_interval_minutes: zod
            .number()
            .min(signalsScoutReportCheckCreateBodyRunIntervalMinutesMin)
            .max(signalsScoutReportCheckCreateBodyRunIntervalMinutesMax)
            .nullish()
            .describe(
                'Gap between runs for a recurring check, between 360 and 129600 minutes. Omit for a one-shot check.'
            ),
        runs_remaining: zod
            .number()
            .min(1)
            .max(signalsScoutReportCheckCreateBodyRunsRemainingMax)
            .optional()
            .describe('How many times to evaluate the check, at most 10. Defaults to 1.'),
        expires_at: zod.iso
            .datetime({ offset: true })
            .optional()
            .describe(
                'Horizon after which the check retires unrun. Defaults to 30 days after the last scheduled run, or the 90-day horizon if that comes first.'
            ),
        report_id: zod.uuid().describe('The report the check attaches to.'),
    })
    .describe(
        'Request body for `scout-report-check-create`: one forward-looking check on a report.\n\nThe REST body plus the report it attaches to. Subclassed rather than restated so the schedule\nbounds a scout writes under are the ones the endpoint enforces, with no second copy to drift.'
    )

/**
 * Ask to message a person or channel through one of the scout config's routes (`output_destinations.messages`). Name the route `key`, never a recipient. Outside a dry run the message must point at a report this run wrote or edited. Nothing is posted during the run: the message is queued and sent when the run ends, and a second call with the same route and `dedupe_key` replaces it. Each scout has its own limit on messages in any 24 hours, set on its config, and a route and key sent in the last 30 days is refused as a duplicate.
 * @summary Send a message through an owner-set route
 */
export const signalsScoutSendMessageBodyRouteMax = 64

export const signalsScoutSendMessageBodyReportIdMax = 64

export const signalsScoutSendMessageBodyTitleMax = 80

export const signalsScoutSendMessageBodyBodyMax = 500

export const signalsScoutSendMessageBodyDedupeKeyMax = 200

export const SignalsScoutSendMessageBody = /* @__PURE__ */ zod
    .object({
        route: zod
            .string()
            .max(signalsScoutSendMessageBodyRouteMax)
            .describe(
                "Key of the route to send on, from the scout config's `output_destinations.messages`. The route decides who receives the message; the scout never names a recipient."
            ),
        report_id: zod
            .string()
            .max(signalsScoutSendMessageBodyReportIdMax)
            .nullish()
            .describe(
                'Id of the report this message is about. Required unless the scout is on a dry run. The report must belong to this project and must have been written or edited by this run.'
            ),
        title: zod
            .string()
            .max(signalsScoutSendMessageBodyTitleMax)
            .describe('Short plain-text title. At most 80 characters.'),
        body: zod
            .string()
            .max(signalsScoutSendMessageBodyBodyMax)
            .describe(
                'Markdown body with the links the reader needs. At most 500 characters. A link whose label looks like an address on another host is shown as the bare URL.'
            ),
        dedupe_key: zod
            .string()
            .max(signalsScoutSendMessageBodyDedupeKeyMax)
            .describe(
                'Stable id for the subject of the message, for example `pr-12345`. A message whose route and key were sent in the last 30 days is refused as a duplicate. A second call in the same run with the same route and key replaces the queued message.'
            ),
    })
    .describe('Request body for `scout-send-message`: one message on an owner-set route.')

/**
 * Batched form of the per-run emissions endpoint: return the findings every requested `SignalScoutRun` emitted, flattened newest-first, in a single request. Each row carries its `run_id`, so the caller can regroup by run. The findings UI uses this to load the whole recent window in one round-trip instead of one request per run. Strictly team-scoped — run ids belonging to another team contribute no rows (no per-run 404; one stale id never fails the batch).
 * @summary List emitted findings for many runs at once
 */
export const signalsScoutRunsEmissionsBatchBodyRunIdsMax = 200

export const SignalsScoutRunsEmissionsBatchBody = /* @__PURE__ */ zod
    .object({
        run_ids: zod
            .array(zod.uuid())
            .max(signalsScoutRunsEmissionsBatchBodyRunIdsMax)
            .describe(
                'UUIDs of the `SignalScoutRun` rows to resolve in one batch. Run ids belonging to another team are silently ignored (they contribute no rows) rather than failing the whole request. Capped at 200 ids per call.'
            ),
    })
    .describe(
        "Request body for the batched emissions \/ emission-reports lookups: the set of run UUIDs to\nresolve in one call. Collapses the findings UI's old per-run fan-out (one request — and for the\nreports lookup, one ClickHouse round-trip — per emitted run) into a single request."
    )

/**
 * Batched form of the per-run emission-reports endpoint. For every finding the requested runs emitted, resolve the inbox `SignalReport` (if any) its signal grouped into — all in a single ClickHouse round-trip rather than one query per run, which is what made the findings page slow to open. `report` is null when a finding hasn't grouped yet, was de-duplicated, or its signal was deleted. Strictly team-scoped — run ids belonging to another team contribute no rows.
 * @summary List the inbox reports many runs' findings linked to
 */
export const signalsScoutRunsEmissionReportsBatchBodyRunIdsMax = 200

export const SignalsScoutRunsEmissionReportsBatchBody = /* @__PURE__ */ zod
    .object({
        run_ids: zod
            .array(zod.uuid())
            .max(signalsScoutRunsEmissionReportsBatchBodyRunIdsMax)
            .describe(
                'UUIDs of the `SignalScoutRun` rows to resolve in one batch. Run ids belonging to another team are silently ignored (they contribute no rows) rather than failing the whole request. Capped at 200 ids per call.'
            ),
    })
    .describe(
        "Request body for the batched emissions \/ emission-reports lookups: the set of run UUIDs to\nresolve in one call. Collapses the findings UI's old per-run fan-out (one request — and for the\nreports lookup, one ClickHouse round-trip — per emitted run) into a single request."
    )

/**
 * Upsert a memory keyed on `(team, key)`. Re-using a key updates the existing entry in place. A write carries the entry's whole state, so `expires_at` is set when passed and cleared when omitted. Pass `if_updated_at` to write only when the entry is still the one you read. A write onto an expired entry succeeds, and the response's `revived_expiry` reports the expiry it replaced.
 * @summary Remember a scratchpad entry
 */
export const signalsScoutScratchpadRememberBodyKeyMax = 300

export const signalsScoutScratchpadRememberBodyContentMax = 50000

export const SignalsScoutScratchpadRememberBody = /* @__PURE__ */ zod
    .object({
        key: zod
            .string()
            .max(signalsScoutScratchpadRememberBodyKeyMax)
            .describe(
                "Short stable ID for what you're tracking, e.g. `noise:<fingerprint>`; max 300 chars, the note goes in `content`. Unique per team; re-using a key overwrites the entry. Never embed a date, timestamp, or run id (that mints a new row every run). For run state, use one fixed key and keep the timestamp in `content`."
            ),
        content: zod
            .string()
            .max(signalsScoutScratchpadRememberBodyContentMax)
            .describe(
                'Markdown to write. Future prompts read it verbatim and people read it directly, so structured Markdown (headings, bullets, inline code for ids) is easier to skim than a wall of prose.'
            ),
        run_id: zod
            .uuid()
            .nullish()
            .describe(
                "Run that authored this memory; persisted as `created_by_run_id` for lineage. Best-effort — a `run_id` that is unparseable, or that isn't a run on this project, is dropped rather than rejected, so the memory write is never lost. Omit it and the lineage still lands: a write from a scout sandbox is attributed to that sandbox's own run. A report-pipeline caller is attributed by its stage and does not pass one."
            ),
        expires_at: zod
            .string()
            .nullish()
            .describe(
                "Optional ISO-8601 expiry for a memory that's only true for a while (a cooldown, a window you're watching). After this time the entry drops out of searches, so you don't have to come back and forget it. Omit for a durable memory — every write sets the whole entry, so omitting it on a later write clears an expiry set earlier. Best-effort — a value that can't be parsed or is already in the past is dropped (the memory stays durable), not rejected, so the memory write is never lost."
            ),
        if_updated_at: zod
            .string()
            .optional()
            .describe(
                "Optional precondition: the `updated_at` you read for this key from `scout-scratchpad-search`, sent back unchanged. The write happens only when the stored entry still has this `updated_at`. When the entry changed since you read it, or no entry has this key, nothing is written and the call returns 409 with the entry's current `updated_at`. Read the entry again and decide. Omit it to overwrite unconditionally. A value that can't be parsed is rejected, not dropped."
            ),
    })
    .describe('Request body for `remember`.')

/**
 * Delete one scout memory by its exact key, so no scout reads it again. Use this to prune entries a skill change left stale. Returns `deleted=false` if no entry has that key. Requires editor access to skills, because the scratchpad steers the scout agents.
 * @summary Delete a scratchpad entry by key
 */
export const signalsScoutScratchpadDiscardBodyKeyMax = 300

export const SignalsScoutScratchpadDiscardBody = /* @__PURE__ */ zod
    .object({
        key: zod.string().max(signalsScoutScratchpadDiscardBodyKeyMax).describe('Memory key to delete.'),
    })
    .describe('Request body for `forget`.')

/**
 * Delete an entry by key. Returns `deleted=false` if no row matched. A memory upkeep scout run is refused, because it retires entries by expiry so their history stays readable.
 * @summary Forget a scratchpad entry by key
 */
export const signalsScoutScratchpadForgetBodyKeyMax = 300

export const SignalsScoutScratchpadForgetBody = /* @__PURE__ */ zod
    .object({
        key: zod.string().max(signalsScoutScratchpadForgetBodyKeyMax).describe('Memory key to delete.'),
    })
    .describe('Request body for `forget`.')

/**
 * Change the description of your space, replace its goals, or both.
 * @summary Update the space your scout runs in
 */
export const signalsScoutSpacePartialUpdateBodyDescriptionMax = 2000

export const signalsScoutSpacePartialUpdateBodyGoalsItemTextMax = 500

export const signalsScoutSpacePartialUpdateBodyGoalsItemInsightShortIdMax = 12

export const signalsScoutSpacePartialUpdateBodyGoalsMax = 10

export const SignalsScoutSpacePartialUpdateBody = /* @__PURE__ */ zod.object({
    description: zod
        .string()
        .max(signalsScoutSpacePartialUpdateBodyDescriptionMax)
        .optional()
        .describe('What Self-driving should handle in the space.'),
    goals: zod
        .array(
            zod.object({
                text: zod
                    .string()
                    .max(signalsScoutSpacePartialUpdateBodyGoalsItemTextMax)
                    .describe('What the space is trying to achieve, in a sentence.'),
                insight_short_id: zod
                    .string()
                    .max(signalsScoutSpacePartialUpdateBodyGoalsItemInsightShortIdMax)
                    .nullish()
                    .describe(
                        'Short ID of a saved insight that shows the goal. Give one only when you confirmed it exists.'
                    ),
            })
        )
        .max(signalsScoutSpacePartialUpdateBodyGoalsMax)
        .optional()
        .describe("The space's goals, in order. Replaces the whole list."),
})

/**
 * Replace the whole context document with new markdown. Send the version you read. On a conflict, read the space again and retry once. Do not rewrite or delete text that a person wrote.
 * @summary Replace the context document of your space
 */
export const signalsScoutSpaceContextUpdateBodyBaseVersionMin = 0

export const SignalsScoutSpaceContextUpdateBody = /* @__PURE__ */ zod.object({
    markdown: zod.string().describe('The whole new document, as markdown. At most 100000 bytes.'),
    base_version: zod
        .number()
        .min(signalsScoutSpaceContextUpdateBodyBaseVersionMin)
        .describe('The `version` you read. The write is refused when the document changed after it.'),
})

/**
 * File existing reports of the project into your space. The reports you emit are filed there without this call.
 * @summary File reports into your space
 */
export const signalsScoutSpaceReportsCreateBodyReportIdsMax = 100

export const SignalsScoutSpaceReportsCreateBody = /* @__PURE__ */ zod.object({
    report_ids: zod
        .array(zod.uuid())
        .min(1)
        .max(signalsScoutSpaceReportsCreateBodyReportIdsMax)
        .describe('Reports to put in the space. A report that is already in the space stays as it is.'),
})

/**
 * Create the space that a first-space setup decided on, in one call: its name, description, goals, context document, scouts and reports. Only the first-space scout may call it, once per run.
 * @summary Write the first space
 */
export const signalsScoutSpaceSetupCreateBodyNameMax = 100

export const signalsScoutSpaceSetupCreateBodyDescriptionMax = 2000

export const signalsScoutSpaceSetupCreateBodyGoalsItemTextMax = 500

export const signalsScoutSpaceSetupCreateBodyGoalsItemInsightShortIdMax = 12

export const signalsScoutSpaceSetupCreateBodyGoalsMax = 3

export const signalsScoutSpaceSetupCreateBodyAttachScoutsItemMax = 200

export const signalsScoutSpaceSetupCreateBodyAttachScoutsMax = 50

export const signalsScoutSpaceSetupCreateBodyCreateScoutsItemDisplayNameMax = 200

export const signalsScoutSpaceSetupCreateBodyCreateScoutsItemInstructionsMax = 20000

export const signalsScoutSpaceSetupCreateBodyCreateScoutsItemTagsItemMax = 50

export const signalsScoutSpaceSetupCreateBodyCreateScoutsItemTagsMax = 10

export const signalsScoutSpaceSetupCreateBodyCreateScoutsMax = 3

export const signalsScoutSpaceSetupCreateBodyReportIdsMax = 50

export const SignalsScoutSpaceSetupCreateBody = /* @__PURE__ */ zod.object({
    name: zod.string().max(signalsScoutSpaceSetupCreateBodyNameMax).describe('Name of the space to create.'),
    description: zod
        .string()
        .max(signalsScoutSpaceSetupCreateBodyDescriptionMax)
        .describe('What Self-driving should handle in the space.'),
    goals: zod
        .array(
            zod.object({
                text: zod
                    .string()
                    .max(signalsScoutSpaceSetupCreateBodyGoalsItemTextMax)
                    .describe('What the space is trying to achieve, in a sentence.'),
                insight_short_id: zod
                    .string()
                    .max(signalsScoutSpaceSetupCreateBodyGoalsItemInsightShortIdMax)
                    .nullish()
                    .describe(
                        'Short ID of a saved insight that shows the goal. Give one only when you confirmed it exists.'
                    ),
            })
        )
        .min(1)
        .max(signalsScoutSpaceSetupCreateBodyGoalsMax)
        .describe('One to three goals for the space, in order.'),
    context_markdown: zod
        .string()
        .describe(
            'The context document, as markdown. State only what you verified. Put what you could not determine under “Open questions”.'
        ),
    attach_scouts: zod
        .array(zod.string().max(signalsScoutSpaceSetupCreateBodyAttachScoutsItemMax))
        .max(signalsScoutSpaceSetupCreateBodyAttachScoutsMax)
        .optional()
        .describe('Skill names of existing scouts to put in the space.'),
    create_scouts: zod
        .array(
            zod.object({
                display_name: zod
                    .string()
                    .max(signalsScoutSpaceSetupCreateBodyCreateScoutsItemDisplayNameMax)
                    .describe('Name of the new scout.'),
                instructions: zod
                    .string()
                    .max(signalsScoutSpaceSetupCreateBodyCreateScoutsItemInstructionsMax)
                    .describe("What the scout looks at and what it reports, limited to the space's area."),
                tags: zod
                    .array(zod.string().max(signalsScoutSpaceSetupCreateBodyCreateScoutsItemTagsItemMax))
                    .max(signalsScoutSpaceSetupCreateBodyCreateScoutsItemTagsMax)
                    .optional()
                    .describe('Tags for the new scout.'),
            })
        )
        .max(signalsScoutSpaceSetupCreateBodyCreateScoutsMax)
        .optional()
        .describe('Up to three new scouts to create in the space.'),
    report_ids: zod
        .array(zod.uuid())
        .max(signalsScoutSpaceSetupCreateBodyReportIdsMax)
        .optional()
        .describe('Recent reports whose content clearly belongs in the space.'),
})

/**
 * Propose a spec when two or more reports point at the same missing capability or the same cause. The spec waits as proposed until a person accepts or dismisses it.
 * @summary Propose a spec in your space
 */
export const signalsScoutSpaceSpecsCreateBodyTitleMax = 200

export const signalsScoutSpaceSpecsCreateBodyEvidenceReportIdsMax = 50

export const SignalsScoutSpaceSpecsCreateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(signalsScoutSpaceSpecsCreateBodyTitleMax).describe('Title of the spec.'),
    body_markdown: zod
        .string()
        .describe(
            'The body of the spec, as markdown. Cite insights, flags and other entities as markdown links to their pages in PostHog. At most 100000 bytes.'
        ),
    evidence_report_ids: zod
        .array(zod.uuid())
        .max(signalsScoutSpaceSpecsCreateBodyEvidenceReportIdsMax)
        .optional()
        .describe('The reports that point at the same missing capability or the same cause.'),
})

/**
 * Change the body or the evidence of a spec in your space. You cannot change its state.
 * @summary Update a spec in your space
 */
export const signalsScoutSpaceSpecsPartialUpdateBodyBaseVersionMin = 0

export const signalsScoutSpaceSpecsPartialUpdateBodyEvidenceReportIdsMax = 50

export const SignalsScoutSpaceSpecsPartialUpdateBody = /* @__PURE__ */ zod.object({
    body_markdown: zod
        .string()
        .optional()
        .describe('The whole new body, as markdown. Needs `base_version`. At most 100000 bytes.'),
    base_version: zod
        .number()
        .min(signalsScoutSpaceSpecsPartialUpdateBodyBaseVersionMin)
        .optional()
        .describe('The `body_version` you read. A body write is refused when the body changed after it.'),
    evidence_report_ids: zod
        .array(zod.uuid())
        .max(signalsScoutSpaceSpecsPartialUpdateBodyEvidenceReportIdsMax)
        .optional()
        .describe('The reports that the spec cites as evidence. Replaces the current list.'),
})

/**
 * Create a scout that reads the messages of the given Slack channels from the data warehouse and files inbox reports about what its goal asks for: problems and requests by default, highlights, unanswered questions, or a custom focus. Pass `instructions` to set what it reports instead. The scout records the Slack source as its owner, and a scheduled run is skipped when none of the channels has a new message.
 * @summary Create a Slack channel scout
 */
export const signalsSlackChannelScoutsCreateBodyDisplayNameMax = 200

export const signalsSlackChannelScoutsCreateBodyChannelIdsItemMax = 64

export const signalsSlackChannelScoutsCreateBodyChannelIdsMax = 20

export const signalsSlackChannelScoutsCreateBodyGoalDefault = `problems`
export const signalsSlackChannelScoutsCreateBodySteerMax = 4000

export const signalsSlackChannelScoutsCreateBodyInstructionsMax = 20000

export const signalsSlackChannelScoutsCreateBodyDescriptionMax = 1000

export const signalsSlackChannelScoutsCreateBodyRunCronScheduleMax = 100

export const SignalsSlackChannelScoutsCreateBody = /* @__PURE__ */ zod.object({
    display_name: zod
        .string()
        .max(signalsSlackChannelScoutsCreateBodyDisplayNameMax)
        .describe("Name shown wherever people identify this scout. The scout's skill name is generated from it."),
    source_id: zod.uuid().describe('Id of the Slack data warehouse source to read.'),
    channel_ids: zod
        .array(zod.string().max(signalsSlackChannelScoutsCreateBodyChannelIdsItemMax))
        .min(1)
        .max(signalsSlackChannelScoutsCreateBodyChannelIdsMax)
        .describe('Ids of the channels to read, at most 20. Every channel must already have synced its message table.'),
    goal: zod
        .enum(['problems', 'highlights', 'unanswered_questions', 'custom'])
        .describe(
            '\* `problems` - Problems and requests\n\* `highlights` - Highlights and announcements\n\* `unanswered_questions` - Unanswered questions\n\* `custom` - Custom'
        )
        .default(signalsSlackChannelScoutsCreateBodyGoalDefault)
        .describe(
            "What the scout reports. 'problems': bug reports, repeated requests, and complaints. 'highlights': announcements, decisions, and changes people should know about, where one message can be a report. 'unanswered_questions': questions with no reply after 24 hours, grouped by topic. 'custom': only what `steer` describes, so `steer` is required.\n\n\* `problems` - Problems and requests\n\* `highlights` - Highlights and announcements\n\* `unanswered_questions` - Unanswered questions\n\* `custom` - Custom"
        ),
    steer: zod
        .string()
        .max(signalsSlackChannelScoutsCreateBodySteerMax)
        .optional()
        .describe(
            "What the scout looks for in the messages, in plain words. With a preset goal it narrows the goal, and blank uses the goal's default focus. Required when `goal` is 'custom' and `instructions` is blank. Ignored when `instructions` is set."
        ),
    instructions: zod
        .string()
        .max(signalsSlackChannelScoutsCreateBodyInstructionsMax)
        .optional()
        .describe(
            "Optional drafted instructions, in markdown, that replace the default 'What to look for' and 'Each run' sections of the scout. Write what to look for in the messages, how to group them, and when to file a report. Do not list the channel tables: the scout text always lists them, and always keeps the rule against copying Slack user ids, names, or emails into a report. Blank uses the default sections."
        ),
    description: zod
        .string()
        .max(signalsSlackChannelScoutsCreateBodyDescriptionMax)
        .optional()
        .describe(
            'Optional one-sentence summary of what the scout reports, shown in the scout list. Blank uses a default that names the channels.'
        ),
    run_cron_schedule: zod
        .string()
        .max(signalsSlackChannelScoutsCreateBodyRunCronScheduleMax)
        .nullish()
        .describe(
            "Optional five-field cron expression evaluated in the project timezone, e.g. '0 9 \* \* 1-5'. Occurrences must be at least 30 minutes apart. Omit for the daily default."
        ),
})

export const SignalsSourceConfigsCreateBody = /* @__PURE__ */ zod.object({
    source_product: zod
        .enum([
            'session_replay',
            'llm_analytics',
            'github',
            'linear',
            'jira',
            'zendesk',
            'conversations',
            'error_tracking',
            'pganalyze',
            'signals_scout',
            'signals_check',
            'user_authored',
            'logs',
            'health_checks',
            'endpoints',
            'replay_vision',
            'analytics',
            'slack',
            'freshdesk',
            'freshservice',
            'front',
            'gorgias',
            'kustomer',
            'dixa',
            'plain',
            'gitlab',
            'gitea',
            'shortcut',
            'sentry',
            'rollbar',
            'bugsnag',
            'honeybadger',
            'raygun',
            'datadog',
            'snyk',
            'sonarqube',
            'semgrep',
            'rapid7_insightvm',
            'featurebase',
            'frill',
            'aha',
            'uservoice',
            'productboard',
            'canny',
            'asknicely',
            'retently',
            'appfigures',
            'appfollow',
            'judgeme_reviews',
            'intercom',
            'hubspot',
            'engineering_analytics',
            'google_search_console',
            'bing_webmaster_tools',
            'ahrefs',
            'semrush',
            'pagerduty',
            'opsgenie',
            'incident_io',
            'firehydrant',
            'squadcast',
            'servicenow',
            'solarwinds_service_desk',
            'grafana_irm',
            'xmatters',
            'betterstack',
            'newrelic',
            'trigger_dev',
            'checkly',
            'roark',
            'monte_carlo',
            'bigeye',
            'aws_security_hub',
            'aws_guardduty',
            'aws_inspector',
            'microsoft_defender_cloud_apps',
            'clickup',
            'wrike',
            'trello',
            'bugherd',
            'dynamics365',
            'zoho_crm',
            'planhat',
            'trustpilot',
            'okendo',
            'sleekplan',
            'bettermode',
            'discourse',
            'mintlify',
            'langsmith',
            'sprig',
            'gainsight_px',
            'dynatrace',
            'statuspage',
            'cronitor',
            'instatus',
            'rootly',
            'zenduty',
            'splunk_observability_cloud',
            'uptimerobot',
            'rootly_alerts',
            'incident_io_alerts',
            'firehydrant_alerts',
            'grafana_irm_alert_groups',
            'asana',
            'monday',
            'plane',
            'azure_devops',
            'helpscout',
            'decagon',
            'vitally',
            'intercom_tickets',
            'pylon',
            'usersnap',
            'typeform',
            'qualtrics',
            'surveymonkey',
            'formbricks',
            'survicate',
            'surveysparrow',
            'lacework',
            'orca_security',
            'tenable_vulnerability_management',
            'google_play_console',
            'azure_application_insights',
            'appsignal',
            'cursor',
            'github_dependabot',
            'github_code_scanning',
            'github_secret_scanning',
            'beamer',
            'beamer_nps',
            'chameleon',
            'etsy',
            'featurebase_surveys',
            'g2',
            'gumroad',
            'trustpilot_product_reviews',
            'uservoice_nps',
            'vitally_nps',
            'woocommerce',
            'yotpo',
            'airbrake',
            'amazon_cloudwatch',
            'logicmonitor',
            'mux',
            'sonarcloud',
            'checkmarx',
            'veracode',
            'veracode_sca',
            'semgrep_sca',
            'gitguardian',
            'infisical',
            'aws_macie',
            'sentinelone',
            'jfrog_xray',
            'dynatrace_security',
            'app_store_connect',
            'sentry_feedback',
        ])
        .describe(
            '\* `session_replay` - Session replay\n\* `llm_analytics` - LLM analytics\n\* `github` - GitHub\n\* `linear` - Linear\n\* `jira` - Jira\n\* `zendesk` - Zendesk\n\* `conversations` - Conversations\n\* `error_tracking` - Error tracking\n\* `pganalyze` - pganalyze\n\* `signals_scout` - Signals scout\n\* `signals_check` - Report check\n\* `user_authored` - Team member\n\* `logs` - Logs\n\* `health_checks` - Health checks\n\* `endpoints` - Endpoints\n\* `replay_vision` - Replay Vision\n\* `analytics` - Product analytics\n\* `slack` - Slack\n\* `freshdesk` - Freshdesk\n\* `freshservice` - Freshservice\n\* `front` - Front\n\* `gorgias` - Gorgias\n\* `kustomer` - Kustomer\n\* `dixa` - Dixa\n\* `plain` - Plain\n\* `gitlab` - GitLab\n\* `gitea` - Gitea\n\* `shortcut` - Shortcut\n\* `sentry` - Sentry\n\* `rollbar` - Rollbar\n\* `bugsnag` - Bugsnag\n\* `honeybadger` - Honeybadger\n\* `raygun` - Raygun\n\* `datadog` - Datadog\n\* `snyk` - Snyk\n\* `sonarqube` - SonarQube\n\* `semgrep` - Semgrep\n\* `rapid7_insightvm` - Rapid7 InsightVM\n\* `featurebase` - Featurebase\n\* `frill` - Frill\n\* `aha` - Aha\n\* `uservoice` - UserVoice\n\* `productboard` - Productboard\n\* `canny` - Canny\n\* `asknicely` - AskNicely\n\* `retently` - Retently\n\* `appfigures` - Appfigures\n\* `appfollow` - AppFollow\n\* `judgeme_reviews` - Judge.me\n\* `intercom` - Intercom\n\* `hubspot` - HubSpot\n\* `engineering_analytics` - Engineering analytics\n\* `google_search_console` - Google Search Console\n\* `bing_webmaster_tools` - Bing Webmaster Tools\n\* `ahrefs` - Ahrefs\n\* `semrush` - Semrush\n\* `pagerduty` - PagerDuty\n\* `opsgenie` - Opsgenie\n\* `incident_io` - incident.io\n\* `firehydrant` - FireHydrant\n\* `squadcast` - Squadcast\n\* `servicenow` - ServiceNow\n\* `solarwinds_service_desk` - SolarWinds Service Desk\n\* `grafana_irm` - Grafana IRM\n\* `xmatters` - xMatters\n\* `betterstack` - Better Stack\n\* `newrelic` - New Relic\n\* `trigger_dev` - Trigger.dev\n\* `checkly` - Checkly\n\* `roark` - Roark\n\* `monte_carlo` - Monte Carlo\n\* `bigeye` - Bigeye\n\* `aws_security_hub` - AWS Security Hub\n\* `aws_guardduty` - AWS GuardDuty\n\* `aws_inspector` - AWS Inspector\n\* `microsoft_defender_cloud_apps` - Microsoft Defender for Cloud Apps\n\* `clickup` - ClickUp\n\* `wrike` - Wrike\n\* `trello` - Trello\n\* `bugherd` - BugHerd\n\* `dynamics365` - Dynamics 365\n\* `zoho_crm` - Zoho CRM\n\* `planhat` - Planhat\n\* `trustpilot` - Trustpilot\n\* `okendo` - Okendo\n\* `sleekplan` - Sleekplan\n\* `bettermode` - Bettermode\n\* `discourse` - Discourse\n\* `mintlify` - Mintlify\n\* `langsmith` - LangSmith\n\* `sprig` - Sprig\n\* `gainsight_px` - Gainsight PX\n\* `dynatrace` - Dynatrace\n\* `statuspage` - Statuspage\n\* `cronitor` - Cronitor\n\* `instatus` - Instatus\n\* `rootly` - Rootly\n\* `zenduty` - Zenduty\n\* `splunk_observability_cloud` - Splunk Observability Cloud\n\* `uptimerobot` - UptimeRobot\n\* `rootly_alerts` - Rootly alerts\n\* `incident_io_alerts` - incident.io alerts\n\* `firehydrant_alerts` - FireHydrant alerts\n\* `grafana_irm_alert_groups` - Grafana IRM alert groups\n\* `asana` - Asana\n\* `monday` - monday.com\n\* `plane` - Plane\n\* `azure_devops` - Azure DevOps\n\* `helpscout` - Help Scout\n\* `decagon` - Decagon\n\* `vitally` - Vitally\n\* `intercom_tickets` - Intercom tickets\n\* `pylon` - Pylon\n\* `usersnap` - Usersnap\n\* `typeform` - Typeform\n\* `qualtrics` - Qualtrics\n\* `surveymonkey` - SurveyMonkey\n\* `formbricks` - Formbricks\n\* `survicate` - Survicate\n\* `surveysparrow` - SurveySparrow\n\* `lacework` - Lacework\n\* `orca_security` - Orca Security\n\* `tenable_vulnerability_management` - Tenable Vulnerability Management\n\* `google_play_console` - Google Play Console\n\* `azure_application_insights` - Azure Application Insights\n\* `appsignal` - AppSignal\n\* `cursor` - Cursor\n\* `github_dependabot` - GitHub Dependabot\n\* `github_code_scanning` - GitHub code scanning\n\* `github_secret_scanning` - GitHub secret scanning\n\* `beamer` - Beamer\n\* `beamer_nps` - Beamer NPS\n\* `chameleon` - Chameleon\n\* `etsy` - Etsy\n\* `featurebase_surveys` - Featurebase surveys\n\* `g2` - G2\n\* `gumroad` - Gumroad\n\* `trustpilot_product_reviews` - Trustpilot product reviews\n\* `uservoice_nps` - UserVoice NPS\n\* `vitally_nps` - Vitally NPS\n\* `woocommerce` - WooCommerce\n\* `yotpo` - Yotpo\n\* `airbrake` - Airbrake\n\* `amazon_cloudwatch` - Amazon CloudWatch\n\* `logicmonitor` - LogicMonitor\n\* `mux` - Mux\n\* `sonarcloud` - SonarCloud\n\* `checkmarx` - Checkmarx\n\* `veracode` - Veracode\n\* `veracode_sca` - Veracode SCA\n\* `semgrep_sca` - Semgrep Supply Chain\n\* `gitguardian` - GitGuardian\n\* `infisical` - Infisical\n\* `aws_macie` - AWS Macie\n\* `sentinelone` - SentinelOne\n\* `jfrog_xray` - JFrog Xray\n\* `dynatrace_security` - Dynatrace Application Security\n\* `app_store_connect` - App Store Connect\n\* `sentry_feedback` - Sentry user feedback'
        ),
    source_type: zod
        .enum([
            'session_analysis_cluster',
            'evaluation_report',
            'issue',
            'ticket',
            'issue_created',
            'issue_reopened',
            'issue_spiking',
            'cross_source_issue',
            'alert_state_change',
            'health_issue',
            'endpoint_execution_failed',
            'endpoint_breakdown_limit_exceeded',
            'scanner_finding',
            'anomaly_investigation',
            'feedback',
            'review',
            'ci_flaky_check',
            'ci_broken_default_branch',
            'ci_duration_regression',
            'search_opportunity',
            'incident',
        ])
        .describe(
            '\* `session_analysis_cluster` - Session analysis cluster\n\* `evaluation_report` - Evaluation report\n\* `issue` - Issue\n\* `ticket` - Ticket\n\* `issue_created` - Issue created\n\* `issue_reopened` - Issue reopened\n\* `issue_spiking` - Issue spiking\n\* `cross_source_issue` - Cross source issue\n\* `alert_state_change` - Alert state change\n\* `health_issue` - Health issue\n\* `endpoint_execution_failed` - Endpoint execution failed\n\* `endpoint_breakdown_limit_exceeded` - Endpoint breakdown limit exceeded\n\* `scanner_finding` - Scanner finding\n\* `anomaly_investigation` - Anomaly investigation\n\* `feedback` - Feedback\n\* `review` - Review\n\* `ci_flaky_check` - CI flaky check\n\* `ci_broken_default_branch` - CI broken default branch\n\* `ci_duration_regression` - CI duration regression\n\* `search_opportunity` - Search opportunity\n\* `incident` - Incident'
        ),
    enabled: zod.boolean().optional(),
    config: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe(
            "Per-source settings as a JSON object. Keys read by the emission actionability gate on sources that define one (most data warehouse imports, and Conversations): `steering` (string, max 2000 characters) holds the team's preferences about this source's records in plain language: what matters, what to skip, what's out of scope. The emission actionability gate applies it when deciding which records become signals; rules apply from the next sync and nothing already emitted is retracted. `default_not_actionable` (boolean, default false) flips the gate's default: instead of keeping every record the steering rules don't exclude, only records that clearly match the team's preferences are kept. Other sources store these keys without reading them yet; future pipeline stages will consume the same steering text. Some sources read additional keys, for example `recording_filters` and `sample_rate` for session analysis. The Linear issue source (`source_product=linear`, `source_type=issue`) reads `linear_team_ids` (list of Linear team id strings, max 100): the warehouse still syncs the whole Linear workspace, but only issues from those teams become signals. Omit the key or pass an empty list to use every team. Get the ids from the Linear integration's teams endpoint. Sources listed by the filter catalogs endpoint read `hogql_filter`: send a string boolean expression over the fields that endpoint lists for the source, for example `project_name = 'Core' AND NOT has(label_names, 'internal')`. Records that fail it never reach AI processing. It reads back as an object with the `expression` and the `catalog_version` it is pinned to; sending that object back unchanged keeps it. Set it with `config_set`, remove it with `config_remove`, and check an expression first with the filter preview endpoint. `filter_status` reports how emission went with the saved filter. Sources not in the catalog reject this key. The error tracking sources (`source_product=error_tracking`) read `issue_filters`: an object with a `properties` list of event property filters, the same shape error tracking alert filters use. The filter sees the issue's own fields (`name`, `description`, `severity`, `assignee`) and the properties of one exception: the first one for a new issue, the reopening one, or an example for a spike. Only issues that match become signals. The server compiles the filter and ignores any bytecode sent with it. Save the same filter on all three error tracking rows with `config_set`, and remove it with `config_remove`. Filters apply to future signals only, and they decide which issues are eligible. They are not a spend cap. The product analytics source (`source_product=analytics`, `source_type=anomaly_investigation`) accepts `alert_scope`: `investigated_only` (default) turns only insight alerts that the investigation agent confirmed into signals, `all_firing_alerts` also includes alerts without the investigation agent, and `off` turns no alerts into signals. Alert checks, notifications, and investigations still run with `off`. It also accepts `alert_allow_patterns` and `alert_block_patterns` (lists of up to 20 regex patterns, max 200 characters each). A pattern matches when it finds a match anywhere in the alert name or the insight name, and matching is case sensitive unless the pattern uses the `(?i)` flag. When allow patterns are set, an alert must match one of them. An alert that matches a block pattern is dropped, also when it matches an allow pattern. Patterns use RE2 syntax, which has no lookaround and no backreferences. Both keys apply to either `all_firing_alerts` or `investigated_only`. Other sources reject these keys."
        ),
    config_set: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe(
            'Top-level config keys to set atomically on update. Unspecified keys are preserved. Cannot be combined with config.'
        ),
    config_remove: zod
        .array(zod.string())
        .optional()
        .describe(
            'Top-level config keys to remove atomically on update. Missing keys are ignored. Cannot overlap config_set or be combined with config.'
        ),
})

export const SignalsSourceConfigsUpdateBody = /* @__PURE__ */ zod.object({
    source_product: zod
        .enum([
            'session_replay',
            'llm_analytics',
            'github',
            'linear',
            'jira',
            'zendesk',
            'conversations',
            'error_tracking',
            'pganalyze',
            'signals_scout',
            'signals_check',
            'user_authored',
            'logs',
            'health_checks',
            'endpoints',
            'replay_vision',
            'analytics',
            'slack',
            'freshdesk',
            'freshservice',
            'front',
            'gorgias',
            'kustomer',
            'dixa',
            'plain',
            'gitlab',
            'gitea',
            'shortcut',
            'sentry',
            'rollbar',
            'bugsnag',
            'honeybadger',
            'raygun',
            'datadog',
            'snyk',
            'sonarqube',
            'semgrep',
            'rapid7_insightvm',
            'featurebase',
            'frill',
            'aha',
            'uservoice',
            'productboard',
            'canny',
            'asknicely',
            'retently',
            'appfigures',
            'appfollow',
            'judgeme_reviews',
            'intercom',
            'hubspot',
            'engineering_analytics',
            'google_search_console',
            'bing_webmaster_tools',
            'ahrefs',
            'semrush',
            'pagerduty',
            'opsgenie',
            'incident_io',
            'firehydrant',
            'squadcast',
            'servicenow',
            'solarwinds_service_desk',
            'grafana_irm',
            'xmatters',
            'betterstack',
            'newrelic',
            'trigger_dev',
            'checkly',
            'roark',
            'monte_carlo',
            'bigeye',
            'aws_security_hub',
            'aws_guardduty',
            'aws_inspector',
            'microsoft_defender_cloud_apps',
            'clickup',
            'wrike',
            'trello',
            'bugherd',
            'dynamics365',
            'zoho_crm',
            'planhat',
            'trustpilot',
            'okendo',
            'sleekplan',
            'bettermode',
            'discourse',
            'mintlify',
            'langsmith',
            'sprig',
            'gainsight_px',
            'dynatrace',
            'statuspage',
            'cronitor',
            'instatus',
            'rootly',
            'zenduty',
            'splunk_observability_cloud',
            'uptimerobot',
            'rootly_alerts',
            'incident_io_alerts',
            'firehydrant_alerts',
            'grafana_irm_alert_groups',
            'asana',
            'monday',
            'plane',
            'azure_devops',
            'helpscout',
            'decagon',
            'vitally',
            'intercom_tickets',
            'pylon',
            'usersnap',
            'typeform',
            'qualtrics',
            'surveymonkey',
            'formbricks',
            'survicate',
            'surveysparrow',
            'lacework',
            'orca_security',
            'tenable_vulnerability_management',
            'google_play_console',
            'azure_application_insights',
            'appsignal',
            'cursor',
            'github_dependabot',
            'github_code_scanning',
            'github_secret_scanning',
            'beamer',
            'beamer_nps',
            'chameleon',
            'etsy',
            'featurebase_surveys',
            'g2',
            'gumroad',
            'trustpilot_product_reviews',
            'uservoice_nps',
            'vitally_nps',
            'woocommerce',
            'yotpo',
            'airbrake',
            'amazon_cloudwatch',
            'logicmonitor',
            'mux',
            'sonarcloud',
            'checkmarx',
            'veracode',
            'veracode_sca',
            'semgrep_sca',
            'gitguardian',
            'infisical',
            'aws_macie',
            'sentinelone',
            'jfrog_xray',
            'dynatrace_security',
            'app_store_connect',
            'sentry_feedback',
        ])
        .describe(
            '\* `session_replay` - Session replay\n\* `llm_analytics` - LLM analytics\n\* `github` - GitHub\n\* `linear` - Linear\n\* `jira` - Jira\n\* `zendesk` - Zendesk\n\* `conversations` - Conversations\n\* `error_tracking` - Error tracking\n\* `pganalyze` - pganalyze\n\* `signals_scout` - Signals scout\n\* `signals_check` - Report check\n\* `user_authored` - Team member\n\* `logs` - Logs\n\* `health_checks` - Health checks\n\* `endpoints` - Endpoints\n\* `replay_vision` - Replay Vision\n\* `analytics` - Product analytics\n\* `slack` - Slack\n\* `freshdesk` - Freshdesk\n\* `freshservice` - Freshservice\n\* `front` - Front\n\* `gorgias` - Gorgias\n\* `kustomer` - Kustomer\n\* `dixa` - Dixa\n\* `plain` - Plain\n\* `gitlab` - GitLab\n\* `gitea` - Gitea\n\* `shortcut` - Shortcut\n\* `sentry` - Sentry\n\* `rollbar` - Rollbar\n\* `bugsnag` - Bugsnag\n\* `honeybadger` - Honeybadger\n\* `raygun` - Raygun\n\* `datadog` - Datadog\n\* `snyk` - Snyk\n\* `sonarqube` - SonarQube\n\* `semgrep` - Semgrep\n\* `rapid7_insightvm` - Rapid7 InsightVM\n\* `featurebase` - Featurebase\n\* `frill` - Frill\n\* `aha` - Aha\n\* `uservoice` - UserVoice\n\* `productboard` - Productboard\n\* `canny` - Canny\n\* `asknicely` - AskNicely\n\* `retently` - Retently\n\* `appfigures` - Appfigures\n\* `appfollow` - AppFollow\n\* `judgeme_reviews` - Judge.me\n\* `intercom` - Intercom\n\* `hubspot` - HubSpot\n\* `engineering_analytics` - Engineering analytics\n\* `google_search_console` - Google Search Console\n\* `bing_webmaster_tools` - Bing Webmaster Tools\n\* `ahrefs` - Ahrefs\n\* `semrush` - Semrush\n\* `pagerduty` - PagerDuty\n\* `opsgenie` - Opsgenie\n\* `incident_io` - incident.io\n\* `firehydrant` - FireHydrant\n\* `squadcast` - Squadcast\n\* `servicenow` - ServiceNow\n\* `solarwinds_service_desk` - SolarWinds Service Desk\n\* `grafana_irm` - Grafana IRM\n\* `xmatters` - xMatters\n\* `betterstack` - Better Stack\n\* `newrelic` - New Relic\n\* `trigger_dev` - Trigger.dev\n\* `checkly` - Checkly\n\* `roark` - Roark\n\* `monte_carlo` - Monte Carlo\n\* `bigeye` - Bigeye\n\* `aws_security_hub` - AWS Security Hub\n\* `aws_guardduty` - AWS GuardDuty\n\* `aws_inspector` - AWS Inspector\n\* `microsoft_defender_cloud_apps` - Microsoft Defender for Cloud Apps\n\* `clickup` - ClickUp\n\* `wrike` - Wrike\n\* `trello` - Trello\n\* `bugherd` - BugHerd\n\* `dynamics365` - Dynamics 365\n\* `zoho_crm` - Zoho CRM\n\* `planhat` - Planhat\n\* `trustpilot` - Trustpilot\n\* `okendo` - Okendo\n\* `sleekplan` - Sleekplan\n\* `bettermode` - Bettermode\n\* `discourse` - Discourse\n\* `mintlify` - Mintlify\n\* `langsmith` - LangSmith\n\* `sprig` - Sprig\n\* `gainsight_px` - Gainsight PX\n\* `dynatrace` - Dynatrace\n\* `statuspage` - Statuspage\n\* `cronitor` - Cronitor\n\* `instatus` - Instatus\n\* `rootly` - Rootly\n\* `zenduty` - Zenduty\n\* `splunk_observability_cloud` - Splunk Observability Cloud\n\* `uptimerobot` - UptimeRobot\n\* `rootly_alerts` - Rootly alerts\n\* `incident_io_alerts` - incident.io alerts\n\* `firehydrant_alerts` - FireHydrant alerts\n\* `grafana_irm_alert_groups` - Grafana IRM alert groups\n\* `asana` - Asana\n\* `monday` - monday.com\n\* `plane` - Plane\n\* `azure_devops` - Azure DevOps\n\* `helpscout` - Help Scout\n\* `decagon` - Decagon\n\* `vitally` - Vitally\n\* `intercom_tickets` - Intercom tickets\n\* `pylon` - Pylon\n\* `usersnap` - Usersnap\n\* `typeform` - Typeform\n\* `qualtrics` - Qualtrics\n\* `surveymonkey` - SurveyMonkey\n\* `formbricks` - Formbricks\n\* `survicate` - Survicate\n\* `surveysparrow` - SurveySparrow\n\* `lacework` - Lacework\n\* `orca_security` - Orca Security\n\* `tenable_vulnerability_management` - Tenable Vulnerability Management\n\* `google_play_console` - Google Play Console\n\* `azure_application_insights` - Azure Application Insights\n\* `appsignal` - AppSignal\n\* `cursor` - Cursor\n\* `github_dependabot` - GitHub Dependabot\n\* `github_code_scanning` - GitHub code scanning\n\* `github_secret_scanning` - GitHub secret scanning\n\* `beamer` - Beamer\n\* `beamer_nps` - Beamer NPS\n\* `chameleon` - Chameleon\n\* `etsy` - Etsy\n\* `featurebase_surveys` - Featurebase surveys\n\* `g2` - G2\n\* `gumroad` - Gumroad\n\* `trustpilot_product_reviews` - Trustpilot product reviews\n\* `uservoice_nps` - UserVoice NPS\n\* `vitally_nps` - Vitally NPS\n\* `woocommerce` - WooCommerce\n\* `yotpo` - Yotpo\n\* `airbrake` - Airbrake\n\* `amazon_cloudwatch` - Amazon CloudWatch\n\* `logicmonitor` - LogicMonitor\n\* `mux` - Mux\n\* `sonarcloud` - SonarCloud\n\* `checkmarx` - Checkmarx\n\* `veracode` - Veracode\n\* `veracode_sca` - Veracode SCA\n\* `semgrep_sca` - Semgrep Supply Chain\n\* `gitguardian` - GitGuardian\n\* `infisical` - Infisical\n\* `aws_macie` - AWS Macie\n\* `sentinelone` - SentinelOne\n\* `jfrog_xray` - JFrog Xray\n\* `dynatrace_security` - Dynatrace Application Security\n\* `app_store_connect` - App Store Connect\n\* `sentry_feedback` - Sentry user feedback'
        ),
    source_type: zod
        .enum([
            'session_analysis_cluster',
            'evaluation_report',
            'issue',
            'ticket',
            'issue_created',
            'issue_reopened',
            'issue_spiking',
            'cross_source_issue',
            'alert_state_change',
            'health_issue',
            'endpoint_execution_failed',
            'endpoint_breakdown_limit_exceeded',
            'scanner_finding',
            'anomaly_investigation',
            'feedback',
            'review',
            'ci_flaky_check',
            'ci_broken_default_branch',
            'ci_duration_regression',
            'search_opportunity',
            'incident',
        ])
        .describe(
            '\* `session_analysis_cluster` - Session analysis cluster\n\* `evaluation_report` - Evaluation report\n\* `issue` - Issue\n\* `ticket` - Ticket\n\* `issue_created` - Issue created\n\* `issue_reopened` - Issue reopened\n\* `issue_spiking` - Issue spiking\n\* `cross_source_issue` - Cross source issue\n\* `alert_state_change` - Alert state change\n\* `health_issue` - Health issue\n\* `endpoint_execution_failed` - Endpoint execution failed\n\* `endpoint_breakdown_limit_exceeded` - Endpoint breakdown limit exceeded\n\* `scanner_finding` - Scanner finding\n\* `anomaly_investigation` - Anomaly investigation\n\* `feedback` - Feedback\n\* `review` - Review\n\* `ci_flaky_check` - CI flaky check\n\* `ci_broken_default_branch` - CI broken default branch\n\* `ci_duration_regression` - CI duration regression\n\* `search_opportunity` - Search opportunity\n\* `incident` - Incident'
        ),
    enabled: zod.boolean().optional(),
    config: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe(
            "Per-source settings as a JSON object. Keys read by the emission actionability gate on sources that define one (most data warehouse imports, and Conversations): `steering` (string, max 2000 characters) holds the team's preferences about this source's records in plain language: what matters, what to skip, what's out of scope. The emission actionability gate applies it when deciding which records become signals; rules apply from the next sync and nothing already emitted is retracted. `default_not_actionable` (boolean, default false) flips the gate's default: instead of keeping every record the steering rules don't exclude, only records that clearly match the team's preferences are kept. Other sources store these keys without reading them yet; future pipeline stages will consume the same steering text. Some sources read additional keys, for example `recording_filters` and `sample_rate` for session analysis. The Linear issue source (`source_product=linear`, `source_type=issue`) reads `linear_team_ids` (list of Linear team id strings, max 100): the warehouse still syncs the whole Linear workspace, but only issues from those teams become signals. Omit the key or pass an empty list to use every team. Get the ids from the Linear integration's teams endpoint. Sources listed by the filter catalogs endpoint read `hogql_filter`: send a string boolean expression over the fields that endpoint lists for the source, for example `project_name = 'Core' AND NOT has(label_names, 'internal')`. Records that fail it never reach AI processing. It reads back as an object with the `expression` and the `catalog_version` it is pinned to; sending that object back unchanged keeps it. Set it with `config_set`, remove it with `config_remove`, and check an expression first with the filter preview endpoint. `filter_status` reports how emission went with the saved filter. Sources not in the catalog reject this key. The error tracking sources (`source_product=error_tracking`) read `issue_filters`: an object with a `properties` list of event property filters, the same shape error tracking alert filters use. The filter sees the issue's own fields (`name`, `description`, `severity`, `assignee`) and the properties of one exception: the first one for a new issue, the reopening one, or an example for a spike. Only issues that match become signals. The server compiles the filter and ignores any bytecode sent with it. Save the same filter on all three error tracking rows with `config_set`, and remove it with `config_remove`. Filters apply to future signals only, and they decide which issues are eligible. They are not a spend cap. The product analytics source (`source_product=analytics`, `source_type=anomaly_investigation`) accepts `alert_scope`: `investigated_only` (default) turns only insight alerts that the investigation agent confirmed into signals, `all_firing_alerts` also includes alerts without the investigation agent, and `off` turns no alerts into signals. Alert checks, notifications, and investigations still run with `off`. It also accepts `alert_allow_patterns` and `alert_block_patterns` (lists of up to 20 regex patterns, max 200 characters each). A pattern matches when it finds a match anywhere in the alert name or the insight name, and matching is case sensitive unless the pattern uses the `(?i)` flag. When allow patterns are set, an alert must match one of them. An alert that matches a block pattern is dropped, also when it matches an allow pattern. Patterns use RE2 syntax, which has no lookaround and no backreferences. Both keys apply to either `all_firing_alerts` or `investigated_only`. Other sources reject these keys."
        ),
    config_set: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe(
            'Top-level config keys to set atomically on update. Unspecified keys are preserved. Cannot be combined with config.'
        ),
    config_remove: zod
        .array(zod.string())
        .optional()
        .describe(
            'Top-level config keys to remove atomically on update. Missing keys are ignored. Cannot overlap config_set or be combined with config.'
        ),
})

export const SignalsSourceConfigsPartialUpdateBody = /* @__PURE__ */ zod.object({
    source_product: zod
        .enum([
            'session_replay',
            'llm_analytics',
            'github',
            'linear',
            'jira',
            'zendesk',
            'conversations',
            'error_tracking',
            'pganalyze',
            'signals_scout',
            'signals_check',
            'user_authored',
            'logs',
            'health_checks',
            'endpoints',
            'replay_vision',
            'analytics',
            'slack',
            'freshdesk',
            'freshservice',
            'front',
            'gorgias',
            'kustomer',
            'dixa',
            'plain',
            'gitlab',
            'gitea',
            'shortcut',
            'sentry',
            'rollbar',
            'bugsnag',
            'honeybadger',
            'raygun',
            'datadog',
            'snyk',
            'sonarqube',
            'semgrep',
            'rapid7_insightvm',
            'featurebase',
            'frill',
            'aha',
            'uservoice',
            'productboard',
            'canny',
            'asknicely',
            'retently',
            'appfigures',
            'appfollow',
            'judgeme_reviews',
            'intercom',
            'hubspot',
            'engineering_analytics',
            'google_search_console',
            'bing_webmaster_tools',
            'ahrefs',
            'semrush',
            'pagerduty',
            'opsgenie',
            'incident_io',
            'firehydrant',
            'squadcast',
            'servicenow',
            'solarwinds_service_desk',
            'grafana_irm',
            'xmatters',
            'betterstack',
            'newrelic',
            'trigger_dev',
            'checkly',
            'roark',
            'monte_carlo',
            'bigeye',
            'aws_security_hub',
            'aws_guardduty',
            'aws_inspector',
            'microsoft_defender_cloud_apps',
            'clickup',
            'wrike',
            'trello',
            'bugherd',
            'dynamics365',
            'zoho_crm',
            'planhat',
            'trustpilot',
            'okendo',
            'sleekplan',
            'bettermode',
            'discourse',
            'mintlify',
            'langsmith',
            'sprig',
            'gainsight_px',
            'dynatrace',
            'statuspage',
            'cronitor',
            'instatus',
            'rootly',
            'zenduty',
            'splunk_observability_cloud',
            'uptimerobot',
            'rootly_alerts',
            'incident_io_alerts',
            'firehydrant_alerts',
            'grafana_irm_alert_groups',
            'asana',
            'monday',
            'plane',
            'azure_devops',
            'helpscout',
            'decagon',
            'vitally',
            'intercom_tickets',
            'pylon',
            'usersnap',
            'typeform',
            'qualtrics',
            'surveymonkey',
            'formbricks',
            'survicate',
            'surveysparrow',
            'lacework',
            'orca_security',
            'tenable_vulnerability_management',
            'google_play_console',
            'azure_application_insights',
            'appsignal',
            'cursor',
            'github_dependabot',
            'github_code_scanning',
            'github_secret_scanning',
            'beamer',
            'beamer_nps',
            'chameleon',
            'etsy',
            'featurebase_surveys',
            'g2',
            'gumroad',
            'trustpilot_product_reviews',
            'uservoice_nps',
            'vitally_nps',
            'woocommerce',
            'yotpo',
            'airbrake',
            'amazon_cloudwatch',
            'logicmonitor',
            'mux',
            'sonarcloud',
            'checkmarx',
            'veracode',
            'veracode_sca',
            'semgrep_sca',
            'gitguardian',
            'infisical',
            'aws_macie',
            'sentinelone',
            'jfrog_xray',
            'dynatrace_security',
            'app_store_connect',
            'sentry_feedback',
        ])
        .optional()
        .describe(
            '\* `session_replay` - Session replay\n\* `llm_analytics` - LLM analytics\n\* `github` - GitHub\n\* `linear` - Linear\n\* `jira` - Jira\n\* `zendesk` - Zendesk\n\* `conversations` - Conversations\n\* `error_tracking` - Error tracking\n\* `pganalyze` - pganalyze\n\* `signals_scout` - Signals scout\n\* `signals_check` - Report check\n\* `user_authored` - Team member\n\* `logs` - Logs\n\* `health_checks` - Health checks\n\* `endpoints` - Endpoints\n\* `replay_vision` - Replay Vision\n\* `analytics` - Product analytics\n\* `slack` - Slack\n\* `freshdesk` - Freshdesk\n\* `freshservice` - Freshservice\n\* `front` - Front\n\* `gorgias` - Gorgias\n\* `kustomer` - Kustomer\n\* `dixa` - Dixa\n\* `plain` - Plain\n\* `gitlab` - GitLab\n\* `gitea` - Gitea\n\* `shortcut` - Shortcut\n\* `sentry` - Sentry\n\* `rollbar` - Rollbar\n\* `bugsnag` - Bugsnag\n\* `honeybadger` - Honeybadger\n\* `raygun` - Raygun\n\* `datadog` - Datadog\n\* `snyk` - Snyk\n\* `sonarqube` - SonarQube\n\* `semgrep` - Semgrep\n\* `rapid7_insightvm` - Rapid7 InsightVM\n\* `featurebase` - Featurebase\n\* `frill` - Frill\n\* `aha` - Aha\n\* `uservoice` - UserVoice\n\* `productboard` - Productboard\n\* `canny` - Canny\n\* `asknicely` - AskNicely\n\* `retently` - Retently\n\* `appfigures` - Appfigures\n\* `appfollow` - AppFollow\n\* `judgeme_reviews` - Judge.me\n\* `intercom` - Intercom\n\* `hubspot` - HubSpot\n\* `engineering_analytics` - Engineering analytics\n\* `google_search_console` - Google Search Console\n\* `bing_webmaster_tools` - Bing Webmaster Tools\n\* `ahrefs` - Ahrefs\n\* `semrush` - Semrush\n\* `pagerduty` - PagerDuty\n\* `opsgenie` - Opsgenie\n\* `incident_io` - incident.io\n\* `firehydrant` - FireHydrant\n\* `squadcast` - Squadcast\n\* `servicenow` - ServiceNow\n\* `solarwinds_service_desk` - SolarWinds Service Desk\n\* `grafana_irm` - Grafana IRM\n\* `xmatters` - xMatters\n\* `betterstack` - Better Stack\n\* `newrelic` - New Relic\n\* `trigger_dev` - Trigger.dev\n\* `checkly` - Checkly\n\* `roark` - Roark\n\* `monte_carlo` - Monte Carlo\n\* `bigeye` - Bigeye\n\* `aws_security_hub` - AWS Security Hub\n\* `aws_guardduty` - AWS GuardDuty\n\* `aws_inspector` - AWS Inspector\n\* `microsoft_defender_cloud_apps` - Microsoft Defender for Cloud Apps\n\* `clickup` - ClickUp\n\* `wrike` - Wrike\n\* `trello` - Trello\n\* `bugherd` - BugHerd\n\* `dynamics365` - Dynamics 365\n\* `zoho_crm` - Zoho CRM\n\* `planhat` - Planhat\n\* `trustpilot` - Trustpilot\n\* `okendo` - Okendo\n\* `sleekplan` - Sleekplan\n\* `bettermode` - Bettermode\n\* `discourse` - Discourse\n\* `mintlify` - Mintlify\n\* `langsmith` - LangSmith\n\* `sprig` - Sprig\n\* `gainsight_px` - Gainsight PX\n\* `dynatrace` - Dynatrace\n\* `statuspage` - Statuspage\n\* `cronitor` - Cronitor\n\* `instatus` - Instatus\n\* `rootly` - Rootly\n\* `zenduty` - Zenduty\n\* `splunk_observability_cloud` - Splunk Observability Cloud\n\* `uptimerobot` - UptimeRobot\n\* `rootly_alerts` - Rootly alerts\n\* `incident_io_alerts` - incident.io alerts\n\* `firehydrant_alerts` - FireHydrant alerts\n\* `grafana_irm_alert_groups` - Grafana IRM alert groups\n\* `asana` - Asana\n\* `monday` - monday.com\n\* `plane` - Plane\n\* `azure_devops` - Azure DevOps\n\* `helpscout` - Help Scout\n\* `decagon` - Decagon\n\* `vitally` - Vitally\n\* `intercom_tickets` - Intercom tickets\n\* `pylon` - Pylon\n\* `usersnap` - Usersnap\n\* `typeform` - Typeform\n\* `qualtrics` - Qualtrics\n\* `surveymonkey` - SurveyMonkey\n\* `formbricks` - Formbricks\n\* `survicate` - Survicate\n\* `surveysparrow` - SurveySparrow\n\* `lacework` - Lacework\n\* `orca_security` - Orca Security\n\* `tenable_vulnerability_management` - Tenable Vulnerability Management\n\* `google_play_console` - Google Play Console\n\* `azure_application_insights` - Azure Application Insights\n\* `appsignal` - AppSignal\n\* `cursor` - Cursor\n\* `github_dependabot` - GitHub Dependabot\n\* `github_code_scanning` - GitHub code scanning\n\* `github_secret_scanning` - GitHub secret scanning\n\* `beamer` - Beamer\n\* `beamer_nps` - Beamer NPS\n\* `chameleon` - Chameleon\n\* `etsy` - Etsy\n\* `featurebase_surveys` - Featurebase surveys\n\* `g2` - G2\n\* `gumroad` - Gumroad\n\* `trustpilot_product_reviews` - Trustpilot product reviews\n\* `uservoice_nps` - UserVoice NPS\n\* `vitally_nps` - Vitally NPS\n\* `woocommerce` - WooCommerce\n\* `yotpo` - Yotpo\n\* `airbrake` - Airbrake\n\* `amazon_cloudwatch` - Amazon CloudWatch\n\* `logicmonitor` - LogicMonitor\n\* `mux` - Mux\n\* `sonarcloud` - SonarCloud\n\* `checkmarx` - Checkmarx\n\* `veracode` - Veracode\n\* `veracode_sca` - Veracode SCA\n\* `semgrep_sca` - Semgrep Supply Chain\n\* `gitguardian` - GitGuardian\n\* `infisical` - Infisical\n\* `aws_macie` - AWS Macie\n\* `sentinelone` - SentinelOne\n\* `jfrog_xray` - JFrog Xray\n\* `dynatrace_security` - Dynatrace Application Security\n\* `app_store_connect` - App Store Connect\n\* `sentry_feedback` - Sentry user feedback'
        ),
    source_type: zod
        .enum([
            'session_analysis_cluster',
            'evaluation_report',
            'issue',
            'ticket',
            'issue_created',
            'issue_reopened',
            'issue_spiking',
            'cross_source_issue',
            'alert_state_change',
            'health_issue',
            'endpoint_execution_failed',
            'endpoint_breakdown_limit_exceeded',
            'scanner_finding',
            'anomaly_investigation',
            'feedback',
            'review',
            'ci_flaky_check',
            'ci_broken_default_branch',
            'ci_duration_regression',
            'search_opportunity',
            'incident',
        ])
        .optional()
        .describe(
            '\* `session_analysis_cluster` - Session analysis cluster\n\* `evaluation_report` - Evaluation report\n\* `issue` - Issue\n\* `ticket` - Ticket\n\* `issue_created` - Issue created\n\* `issue_reopened` - Issue reopened\n\* `issue_spiking` - Issue spiking\n\* `cross_source_issue` - Cross source issue\n\* `alert_state_change` - Alert state change\n\* `health_issue` - Health issue\n\* `endpoint_execution_failed` - Endpoint execution failed\n\* `endpoint_breakdown_limit_exceeded` - Endpoint breakdown limit exceeded\n\* `scanner_finding` - Scanner finding\n\* `anomaly_investigation` - Anomaly investigation\n\* `feedback` - Feedback\n\* `review` - Review\n\* `ci_flaky_check` - CI flaky check\n\* `ci_broken_default_branch` - CI broken default branch\n\* `ci_duration_regression` - CI duration regression\n\* `search_opportunity` - Search opportunity\n\* `incident` - Incident'
        ),
    enabled: zod.boolean().optional(),
    config: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe(
            "Per-source settings as a JSON object. Keys read by the emission actionability gate on sources that define one (most data warehouse imports, and Conversations): `steering` (string, max 2000 characters) holds the team's preferences about this source's records in plain language: what matters, what to skip, what's out of scope. The emission actionability gate applies it when deciding which records become signals; rules apply from the next sync and nothing already emitted is retracted. `default_not_actionable` (boolean, default false) flips the gate's default: instead of keeping every record the steering rules don't exclude, only records that clearly match the team's preferences are kept. Other sources store these keys without reading them yet; future pipeline stages will consume the same steering text. Some sources read additional keys, for example `recording_filters` and `sample_rate` for session analysis. The Linear issue source (`source_product=linear`, `source_type=issue`) reads `linear_team_ids` (list of Linear team id strings, max 100): the warehouse still syncs the whole Linear workspace, but only issues from those teams become signals. Omit the key or pass an empty list to use every team. Get the ids from the Linear integration's teams endpoint. Sources listed by the filter catalogs endpoint read `hogql_filter`: send a string boolean expression over the fields that endpoint lists for the source, for example `project_name = 'Core' AND NOT has(label_names, 'internal')`. Records that fail it never reach AI processing. It reads back as an object with the `expression` and the `catalog_version` it is pinned to; sending that object back unchanged keeps it. Set it with `config_set`, remove it with `config_remove`, and check an expression first with the filter preview endpoint. `filter_status` reports how emission went with the saved filter. Sources not in the catalog reject this key. The error tracking sources (`source_product=error_tracking`) read `issue_filters`: an object with a `properties` list of event property filters, the same shape error tracking alert filters use. The filter sees the issue's own fields (`name`, `description`, `severity`, `assignee`) and the properties of one exception: the first one for a new issue, the reopening one, or an example for a spike. Only issues that match become signals. The server compiles the filter and ignores any bytecode sent with it. Save the same filter on all three error tracking rows with `config_set`, and remove it with `config_remove`. Filters apply to future signals only, and they decide which issues are eligible. They are not a spend cap. The product analytics source (`source_product=analytics`, `source_type=anomaly_investigation`) accepts `alert_scope`: `investigated_only` (default) turns only insight alerts that the investigation agent confirmed into signals, `all_firing_alerts` also includes alerts without the investigation agent, and `off` turns no alerts into signals. Alert checks, notifications, and investigations still run with `off`. It also accepts `alert_allow_patterns` and `alert_block_patterns` (lists of up to 20 regex patterns, max 200 characters each). A pattern matches when it finds a match anywhere in the alert name or the insight name, and matching is case sensitive unless the pattern uses the `(?i)` flag. When allow patterns are set, an alert must match one of them. An alert that matches a block pattern is dropped, also when it matches an allow pattern. Patterns use RE2 syntax, which has no lookaround and no backreferences. Both keys apply to either `all_firing_alerts` or `investigated_only`. Other sources reject these keys."
        ),
    config_set: zod
        .record(zod.string(), zod.unknown())
        .optional()
        .describe(
            'Top-level config keys to set atomically on update. Unspecified keys are preserved. Cannot be combined with config.'
        ),
    config_remove: zod
        .array(zod.string())
        .optional()
        .describe(
            'Top-level config keys to remove atomically on update. Missing keys are ignored. Cannot overlap config_set or be combined with config.'
        ),
})

/**
 * Check allow and block patterns for the product analytics source before saving them. Returns why each list would be rejected, and what the patterns do to the project's enabled alerts: which ones they let through and which ones they drop. Saves nothing.
 * @summary Preview product analytics alert patterns
 */
export const signalsSourceConfigsAlertPatternPreviewCreateBodyAlertAllowPatternsItemMax = 1000

export const signalsSourceConfigsAlertPatternPreviewCreateBodyAlertAllowPatternsMax = 100

export const signalsSourceConfigsAlertPatternPreviewCreateBodyAlertBlockPatternsItemMax = 1000

export const signalsSourceConfigsAlertPatternPreviewCreateBodyAlertBlockPatternsMax = 100

export const SignalsSourceConfigsAlertPatternPreviewCreateBody = /* @__PURE__ */ zod.object({
    alert_allow_patterns: zod
        .array(zod.string().max(signalsSourceConfigsAlertPatternPreviewCreateBodyAlertAllowPatternsItemMax))
        .max(signalsSourceConfigsAlertPatternPreviewCreateBodyAlertAllowPatternsMax)
        .optional()
        .describe('Allow patterns to try, as they would be saved in `config.alert_allow_patterns`.'),
    alert_block_patterns: zod
        .array(zod.string().max(signalsSourceConfigsAlertPatternPreviewCreateBodyAlertBlockPatternsItemMax))
        .max(signalsSourceConfigsAlertPatternPreviewCreateBodyAlertBlockPatternsMax)
        .optional()
        .describe('Block patterns to try, as they would be saved in `config.alert_block_patterns`.'),
})

/**
 * Check a filter expression before saving it, and see what it does to the source's records created in the last 7 days: how many pass and how many it excludes, with the newest of each. Reads the records emission would read, with the source's saved team allowlist or the unsaved one in `scope_ids`, and runs with your own warehouse access. Leaves out records that never become signals, such as Linear issues without a description. Records that pass can still be skipped later by guidance or deduplication. Saves nothing and calls no AI.
 * @summary Preview a source filter
 */
export const signalsSourceConfigsFilterPreviewCreateBodySourceProductMax = 100

export const signalsSourceConfigsFilterPreviewCreateBodySourceTypeMax = 100

export const signalsSourceConfigsFilterPreviewCreateBodyExpressionMax = 16384

export const signalsSourceConfigsFilterPreviewCreateBodyScopeIdsItemMax = 255

export const signalsSourceConfigsFilterPreviewCreateBodyScopeIdsMax = 100

export const SignalsSourceConfigsFilterPreviewCreateBody = /* @__PURE__ */ zod.object({
    source_product: zod
        .string()
        .max(signalsSourceConfigsFilterPreviewCreateBodySourceProductMax)
        .describe('Source product of the filter, as listed by `inbox-source-filter-catalogs-list`.'),
    source_type: zod
        .string()
        .max(signalsSourceConfigsFilterPreviewCreateBodySourceTypeMax)
        .describe('Source type of the filter, as listed by `inbox-source-filter-catalogs-list`.'),
    expression: zod
        .string()
        .max(signalsSourceConfigsFilterPreviewCreateBodyExpressionMax)
        .describe(
            "Filter expression to try, as it would be saved in `config.hogql_filter`: a boolean expression over the fields `inbox-source-filter-catalogs-list` returns, for example `project_name = 'Core' AND assignee_id IS NULL`. An empty expression lets every record through."
        ),
    scope_ids: zod
        .array(zod.string().max(signalsSourceConfigsFilterPreviewCreateBodyScopeIdsItemMax))
        .max(signalsSourceConfigsFilterPreviewCreateBodyScopeIdsMax)
        .nullish()
        .describe(
            "The source's record allowlist as it would be saved, to preview it before saving. For Linear issues, these are the Linear team ids saved in `config.linear_team_ids`. Omit it or pass null to use the saved allowlist, pass an empty list to read every team, or pass a list of non-empty ids (at most 100) to read only those. Sources without an allowlist ignore it."
        ),
})

/**
 * Check whether a filter expression can be saved as the source's filter, and where it is invalid when it cannot. Checks the expression against the source's active catalog only: reads no warehouse records and works before the source is connected or synced. An empty expression is valid. Saves nothing.
 * @summary Validate a source filter
 */
export const signalsSourceConfigsFilterValidateCreateBodySourceProductMax = 100

export const signalsSourceConfigsFilterValidateCreateBodySourceTypeMax = 100

export const signalsSourceConfigsFilterValidateCreateBodyExpressionMax = 16384

export const signalsSourceConfigsFilterValidateCreateBodyScopeIdsItemMax = 255

export const signalsSourceConfigsFilterValidateCreateBodyScopeIdsMax = 100

export const SignalsSourceConfigsFilterValidateCreateBody = /* @__PURE__ */ zod.object({
    source_product: zod
        .string()
        .max(signalsSourceConfigsFilterValidateCreateBodySourceProductMax)
        .describe('Source product of the filter, as listed by `inbox-source-filter-catalogs-list`.'),
    source_type: zod
        .string()
        .max(signalsSourceConfigsFilterValidateCreateBodySourceTypeMax)
        .describe('Source type of the filter, as listed by `inbox-source-filter-catalogs-list`.'),
    expression: zod
        .string()
        .max(signalsSourceConfigsFilterValidateCreateBodyExpressionMax)
        .describe(
            "Filter expression to try, as it would be saved in `config.hogql_filter`: a boolean expression over the fields `inbox-source-filter-catalogs-list` returns, for example `project_name = 'Core' AND assignee_id IS NULL`. An empty expression lets every record through."
        ),
    scope_ids: zod
        .array(zod.string().max(signalsSourceConfigsFilterValidateCreateBodyScopeIdsItemMax))
        .max(signalsSourceConfigsFilterValidateCreateBodyScopeIdsMax)
        .nullish()
        .describe(
            "The source's record allowlist as it would be saved, to preview it before saving. For Linear issues, these are the Linear team ids saved in `config.linear_team_ids`. Omit it or pass null to use the saved allowlist, pass an empty list to read every team, or pass a list of non-empty ids (at most 100) to read only those. Sources without an allowlist ignore it."
        ),
})

/**
 * Create a Self-driving space on a new collection, or on an existing one. The space gets a context document, a notebook filed in the collection, for people and scouts to fill in.
 * @summary Create a space
 */
export const signalsSpacesCreateBodyNameMax = 100

export const signalsSpacesCreateBodyDescriptionMax = 2000

export const SignalsSpacesCreateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(signalsSpacesCreateBodyNameMax)
        .optional()
        .describe('Name of the space. Creates a new collection with this name. Give either `name` or `collection_id`.'),
    collection_id: zod
        .uuid()
        .optional()
        .describe('An existing collection to make into a space. It must be a top-level folder with no space yet.'),
    description: zod
        .string()
        .max(signalsSpacesCreateBodyDescriptionMax)
        .optional()
        .describe('What Self-driving should handle in the space.'),
})

/**
 * Change a space's name, its description, or both. A new name renames the collection.
 * @summary Rename or describe a space
 */
export const signalsSpacesPartialUpdateBodyNameMax = 100

export const signalsSpacesPartialUpdateBodyDescriptionMax = 2000

export const SignalsSpacesPartialUpdateBody = /* @__PURE__ */ zod.object({
    name: zod
        .string()
        .max(signalsSpacesPartialUpdateBodyNameMax)
        .optional()
        .describe('New name of the space. Renames the collection and moves every file in it.'),
    description: zod
        .string()
        .max(signalsSpacesPartialUpdateBodyDescriptionMax)
        .optional()
        .describe('What Self-driving should handle in the space.'),
})

/**
 * Replace the whole context document with new markdown. Send the version you read. The write is refused when someone else changed the document after it.
 * @summary Replace a space's context document
 */
export const signalsSpacesContextUpdateBodyBaseVersionMin = 0

export const SignalsSpacesContextUpdateBody = /* @__PURE__ */ zod.object({
    markdown: zod.string().describe('The whole new document, as markdown. At most 100000 bytes.'),
    base_version: zod
        .number()
        .min(signalsSpacesContextUpdateBodyBaseVersionMin)
        .describe('The `version` you read. The write is refused when the document changed after it.'),
})

/**
 * Add a goal: a sentence, and optionally the saved insight that shows it.
 * @summary Add a goal to a space
 */
export const signalsSpacesGoalsCreateBodyTextMax = 500

export const signalsSpacesGoalsCreateBodyInsightShortIdMax = 12

export const signalsSpacesGoalsCreateBodyPositionMin = 0

export const SignalsSpacesGoalsCreateBody = /* @__PURE__ */ zod.object({
    text: zod
        .string()
        .max(signalsSpacesGoalsCreateBodyTextMax)
        .describe('What the space is trying to achieve, in a sentence.'),
    insight_short_id: zod
        .string()
        .max(signalsSpacesGoalsCreateBodyInsightShortIdMax)
        .nullish()
        .describe('Short ID of a saved insight that shows the goal.'),
    position: zod
        .number()
        .min(signalsSpacesGoalsCreateBodyPositionMin)
        .optional()
        .describe('Place in the list, from 0. The goals after it move down. Omit to add the goal at the end.'),
})

/**
 * Change a goal's text, its insight, or its place in the list.
 * @summary Change a goal
 */
export const signalsSpacesGoalsPartialUpdateBodyTextMax = 500

export const signalsSpacesGoalsPartialUpdateBodyInsightShortIdMax = 12

export const signalsSpacesGoalsPartialUpdateBodyPositionMin = 0

export const SignalsSpacesGoalsPartialUpdateBody = /* @__PURE__ */ zod.object({
    text: zod.string().max(signalsSpacesGoalsPartialUpdateBodyTextMax).optional().describe('New text of the goal.'),
    insight_short_id: zod
        .string()
        .max(signalsSpacesGoalsPartialUpdateBodyInsightShortIdMax)
        .nullish()
        .describe('Short ID of a saved insight that shows the goal. Send null to remove the insight.'),
    position: zod
        .number()
        .min(signalsSpacesGoalsPartialUpdateBodyPositionMin)
        .optional()
        .describe('New place in the list, from 0. The other goals move to make room.'),
})

/**
 * Put reports in a space. A report can be in several spaces. A report that is already in the space stays as it is, so the request is safe to repeat.
 * @summary Put reports in a space
 */
export const signalsSpacesReportsCreateBodyReportIdsMax = 100

export const SignalsSpacesReportsCreateBody = /* @__PURE__ */ zod.object({
    report_ids: zod
        .array(zod.uuid())
        .min(1)
        .max(signalsSpacesReportsCreateBodyReportIdsMax)
        .describe('Reports to put in the space. A report that is already in the space stays as it is.'),
})

/**
 * Put scouts in a space, so that they read its description, goals and context, and file their reports into it. A scout runs in one space. A scout that is in another space moves here.
 * @summary Put scouts in a space
 */
export const signalsSpacesScoutsCreateBodyScoutIdsMax = 50

export const SignalsSpacesScoutsCreateBody = /* @__PURE__ */ zod.object({
    scout_ids: zod
        .array(zod.uuid())
        .min(1)
        .max(signalsSpacesScoutsCreateBodyScoutIdsMax)
        .describe('Scouts to put in the space. A scout runs in one space, so a scout in another space moves here.'),
})

/**
 * Create a spec in a space as a draft. Its body is a markdown notebook in the collection.
 * @summary Write a spec
 */
export const signalsSpacesSpecsCreateBodyTitleMax = 200

export const signalsSpacesSpecsCreateBodyEvidenceReportIdsMax = 50

export const SignalsSpacesSpecsCreateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(signalsSpacesSpecsCreateBodyTitleMax).describe('Title of the spec.'),
    body_markdown: zod
        .string()
        .describe(
            'The body of the spec, as markdown. Cite insights, flags and other entities as markdown links to their pages in PostHog. At most 100000 bytes.'
        ),
    evidence_report_ids: zod
        .array(zod.uuid())
        .max(signalsSpacesSpecsCreateBodyEvidenceReportIdsMax)
        .optional()
        .describe('Reports that the spec cites as evidence. They need not be in the space.'),
    owner_id: zod.number().nullish().describe('ID of the organization member who owns the spec.'),
})

/**
 * Change a spec's title, body, state, evidence or owner. A body write needs the body version you read. A state change must be one of the allowed moves.
 * @summary Change a spec
 */
export const signalsSpacesSpecsPartialUpdateBodyTitleMax = 200

export const signalsSpacesSpecsPartialUpdateBodyBaseVersionMin = 0

export const signalsSpacesSpecsPartialUpdateBodyEvidenceReportIdsMax = 50

export const SignalsSpacesSpecsPartialUpdateBody = /* @__PURE__ */ zod.object({
    title: zod.string().max(signalsSpacesSpecsPartialUpdateBodyTitleMax).optional().describe('New title of the spec.'),
    body_markdown: zod
        .string()
        .optional()
        .describe('The whole new body, as markdown. Needs `base_version`. At most 100000 bytes.'),
    base_version: zod
        .number()
        .min(signalsSpacesSpecsPartialUpdateBodyBaseVersionMin)
        .optional()
        .describe('The `body_version` you read. A body write is refused when the body changed after it.'),
    state: zod
        .enum(['proposed', 'draft', 'ready', 'building', 'done', 'dismissed'])
        .describe(
            '\* `proposed` - Proposed\n\* `draft` - Draft\n\* `ready` - Ready\n\* `building` - Building\n\* `done` - Done\n\* `dismissed` - Dismissed'
        )
        .optional()
        .describe(
            'New state. The allowed moves are `proposed` to `draft` or `dismissed`, `draft` to `ready` or `dismissed`, `ready` to `draft`, `building` or `done`, `building` to `ready` or `done`, and `dismissed` to `draft`.\n\n\* `proposed` - Proposed\n\* `draft` - Draft\n\* `ready` - Ready\n\* `building` - Building\n\* `done` - Done\n\* `dismissed` - Dismissed'
        ),
    evidence_report_ids: zod
        .array(zod.uuid())
        .max(signalsSpacesSpecsPartialUpdateBodyEvidenceReportIdsMax)
        .optional()
        .describe('The reports that the spec cites as evidence. Replaces the current list.'),
    owner_id: zod
        .number()
        .nullish()
        .describe('ID of the organization member who owns the spec. Send null to remove the owner.'),
})

/**
 * Per-user signal autonomy config (singleton keyed by user).
 *
 * GET    /api/users/<id>/signal_autonomy/ → current config (or 404)
 * POST   /api/users/<id>/signal_autonomy/ → create or update
 * DELETE /api/users/<id>/signal_autonomy/ → remove (opt out)
 */
export const usersSignalAutonomyCreateBodySlackNotificationChannelMax = 255

export const UsersSignalAutonomyCreateBody = /* @__PURE__ */ zod.object({
    autostart_priority: zod
        .union([
            zod
                .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
                .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'),
            zod.null(),
        ])
        .optional(),
    slack_notification_integration_id: zod
        .number()
        .nullish()
        .describe(
            "Primary key of a Slack `Integration` row in one of the caller's teams. Pair with `slack_notification_channel` to enable notifications; pass null on either to disable them."
        ),
    slack_notification_channel: zod
        .string()
        .max(usersSignalAutonomyCreateBodySlackNotificationChannelMax)
        .nullish()
        .describe(
            '`channel_id|#channel-name` target, the same convention used by Insight Alerts, or a `member_id|@display-name` target (`U0123ABC456|@sam`) to send the ping as a direct message. A member target is checked against the workspace on save.'
        ),
    slack_notification_direct_message: zod
        .boolean()
        .optional()
        .describe(
            "Set true to send the ping as a direct message from the PostHog app. The caller's own member id is resolved in the connected workspace and stored in `slack_notification_channel`, so nothing has to be picked. Rejected when the workspace has no eligible account for the caller, and cannot be combined with `slack_notification_channel`."
        ),
    slack_notification_min_priority: zod
        .union([
            zod
                .enum(['P0', 'P1', 'P2', 'P3', 'P4'])
                .describe('\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'),
            zod.null(),
        ])
        .optional()
        .describe(
            'P0 is highest. Null = notify for every priority. When set, reports without a priority judgment do not notify.\n\n\* `P0` - P0\n\* `P1` - P1\n\* `P2` - P2\n\* `P3` - P3\n\* `P4` - P4'
        ),
    github_assign_on_pull_request: zod
        .boolean()
        .optional()
        .describe(
            'Add this user as a GitHub assignee on implementation pull requests for reports that suggest them as reviewer. Off by default. Turning it off stops future assignment and never removes an existing assignee.'
        ),
    github_open_pull_request_ready: zod
        .boolean()
        .nullish()
        .describe(
            'Open implementation pull requests for reports that suggest this user as reviewer ready for review instead of draft, so the full CI matrix runs without anybody clicking Ready. Null follows the project default. A ready pull request runs the full matrix on every push.'
        ),
})
