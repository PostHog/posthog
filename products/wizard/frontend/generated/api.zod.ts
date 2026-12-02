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
 * @summary Record the tools and projects a wizard scan found in a codebase
 */
export const wizardDiscoveryCreateBodySessionIdMax = 255

export const wizardDiscoveryCreateBodyProgramMax = 50

export const wizardDiscoveryCreateBodyWizardVersionMax = 32

export const wizardDiscoveryCreateBodyWorkspaceFingerprintMax = 64

export const wizardDiscoveryCreateBodyWorkspaceFingerprintRegExp = new RegExp('^[0-9a-f]{64}$')
export const wizardDiscoveryCreateBodyToolsItemKindMax = 64

export const wizardDiscoveryCreateBodyToolsItemSignalsItemSourceMax = 32

export const wizardDiscoveryCreateBodyToolsItemSignalsItemNameMax = 255

export const wizardDiscoveryCreateBodyToolsItemSignalsItemFileMax = 512

export const wizardDiscoveryCreateBodyToolsItemSignalsMax = 50

export const wizardDiscoveryCreateBodyToolsItemProjectMax = 512

export const wizardDiscoveryCreateBodyToolsMax = 300

export const wizardDiscoveryCreateBodyCompleteDefault = true
export const wizardDiscoveryCreateBodyDiscoveryOneWorkspaceToolMax = 64

export const wizardDiscoveryCreateBodyDiscoveryOneProjectCountMin = 0
export const wizardDiscoveryCreateBodyDiscoveryOneProjectCountMax = 100000

export const wizardDiscoveryCreateBodyDiscoveryOneProjectsItemPathMax = 512

export const wizardDiscoveryCreateBodyDiscoveryOneProjectsItemSourcesItemConfidenceMin = 0
export const wizardDiscoveryCreateBodyDiscoveryOneProjectsItemSourcesItemConfidenceMax = 1

export const wizardDiscoveryCreateBodyDiscoveryOneProjectsItemSourcesMaxOne = 8

export const wizardDiscoveryCreateBodyDiscoveryOneProjectsItemUnsettledItemMax = 64

export const wizardDiscoveryCreateBodyDiscoveryOneProjectsItemUnsettledMax = 64

export const wizardDiscoveryCreateBodyDiscoveryOneProjectsMax = 25

export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProgramIdMax = 50

export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProgramIdRegExp = new RegExp(
    '^[a-z0-9]+(?:-[a-z0-9]+)\*$'
)
export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemPathMax = 512

export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemFrameworkMax = 64

export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemFrameworkNameMax = 128

export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemExclusionReasonMax = 50

export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemExclusionReasonRegExp = new RegExp(
    '^[a-z0-9]+(?:-[a-z0-9]+)\*$'
)
export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsMax = 25

export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneDefaultProjectMax = 512

export const wizardDiscoveryCreateBodyDiscoveryOneSelectionOneSelectedProjectMax = 512

export const WizardDiscoveryCreateBody = /* @__PURE__ */ zod.object({
    session_id: zod.string().max(wizardDiscoveryCreateBodySessionIdMax).describe('The wizard run that made the scan.'),
    program: zod
        .string()
        .max(wizardDiscoveryCreateBodyProgramMax)
        .describe('The wizard program that scanned, such as `posthog-integration` or `warehouse-source`.'),
    wizard_version: zod
        .string()
        .max(wizardDiscoveryCreateBodyWizardVersionMax)
        .describe('Version of the wizard that made the scan.'),
    workspace_fingerprint: zod
        .string()
        .max(wizardDiscoveryCreateBodyWorkspaceFingerprintMax)
        .regex(wizardDiscoveryCreateBodyWorkspaceFingerprintRegExp)
        .describe('sha256 hex digest that identifies the scanned repository without naming it.'),
    scanned_at: zod.iso.datetime({ offset: true }).describe('When the wizard scanned the codebase.'),
    tools: zod
        .array(
            zod.object({
                kind: zod
                    .string()
                    .max(wizardDiscoveryCreateBodyToolsItemKindMax)
                    .describe("The tool's kind in the wizard tool catalog, such as `Stripe` or `Amplitude`."),
                signals: zod
                    .array(
                        zod.object({
                            source: zod
                                .string()
                                .max(wizardDiscoveryCreateBodyToolsItemSignalsItemSourceMax)
                                .describe(
                                    'Where the wizard found the tool, such as `npm`, `pypi`, `env_key` or `script_host`.'
                                ),
                            name: zod
                                .string()
                                .max(wizardDiscoveryCreateBodyToolsItemSignalsItemNameMax)
                                .describe(
                                    'The package name, `.env` key name or script host that matched. Never a `.env` value.'
                                ),
                            file: zod
                                .string()
                                .max(wizardDiscoveryCreateBodyToolsItemSignalsItemFileMax)
                                .nullish()
                                .describe('Path of the file the signal came from, relative to the scanned directory.'),
                        })
                    )
                    .max(wizardDiscoveryCreateBodyToolsItemSignalsMax)
                    .describe('The signals that matched this tool.'),
                project: zod
                    .string()
                    .max(wizardDiscoveryCreateBodyToolsItemProjectMax)
                    .nullish()
                    .describe('Path of the project that uses the tool, from the workspace root. `.` is that root.'),
            })
        )
        .max(wizardDiscoveryCreateBodyToolsMax)
        .describe('Every tool the scan found. An empty list is a scan that found nothing.'),
    complete: zod
        .boolean()
        .default(wizardDiscoveryCreateBodyCompleteDefault)
        .describe('False when the scan could not read the whole workspace. Tools it did not find are then kept.'),
    discovery: zod
        .union([
            zod.object({
                repo_type: zod
                    .enum(['monorepo', 'single'])
                    .describe('\* `monorepo` - monorepo\n\* `single` - single')
                    .describe(
                        'Whether the repository holds several projects or one.\n\n\* `monorepo` - monorepo\n\* `single` - single'
                    ),
                workspace_tool: zod
                    .string()
                    .max(wizardDiscoveryCreateBodyDiscoveryOneWorkspaceToolMax)
                    .nullish()
                    .describe('The workspace tool of a monorepo, such as `turbo` or `pnpm`. Null when there is none.'),
                complete: zod
                    .boolean()
                    .describe(
                        'False when the setup agent could not look at the whole repository, so projects can be missing.'
                    ),
                project_count: zod
                    .number()
                    .min(wizardDiscoveryCreateBodyDiscoveryOneProjectCountMin)
                    .max(wizardDiscoveryCreateBodyDiscoveryOneProjectCountMax)
                    .describe(
                        'How many projects the setup agent found. This can be more than the number of projects listed.'
                    ),
                projects: zod
                    .array(
                        zod.object({
                            path: zod
                                .string()
                                .max(wizardDiscoveryCreateBodyDiscoveryOneProjectsItemPathMax)
                                .describe(
                                    'Path of the project, a directory that could be an app, from the repository root. `.` is that root.'
                                ),
                            traits: zod
                                .record(zod.string(), zod.unknown())
                                .describe(
                                    'The settled value of each trait, an attribute of the project such as `framework`, keyed by trait name.'
                                ),
                            sources: zod
                                .record(
                                    zod.string(),
                                    zod
                                        .array(
                                            zod.object({
                                                source: zod
                                                    .enum(['static', 'decisions', 'agentic', 'person'])
                                                    .describe(
                                                        '\* `static` - static\n\* `decisions` - decisions\n\* `agentic` - agentic\n\* `person` - person'
                                                    )
                                                    .describe(
                                                        'The trait source: static rules, the Decisions model, an agent, or a person.\n\n\* `static` - static\n\* `decisions` - decisions\n\* `agentic` - agentic\n\* `person` - person'
                                                    ),
                                                value: zod.unknown().describe('The value this source gave the trait.'),
                                                confidence: zod
                                                    .number()
                                                    .min(
                                                        wizardDiscoveryCreateBodyDiscoveryOneProjectsItemSourcesItemConfidenceMin
                                                    )
                                                    .max(
                                                        wizardDiscoveryCreateBodyDiscoveryOneProjectsItemSourcesItemConfidenceMax
                                                    )
                                                    .nullish()
                                                    .describe(
                                                        'How sure a model source is of its answer, from 0 to 1. Null for the other sources.'
                                                    ),
                                            })
                                        )
                                        .max(wizardDiscoveryCreateBodyDiscoveryOneProjectsItemSourcesMaxOne)
                                )
                                .describe('The value each trait source gave, keyed by trait name.'),
                            unsettled: zod
                                .array(
                                    zod.string().max(wizardDiscoveryCreateBodyDiscoveryOneProjectsItemUnsettledItemMax)
                                )
                                .max(wizardDiscoveryCreateBodyDiscoveryOneProjectsItemUnsettledMax)
                                .describe('Names of the traits whose sources disagree.'),
                        })
                    )
                    .max(wizardDiscoveryCreateBodyDiscoveryOneProjectsMax)
                    .describe('The projects the setup agent found, with their traits.'),
                selection: zod
                    .union([
                        zod.object({
                            program_id: zod
                                .string()
                                .max(wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProgramIdMax)
                                .regex(wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProgramIdRegExp)
                                .describe(
                                    'The program whose project selection this is, such as `posthog-integration`.'
                                ),
                            projects: zod
                                .array(
                                    zod.object({
                                        path: zod
                                            .string()
                                            .max(wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemPathMax)
                                            .describe(
                                                'Path of the project, a directory that could be an app, from the repository root. `.` is that root.'
                                            ),
                                        framework: zod
                                            .string()
                                            .max(
                                                wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemFrameworkMax
                                            )
                                            .nullish()
                                            .describe(
                                                'The framework the setup agent detected in the project, such as `nextjs`. Null when it found none.'
                                            ),
                                        framework_name: zod
                                            .string()
                                            .max(
                                                wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemFrameworkNameMax
                                            )
                                            .nullish()
                                            .describe('Display name of the framework, such as `Next.js`.'),
                                        eligible: zod
                                            .boolean()
                                            .describe('Whether the program can run in this project.'),
                                        exclusion_reason: zod
                                            .string()
                                            .max(
                                                wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemExclusionReasonMax
                                            )
                                            .regex(
                                                wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsItemExclusionReasonRegExp
                                            )
                                            .nullish()
                                            .describe(
                                                'Why the program cannot run in this project, such as `has-posthog` or `library`. Null for an eligible project.'
                                            ),
                                        is_main_app: zod
                                            .boolean()
                                            .describe("Whether a source named this project the repository's main app."),
                                    })
                                )
                                .max(wizardDiscoveryCreateBodyDiscoveryOneSelectionOneProjectsMax)
                                .describe('The options: each project as this program sees it, eligible or not.'),
                            default_project: zod
                                .string()
                                .max(wizardDiscoveryCreateBodyDiscoveryOneSelectionOneDefaultProjectMax)
                                .describe('Path of the project the run takes when nobody picks another.'),
                            selected_project: zod
                                .string()
                                .max(wizardDiscoveryCreateBodyDiscoveryOneSelectionOneSelectedProjectMax)
                                .describe('Path of the project the run works in.'),
                            picked_by: zod
                                .enum(['person', 'caller', 'default'])
                                .describe('\* `person` - person\n\* `caller` - caller\n\* `default` - default')
                                .describe(
                                    'Who picked the project: `person` in the terminal, `caller` with a flag, or `default` when nobody picked.\n\n\* `person` - person\n\* `caller` - caller\n\* `default` - default'
                                ),
                        }),
                        zod.null(),
                    ])
                    .optional()
                    .describe(
                        'The selection: the options, the default and the project picked. Null for a program that picks no project.'
                    ),
            }),
            zod.null(),
        ])
        .optional()
        .describe('The projects the scan found, their traits, and the project the run works in.'),
})

/**
 * Start the setup agent in the cloud on a GitHub repository of this project. It adds PostHog to the code and opens a pull request. Each user can have one setup run active per project at a time.
 * @summary Start a setup run
 */
export const wizardInstallsCreateBodyRepositoryMax = 255

export const wizardInstallsCreateBodyBranchMax = 255

export const wizardInstallsCreateBodyIdempotencyKeyMax = 255

export const WizardInstallsCreateBody = /* @__PURE__ */ zod.object({
    repository: zod
        .string()
        .max(wizardInstallsCreateBodyRepositoryMax)
        .describe(
            "GitHub repository to set up, in owner\/name format. The project's GitHub connection must have access to it."
        ),
    branch: zod
        .string()
        .max(wizardInstallsCreateBodyBranchMax)
        .optional()
        .describe(
            "Branch to start from and to open the pull request against. Defaults to the repository's default branch."
        ),
    idempotency_key: zod
        .string()
        .max(wizardInstallsCreateBodyIdempotencyKeyMax)
        .optional()
        .describe(
            'Unique key for this request. A retry with the same key returns the same run instead of starting another.'
        ),
})

/**
 * Create a local or cloud Wizard run for a project workspace.
 */
export const wizardRunsCreateBodyProgramIdRegExp = new RegExp('^[a-z0-9]+(?:-[a-z0-9]+)\*$')
export const wizardRunsCreateBodyWorkspaceOneOneProjectNameMax = 255

export const wizardRunsCreateBodyWorkspaceOneTwoRepositoryMax = 255

export const wizardRunsCreateBodyIdempotencyKeyMax = 255

export const WizardRunsCreateBody = /* @__PURE__ */ zod.object({
    program_id: zod.string().regex(wizardRunsCreateBodyProgramIdRegExp).describe('Registry program to run.'),
    environment: zod
        .enum(['local', 'cloud'])
        .describe('\* `local` - local\n\* `cloud` - cloud')
        .describe('Where the setup agent runs.\n\n\* `local` - local\n\* `cloud` - cloud'),
    workspace: zod
        .union([
            zod.object({
                type: zod.enum(['local_folder']).describe("Selects a folder on the user's machine as the workspace."),
                project_name: zod
                    .string()
                    .max(wizardRunsCreateBodyWorkspaceOneOneProjectNameMax)
                    .describe('Name of the project in the local folder.'),
            }),
            zod.object({
                type: zod.enum(['git_repository']).describe('Selects a GitHub repository as the workspace.'),
                repository: zod
                    .string()
                    .max(wizardRunsCreateBodyWorkspaceOneTwoRepositoryMax)
                    .describe('GitHub repository in owner\/name format.'),
            }),
        ])
        .describe('Project that the setup agent works on.'),
    idempotency_key: zod
        .string()
        .max(wizardRunsCreateBodyIdempotencyKeyMax)
        .optional()
        .describe('Unique key that makes cloud run creation safe to retry.'),
    wizard_version: zod
        .string()
        .optional()
        .describe('Wizard package version to run. Defaults to the backend pin and accepts latest explicitly.'),
})

/**
 * Change the terminal status of a local Wizard run.
 */
export const wizardRunsPartialUpdateBodyErrorCodeMax = 50

export const WizardRunsPartialUpdateBody = /* @__PURE__ */ zod.object({
    status: zod
        .enum(['completed', 'failed', 'cancelled'])
        .describe('\* `completed` - completed\n\* `failed` - failed\n\* `cancelled` - cancelled')
        .optional()
        .describe(
            'New terminal status for the Wizard run.\n\n\* `completed` - completed\n\* `failed` - failed\n\* `cancelled` - cancelled'
        ),
    error_code: zod
        .string()
        .max(wizardRunsPartialUpdateBodyErrorCodeMax)
        .nullish()
        .describe('Machine-readable reason the Wizard run failed.'),
})

/**
 * Pick the project a cloud Wizard run works in, while the run waits for that pick.
 */
export const wizardRunsProjectSelectionCreateBodyProjectMax = 512

export const WizardRunsProjectSelectionCreateBody = /* @__PURE__ */ zod.object({
    project: zod
        .string()
        .max(wizardRunsProjectSelectionCreateBodyProjectMax)
        .describe("Path of the project to work in, as one of the run's project options gives it."),
})

/**
 * API endpoints for managing Wizard run tasks. Access is scoped to the Wizard only.
 *
 * The Wizard should be the only client that can update the tasks of a run.
 */
export const wizardRunsTasksUpdateBodyTasksItemNameMax = 255

export const WizardRunsTasksUpdateBody = /* @__PURE__ */ zod.object({
    tasks: zod
        .array(
            zod.object({
                name: zod
                    .string()
                    .max(wizardRunsTasksUpdateBodyTasksItemNameMax)
                    .describe('Task name, unique within this run and stable across snapshots.'),
                status: zod
                    .enum(['created', 'running', 'completed', 'failed'])
                    .describe(
                        '\* `created` - created\n\* `running` - running\n\* `completed` - completed\n\* `failed` - failed'
                    )
                    .describe(
                        'Current task status reported by the setup agent.\n\n\* `created` - created\n\* `running` - running\n\* `completed` - completed\n\* `failed` - failed'
                    ),
            })
        )
        .describe("Complete task snapshot. An empty list clears the run's tasks."),
})

/**
 * Upsert a wizard session. The `session_id` key is the idempotency anchor — reposting the same `session_id` replaces the existing row. Returns 201 on create, 200 on update.
 */
export const wizardSessionsCreateBodyPendingInputOneIdMax = 255

export const wizardSessionsCreateBodyPendingInputOneQuestionCountMax = 100

export const wizardSessionsCreateBodyPendingInputOneSensitiveDefault = false
export const wizardSessionsCreateBodyPendingInputOnePromptsItemMax = 2000

export const wizardSessionsCreateBodyPendingInputOnePromptsMax = 10

export const wizardSessionsCreateBodyHandoffTextMax = 65536

export const wizardSessionsCreateBodySessionIdMax = 255

export const wizardSessionsCreateBodyWorkflowIdMax = 255

export const wizardSessionsCreateBodySkillIdMax = 255

export const WizardSessionsCreateBody = /* @__PURE__ */ zod
    .object({
        pending_input: zod
            .union([
                zod
                    .object({
                        id: zod
                            .string()
                            .max(wizardSessionsCreateBodyPendingInputOneIdMax)
                            .describe(
                                'Identifier the wizard mints for this question. Changes when a new question is asked.'
                            ),
                        asked_at: zod.iso
                            .datetime({ offset: true })
                            .optional()
                            .describe(
                                "UTC timestamp when the wizard asked. Defaults to the session's update time when absent."
                            ),
                        question_count: zod
                            .number()
                            .min(1)
                            .max(wizardSessionsCreateBodyPendingInputOneQuestionCountMax)
                            .optional()
                            .describe('How many questions this single ask covers.'),
                        sensitive: zod
                            .boolean()
                            .default(wizardSessionsCreateBodyPendingInputOneSensitiveDefault)
                            .describe('Whether the answer is a secret. Sensitive questions never carry prompt text.'),
                        prompts: zod
                            .array(zod.string().max(wizardSessionsCreateBodyPendingInputOnePromptsItemMax))
                            .max(wizardSessionsCreateBodyPendingInputOnePromptsMax)
                            .optional()
                            .describe('The question text shown to the user. Always empty for sensitive questions.'),
                    })
                    .describe(
                        'The in-flight `wizard_ask` question. Typed rather than a free-form dict so the shape the\nwidget renders is enforced at the edge instead of trusted from the producer.'
                    ),
                zod.null(),
            ])
            .optional()
            .describe(
                'Populated while the wizard is blocked on a question in the terminal. Null\/absent means no input is pending; a push without it clears the previous prompt.'
            ),
        handoff_text: zod
            .string()
            .max(wizardSessionsCreateBodyHandoffTextMax)
            .nullish()
            .describe(
                "Markdown handoff doc for the run (the wizard's setup report). Send it once the run has produced one; omitting it on later pushes keeps the stored value."
            ),
        session_id: zod
            .string()
            .max(wizardSessionsCreateBodySessionIdMax)
            .describe(
                "Stable identifier the wizard mints for this run (format: '{workflow_id}-{skill_id}-{started_at_iso}'). Reposting with the same session_id upserts the existing row."
            ),
        workflow_id: zod
            .string()
            .max(wizardSessionsCreateBodyWorkflowIdMax)
            .describe("High-level workflow being run, e.g. 'onboarding', 'migration', 'audit'."),
        skill_id: zod
            .string()
            .max(wizardSessionsCreateBodySkillIdMax)
            .describe("Specific skill within the workflow, e.g. 'nextjs', 'django', 'laravel'."),
        started_at: zod.iso
            .datetime({ offset: true })
            .describe('UTC timestamp when the wizard started this run. Matches the timestamp encoded in session_id.'),
        run_phase: zod
            .enum(['idle', 'running', 'completed', 'error'])
            .describe('\* `idle` - IDLE\n\* `running` - RUNNING\n\* `completed` - COMPLETED\n\* `error` - ERROR')
            .describe(
                'Lifecycle stage of the wizard run.\n\n\* `idle` - IDLE\n\* `running` - RUNNING\n\* `completed` - COMPLETED\n\* `error` - ERROR'
            ),
        tasks: zod.array(
            zod.object({
                id: zod.string(),
                title: zod.string(),
                status: zod
                    .enum(['pending', 'in_progress', 'completed', 'failed', 'canceled'])
                    .describe(
                        '\* `pending` - PENDING\n\* `in_progress` - IN_PROGRESS\n\* `completed` - COMPLETED\n\* `failed` - FAILED\n\* `canceled` - CANCELED'
                    ),
            })
        ),
        event_plan: zod
            .record(zod.string(), zod.unknown())
            .nullish()
            .describe(
                'Optional structured plan of events the wizard intends to instrument. Schema is workflow-specific.'
            ),
        error: zod
            .record(zod.string(), zod.unknown())
            .nullish()
            .describe("Populated when run_phase='error'. Shape: { type: string, message: string }."),
    })
    .describe('Input: validates the JSON the wizard CLI posts. team_id is derived from URL.')
