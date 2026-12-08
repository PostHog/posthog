// These tests check the CI workflows, not the planner. A failure here means a
// job condition in a workflow file changed what runs; the planner itself is covered by plan.test.ts.
import { load } from 'js-yaml'
import { spawnSync } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

import {
    type Context,
    type JsonValue,
    evaluateCondition,
    evaluateTemplate,
    evaluateValue,
    planFunctions,
} from '../src/expressions.ts'
import {
    type Outcome,
    type RawJob,
    type Scenario,
    type StepStub,
    type Workflow,
    flattenSteps,
    formatPlanError,
    loadWorkflow,
    planWorkflow,
    runningJobs,
} from '../src/plan.ts'
import {
    REPO_ROOT,
    SCRIPT_STUBS,
    allFiltersChanged,
    defaultScenarios,
    mergeQueue,
    pathsFilter,
    pullRequest,
    push,
    schedule,
    workflowDispatch,
} from '../src/scenarios.ts'

const WORKFLOWS_DIR = path.join(REPO_ROOT, '.github/workflows')
const workflowFiles = readdirSync(WORKFLOWS_DIR).filter((file) => file.endsWith('.yml') || file.endsWith('.yaml'))
// A bare file name lives under .github/workflows; a repo-relative path names a Depot CI workflow.
const workflowKey = (file: string): string => (file.includes('/') ? file : `.github/workflows/${file}`)
const cache = new Map<string, Workflow>()
const workflow = (file: string): Workflow => {
    const cached = cache.get(file)
    if (cached) {
        return cached
    }
    const loaded = loadWorkflow(path.join(REPO_ROOT, workflowKey(file)))
    cache.set(file, loaded)
    return loaded
}

type Stubs = Record<string, Record<string, StepStub>>

// What the selector scripts emit on a run where every filter matched and one product group was selected.
const backendSelectors: Stubs = {
    'detect-snapshot-mode': { detect: { outputs: { mode: 'normal' } } },
    'turbo-discover': { discover: { outputs: { run_legacy: 'true', matrix: '[{"group":"a"}]', mode: 'full' } } },
    'build-product-test-matrix': { build: { outputs: { include: '[{"group":"a"}]' } } },
    build_django_matrix: { build: { outputs: { include: '[{"group":"a"}]' } } },
}
const frontendSelectors: Stubs = {
    'select-jest-tests': {
        classify: { outputs: { mode: 'full', should_run: 'true', matrix: '[{"shard":1}]', shard_count: '1' } },
    },
}

interface Expectation {
    file: string
    scenario: Scenario
    runs?: string[]
    skipped?: string[]
    results?: Record<string, Outcome>
}

type ExpectationBuilder = (
    overrides: Partial<Scenario> & { name: string },
    rest: Omit<Expectation, 'file' | 'scenario'>
) => Expectation

const suite = (file: string, selectors: Stubs = {}): ExpectationBuilder => {
    const filters = allFiltersChanged(workflow(file))
    const scripted = SCRIPT_STUBS[workflowKey(file)]
    return (overrides, rest) => ({
        file,
        scenario: {
            github: pullRequest(),
            ...scripted,
            ...overrides,
            steps: { ...filters, ...selectors, ...overrides.steps },
        },
        ...rest,
    })
}
const DEPOT_BACKEND = '.depot/workflows/ci-backend.yml'
const depotBackend = suite(DEPOT_BACKEND, backendSelectors)
const frontend = suite('ci-frontend.yml', frontendSelectors)
const deltalite = suite('build-deltalite.yml')
const agentEgress = suite('ci-agent-egress.yml')
const llmAnalyticsImage = suite('cd-llm-analytics-image.yml')
const aeoImage = suite('cd-aeo-image.yml')
const containerImages = suite('container-images-cd.yml')
const PUBLIC_IMAGES_PAUSED = { CD_DEPLOY_ENABLED: 'true', PUBLIC_IMAGE_PUSH_PAUSED: 'true' }
const dispatchExpecting = (expectedSha: string): ReturnType<typeof workflowDispatch> => {
    const github = workflowDispatch()
    return { ...github, event: { ...(github.event as object), inputs: { 'expected-sha': expectedSha } } }
}
const noWorkerChanges = {
    posthog_build: {
        check_temporal_worker_changes: pathsFilter({ nodejs: false, selfDriving: false }),
    },
}
const mcpImage = suite('cd-mcp-image.yml')
const agentProxyImage = suite('cd-agent-proxy-image.yml')
const storybook = suite('ci-storybook.yml')
const PINNED_WORKFLOWS = [DEPOT_BACKEND, 'ci-frontend.yml']

interface ReleaseWorkflow {
    file: string
    // The job that decides whether the version needs a release, plus the step and output carrying
    // that verdict. Naming them rather than deriving them keeps a renamed job a test failure.
    check: string
    step: string
    output: string
    build: string
    publish: string
}

// The two PyPI parsers share a job layout; the npm one names everything differently.
const PYPI_PARSER_JOBS = {
    check: 'check-version',
    step: 'version',
    output: 'parser-release-needed',
    build: 'build-wheels',
    publish: 'publish',
} as const

const RELEASE_WORKFLOWS: ReleaseWorkflow[] = [
    { file: 'build-hogql-parser.yml', ...PYPI_PARSER_JOBS },
    { file: 'build-hogql-parser-rs.yml', ...PYPI_PARSER_JOBS },
    {
        file: 'build-hogql-parser-npm.yml',
        check: 'check-package-version',
        step: 'check-package-version',
        output: 'is-new-version',
        build: 'build-wasm',
        publish: 'publish-npm',
    },
]

// A release workflow builds its artifacts on a pull request as a check. Only a manual dispatch
// from master reaches the job that uploads to a registry. The version verdict is stubbed true,
// so the publish job is held back by the event and the ref alone.
const releaseExpectations = ({ file, check, step, output, build, publish }: ReleaseWorkflow): Expectation[] => {
    const release = suite(file, { [check]: { [step]: { outputs: { [output]: 'true' } } } })
    return [
        release({ name: 'ready PR' }, { runs: [check, build], skipped: [publish] }),
        release({ name: 'fork PR', github: pullRequest({ fork: true }) }, { runs: [check], skipped: [build, publish] }),
        release({ name: 'master dispatch', github: workflowDispatch() }, { runs: [check, build, publish] }),
        release(
            { name: 'branch dispatch', github: workflowDispatch('feat/example') },
            { runs: [check, build], skipped: [publish] }
        ),
    ]
}

const frontendOnlyFilters: Stubs = {
    changes: {
        filter: pathsFilter({
            backend: false,
            migrations: false,
            migrations_any: false,
            migration_replay: false,
            persons_sql: false,
            tasks_temporal: false,
            openapi_types: false,
            product_yamls: false,
            sdk_manifests: false,
        }),
    },
}

const allJobsExcept = (file: string, kept: string[]): string[] =>
    Object.keys(workflow(file).jobs).filter((id) => !kept.includes(id))

const EXPECTATIONS: Expectation[] = [
    // The master push runs on Depot CI: the per-commit checks and the schema dump, no matrices.
    depotBackend(
        { name: 'master push', github: push() },
        {
            runs: [
                'changes',
                'repo-checks',
                'sdk-major-guard',
                'check-migrations',
                'check-openapi-types',
                'django_tests',
            ],
            skipped: [
                'cancel-superseded-runs',
                'detect-snapshot-mode',
                'turbo-discover',
                'prime-schema-cache',
                'turbo-tests',
                'django',
                'get_clickhouse_versions',
                'build-product-test-matrix',
                'build_django_matrix',
                'build-hogql-parser-rs',
                'test-selection-verdict',
            ],
        }
    ),
    depotBackend(
        { name: 'ready PR, superseded and cancelled', cancelled: true },
        { results: { django_tests: 'cancelled', 'backend-coverage-report': 'cancelled' } }
    ),
    depotBackend(
        { name: 'draft PR', github: pullRequest({ draft: true }) },
        {
            runs: [
                'changes',
                'turbo-discover',
                'django',
                'repo-checks',
                'sdk-major-guard',
                'check-migrations',
                'check-openapi-types',
                'django_tests',
            ],
            skipped: ['turbo-tests', 'backend-coverage-report'],
        }
    ),
    depotBackend(
        {
            name: 'draft PR labeled run-ci-backend',
            github: pullRequest({ draft: true, labels: ['run-ci-backend'] }),
        },
        {
            runs: ['turbo-tests', 'django'],
        }
    ),
    depotBackend(
        { name: 'ready PR' },
        {
            runs: [
                'cancel-superseded-runs',
                'turbo-tests',
                'django',
                'backend-coverage-report',
                'django_tests',
                'get_clickhouse_versions',
                'build-product-test-matrix',
                'build_django_matrix',
                'build-hogql-parser-rs',
                'prime-schema-cache',
                'test-selection-verdict',
                'capture-test-selection',
            ],
            skipped: ['handle-snapshots', 'cancel-backend-on-openapi-check-failure', 'runtime-test-map'],
        }
    ),
    // Only the full 3-hourly matrix records the runtime test map; the core-only hourly runs skip it.
    depotBackend(
        {
            name: 'full scheduled run',
            github: { ...schedule(), event: { ...schedule().event, schedule: '23 */3 * * *' } },
        },
        { runs: ['django', 'turbo-tests', 'runtime-test-map'], skipped: ['test-selection-verdict'] }
    ),
    depotBackend(
        { name: 'core-only hourly run', github: schedule() },
        { skipped: ['runtime-test-map', 'test-selection-verdict'] }
    ),
    depotBackend(
        { name: 'ready PR with Trunk uploads', vars: { TRUNK_UPLOAD_ENABLED: 'true' } },
        { runs: ['trunk-ownership-map', 'turbo-tests', 'django'] }
    ),
    depotBackend(
        { name: 'master push with Trunk uploads', github: push(), vars: { TRUNK_UPLOAD_ENABLED: 'true' } },
        { skipped: ['trunk-ownership-map'] }
    ),
    depotBackend(
        { name: 'merge queue', github: mergeQueue() },
        {
            runs: ['turbo-tests', 'django', 'django_tests'],
            skipped: ['backend-coverage-report'],
        }
    ),
    // A product change that reaches no legacy code skips the Django suite, but the events_json
    // rows still run the changed products' listed paths, because product jobs read the legacy
    // events table only.
    depotBackend(
        {
            name: 'product-only PR whose products have events_json paths',
            steps: {
                changes: { filter: pathsFilter({ backend: true, legacy: false }) },
                'turbo-discover': {
                    discover: {
                        outputs: {
                            run_legacy: 'false',
                            matrix: '[{"group":"a"}]',
                            mode: '',
                            selection: '{"json_targets_files":"products/web_analytics/backend/hogql_queries"}',
                        },
                    },
                },
            },
        },
        { runs: ['turbo-tests', 'django', 'django_tests'] }
    ),
    depotBackend(
        {
            name: 'product-only PR without events_json paths',
            steps: {
                changes: { filter: pathsFilter({ backend: true, legacy: false }) },
                'turbo-discover': {
                    discover: {
                        outputs: {
                            run_legacy: 'false',
                            matrix: '[{"group":"a"}]',
                            mode: '',
                            selection: '{"json_targets_files":""}',
                        },
                    },
                },
            },
        },
        { runs: ['turbo-tests', 'django_tests', 'backend-coverage-report'], skipped: ['django'] }
    ),
    depotBackend(
        { name: 'draft PR labeled no-ci', github: pullRequest({ draft: true, labels: ['no-ci'] }) },
        {
            runs: ['cancel-superseded-runs', 'django_tests'],
            skipped: ['changes', 'django', 'turbo-tests', 'repo-checks', 'sdk-major-guard', 'check-migrations'],
        }
    ),
    // Depot CI never runs a fork's code. Only the gate runs, and it fails closed.
    depotBackend(
        { name: 'fork PR', github: pullRequest({ fork: true }) },
        { runs: ['django_tests'], skipped: allJobsExcept(DEPOT_BACKEND, ['django_tests']) }
    ),
    // A reuse clears every filter it scopes, so only posthog_cli, which it leaves alone, starts the freeze check.
    depotBackend(
        {
            name: 'CLI-only PR reusing an earlier result',
            steps: {
                changes: {
                    filter: pathsFilter({
                        backend: false,
                        migrations: false,
                        migrations_any: false,
                        migration_replay: false,
                        tasks_temporal: false,
                        openapi_types: false,
                        product_yamls: false,
                        repo_invariants: false,
                        hoglint: false,
                        sdk_manifests: false,
                        posthog_cli: true,
                    }),
                },
            },
        },
        { runs: ['changes', 'repo-checks', 'django_tests'] }
    ),
    depotBackend(
        { name: 'frontend-only PR', steps: frontendOnlyFilters },
        {
            runs: ['changes', 'django_tests'],
            skipped: [
                'detect-snapshot-mode',
                'turbo-tests',
                'django',
                'get_clickhouse_versions',
                'build_django_matrix',
                'build-hogql-parser-rs',
                'sdk-major-guard',
                'backend-coverage-report',
            ],
        }
    ),
    depotBackend(
        {
            name: 'ready PR, self-cancelled after a deterministic repo-checks failure',
            cancelled: true,
            completedBeforeCancel: ['changes', 'repo-checks'],
            steps: {
                'repo-checks': {
                    'Run repo invariants (whole-repo pytest guards)': { outcome: 'failure' },
                    'deterministic-failure': { outputs: { deterministic_failure: 'true' } },
                },
            },
        },
        {
            runs: ['django_tests', 'cancel-backend-on-repo-check-failure'],
            results: { 'repo-checks': 'failure' },
        }
    ),
    depotBackend(
        {
            name: 'ready PR, cancelled after repo-checks failed during setup',
            cancelled: true,
            completedBeforeCancel: ['changes', 'repo-checks'],
            steps: {
                'repo-checks': {
                    'Set up Python': { outcome: 'failure' },
                    'deterministic-failure': { outputs: { deterministic_failure: 'true' } },
                },
            },
        },
        { results: { 'repo-checks': 'failure', django_tests: 'cancelled' } }
    ),
    frontend(
        { name: 'draft PR', github: pullRequest({ draft: true }) },
        {
            runs: [
                'changes',
                'dynamic-ci-filter',
                'select-jest-tests',
                'jest',
                'frontend-typescript-checks',
                'frontend_tests',
            ],
        }
    ),
    frontend(
        { name: 'merge queue', github: mergeQueue() },
        {
            runs: ['jest', 'frontend_tests'],
            skipped: ['select-jest-tests', 'dynamic-ci-filter'],
        }
    ),
    frontend(
        { name: 'ready PR labeled run-ci-frontend', github: pullRequest({ labels: ['run-ci-frontend'] }) },
        {
            runs: ['jest'],
            skipped: ['select-jest-tests'],
        }
    ),
    frontend(
        { name: 'draft PR labeled no-ci', github: pullRequest({ draft: true, labels: ['no-ci'] }) },
        {
            runs: ['frontend_tests'],
            skipped: ['changes', 'jest', 'frontend-format', 'frontend-typescript-checks', 'dynamic-ci-filter'],
        }
    ),
    frontend(
        { name: 'fork PR', github: pullRequest({ fork: true }) },
        {
            runs: ['jest', 'frontend_tests'],
            skipped: ['dynamic-ci-filter', 'capture-jest-selection', 'report-test-signals', 'calculate-running-time'],
        }
    ),
    frontend(
        { name: 'master push', github: push() },
        {
            runs: ['frontend-format', 'frontend-typescript-checks', 'frontend_tests'],
            skipped: ['jest', 'select-jest-tests', 'dynamic-ci-filter'],
        }
    ),
    frontend(
        { name: 'hourly schedule', github: schedule() },
        {
            runs: ['jest', 'jest-replay-shared', 'frontend_tests'],
            skipped: ['frontend-format', 'frontend-bundle-size', 'frontend-typescript-checks'],
        }
    ),
    frontend(
        { name: 'ready PR, superseded and cancelled', cancelled: true },
        {
            results: { frontend_tests: 'cancelled' },
        }
    ),
    // vr-skip posts the Visual Review status for a commit that needs no visual run. Without it
    // that required status never arrives, and no gate job turns red to show it.
    storybook(
        {
            name: 'ready PR without frontend changes',
            vars: { VISUAL_REVIEW_REPORT_NO_RUN: 'true' },
            jobOutputs: { changes: { frontend: 'false' } },
        },
        { runs: ['vr-skip'], skipped: ['build-storybook', 'vr-setup'] }
    ),
    storybook(
        {
            name: 'ready PR without frontend changes, report variable unset',
            jobOutputs: { changes: { frontend: 'false' } },
        },
        { skipped: ['vr-skip'] }
    ),
    storybook(
        {
            name: 'fork PR without frontend changes',
            github: pullRequest({ fork: true }),
            vars: { VISUAL_REVIEW_REPORT_NO_RUN: 'true' },
            jobOutputs: { changes: { frontend: 'false' } },
        },
        { skipped: ['vr-skip'] }
    ),
    storybook(
        {
            name: 'merge queue without frontend changes',
            github: mergeQueue(),
            vars: { VISUAL_REVIEW_REPORT_NO_RUN: 'true' },
            jobOutputs: { changes: { frontend: 'false' } },
        },
        { runs: ['vr-skip'] }
    ),
    storybook(
        { name: 'master push', github: push(), vars: { VISUAL_REVIEW_REPORT_NO_RUN: 'true' } },
        { skipped: ['vr-skip'] }
    ),
    storybook(
        {
            name: 'ready PR whose frontend changes select no stories',
            vars: { VISUAL_REVIEW_REPORT_NO_RUN: 'true' },
            jobOutputs: { changes: { frontend: 'true' } },
            steps: { 'select-stories': { classify: { outputs: { should_run: 'false' } } } },
        },
        { runs: ['build-storybook', 'select-stories', 'vr-skip'] }
    ),
    storybook(
        {
            name: 'ready PR whose frontend changes select stories',
            vars: { VISUAL_REVIEW_REPORT_NO_RUN: 'true' },
            jobOutputs: { changes: { frontend: 'true' } },
            steps: { 'select-stories': { classify: { outputs: { should_run: 'true' } } } },
        },
        { runs: ['select-stories'], skipped: ['vr-skip'] }
    ),
    ...[
        { file: 'ci-rust.yml', gates: ['rust_tests'], ready: ['changes', 'dynamic-ci-filter'], queued: ['changes'] },
        {
            file: 'ci-python.yml',
            gates: ['python_tests'],
            ready: ['changes', 'dynamic-ci-filter'],
            queued: ['changes'],
        },
        { file: 'ci-duplication.yml', gates: [], ready: ['duplication'], queued: undefined },
    ].flatMap(({ file, gates, ready, queued }) => {
        const gated = suite(file)
        return [
            gated(
                { name: 'draft PR labeled no-ci', github: pullRequest({ draft: true, labels: ['no-ci'] }) },
                { runs: gates, skipped: allJobsExcept(file, gates) }
            ),
            gated(
                { name: 'ready PR labeled no-ci', github: pullRequest({ labels: ['no-ci'] }) },
                { runs: [...ready, ...gates] }
            ),
            gated(
                {
                    name: 'PR labeled no-ci marked ready',
                    github: pullRequest({ labels: ['no-ci'], action: 'ready_for_review' }),
                },
                { runs: [...ready, ...gates] }
            ),
            ...(queued
                ? [
                      gated(
                          { name: 'merge queue labeled no-ci', github: mergeQueue({ labels: ['no-ci'] }) },
                          { runs: [...queued, ...gates] }
                      ),
                  ]
                : []),
        ]
    }),
    ...RELEASE_WORKFLOWS.flatMap(releaseExpectations),
    ...[pullRequest(), pullRequest({ fork: true })].map((github, index) =>
        agentEgress(
            { name: index ? 'fork PR' : 'ready PR', github, vars: { CD_DEPLOY_ENABLED: 'true' } },
            { runs: ['test', 'images'], skipped: ['publish'] }
        )
    ),
    ...[push(), workflowDispatch()].map((github, index) =>
        agentEgress(
            { name: index ? 'master dispatch' : 'master push', github, vars: { CD_DEPLOY_ENABLED: 'true' } },
            { runs: ['test', 'images', 'publish'] }
        )
    ),
    agentEgress(
        { name: 'branch dispatch', github: workflowDispatch('feat/example'), vars: { CD_DEPLOY_ENABLED: 'true' } },
        { runs: ['test', 'images'], skipped: ['publish'] }
    ),
    agentEgress(
        { name: 'publishing disabled', github: push(), vars: { CD_DEPLOY_ENABLED: 'false' } },
        { skipped: ['publish'] }
    ),
    agentEgress(
        {
            name: 'publication paused',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true', ORDERED_IMAGE_ALIAS_PAUSED: 'true' },
        },
        { runs: ['test', 'images'], skipped: ['publish'] }
    ),
    agentEgress(
        {
            name: 'foreign repository',
            github: { ...push(), repository_owner: 'octocat' },
            vars: { CD_DEPLOY_ENABLED: 'true' },
        },
        { skipped: ['publish'] }
    ),
    agentEgress(
        {
            name: 'failed image smoke check',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true' },
            steps: { images: { 'Check runtime startup, relay transport and enrollment': { outcome: 'failure' } } },
        },
        { results: { images: 'failure', publish: 'skipped' } }
    ),
    ...[push(), workflowDispatch()].map((github, index) =>
        llmAnalyticsImage(
            { name: index ? 'master dispatch' : 'master push', github, vars: { CD_DEPLOY_ENABLED: 'true' } },
            { runs: ['posthog_llm_analytics_build', 'ordered_image_alias'] }
        )
    ),
    llmAnalyticsImage(
        {
            name: 'publication paused',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true', ORDERED_IMAGE_ALIAS_PAUSED: 'true' },
        },
        { runs: ['posthog_llm_analytics_build'], skipped: ['ordered_image_alias'] }
    ),
    llmAnalyticsImage(
        { name: 'publishing disabled', github: push(), vars: { CD_DEPLOY_ENABLED: 'false' } },
        { runs: ['posthog_llm_analytics_build'], skipped: ['ordered_image_alias'] }
    ),
    llmAnalyticsImage(
        {
            name: 'labeled PR',
            github: pullRequest({ labels: ['build-llm-analytics-image'] }),
            vars: { CD_DEPLOY_ENABLED: 'true' },
        },
        { runs: ['posthog_llm_analytics_build'], skipped: ['ordered_image_alias'] }
    ),
    llmAnalyticsImage(
        { name: 'ready PR', vars: { CD_DEPLOY_ENABLED: 'true' } },
        { skipped: ['posthog_llm_analytics_build', 'ordered_image_alias'] }
    ),
    llmAnalyticsImage(
        { name: 'branch dispatch', github: workflowDispatch('feat/example'), vars: { CD_DEPLOY_ENABLED: 'true' } },
        { runs: ['posthog_llm_analytics_build'], skipped: ['ordered_image_alias'] }
    ),
    llmAnalyticsImage(
        {
            name: 'foreign repository',
            github: { ...push(), repository_owner: 'octocat' },
            vars: { CD_DEPLOY_ENABLED: 'true' },
        },
        { skipped: ['posthog_llm_analytics_build', 'ordered_image_alias'] }
    ),
    llmAnalyticsImage(
        {
            name: 'failed build',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true' },
            steps: { posthog_llm_analytics_build: { build: { outcome: 'failure' } } },
        },
        {
            results: {
                posthog_llm_analytics_build: 'failure',
                ordered_image_alias: 'skipped',
            },
        }
    ),
    ...[push(), workflowDispatch()].map((github, index) =>
        mcpImage(
            { name: index ? 'master dispatch' : 'master push', github, vars: { CD_DEPLOY_ENABLED: 'true' } },
            { runs: ['build', 'deploy', 'ordered_image_alias'] }
        )
    ),
    mcpImage(
        {
            name: 'publication paused',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true', ORDERED_IMAGE_ALIAS_PAUSED: 'true' },
        },
        { runs: ['build', 'deploy'], skipped: ['ordered_image_alias'] }
    ),
    mcpImage(
        { name: 'publishing disabled', github: push(), vars: { CD_DEPLOY_ENABLED: 'false' } },
        { runs: ['build'], skipped: ['deploy', 'ordered_image_alias'] }
    ),
    mcpImage(
        {
            name: 'labeled PR',
            github: pullRequest({ labels: ['build-mcp-image'] }),
            vars: { CD_DEPLOY_ENABLED: 'true' },
        },
        { runs: ['build'], skipped: ['deploy', 'ordered_image_alias'] }
    ),
    mcpImage(
        { name: 'ready PR', vars: { CD_DEPLOY_ENABLED: 'true' } },
        { skipped: ['build', 'deploy', 'ordered_image_alias'] }
    ),
    mcpImage(
        { name: 'branch dispatch', github: workflowDispatch('feat/example'), vars: { CD_DEPLOY_ENABLED: 'true' } },
        { runs: ['build'], skipped: ['deploy', 'ordered_image_alias'] }
    ),
    mcpImage(
        {
            name: 'foreign repository',
            github: { ...push(), repository_owner: 'octocat' },
            vars: { CD_DEPLOY_ENABLED: 'true' },
        },
        { skipped: ['build', 'deploy', 'ordered_image_alias'] }
    ),
    mcpImage(
        {
            name: 'failed build',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true' },
            steps: { build: { push: { outcome: 'failure' } } },
        },
        {
            results: {
                build: 'failure',
                deploy: 'skipped',
                ordered_image_alias: 'skipped',
            },
        }
    ),
    mcpImage(
        {
            name: 'failed dispatch',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true' },
            steps: { deploy: { deployer: { outcome: 'failure' } } },
        },
        {
            results: {
                build: 'success',
                deploy: 'failure',
                ordered_image_alias: 'success',
            },
        }
    ),
    ...[push(), workflowDispatch()].map((github, index) =>
        agentProxyImage(
            { name: index ? 'master dispatch' : 'master push', github, vars: { CD_DEPLOY_ENABLED: 'true' } },
            { runs: ['build', 'deploy', 'ordered_image_alias'] }
        )
    ),
    agentProxyImage(
        {
            name: 'publication paused',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true', ORDERED_IMAGE_ALIAS_PAUSED: 'true' },
        },
        { runs: ['build', 'deploy'], skipped: ['ordered_image_alias'] }
    ),
    agentProxyImage(
        { name: 'publishing disabled', github: push(), vars: { CD_DEPLOY_ENABLED: 'false' } },
        { skipped: ['build', 'deploy', 'ordered_image_alias'] }
    ),
    agentProxyImage(
        { name: 'branch dispatch', github: workflowDispatch('feat/example'), vars: { CD_DEPLOY_ENABLED: 'true' } },
        { runs: ['build'], skipped: ['deploy', 'ordered_image_alias'] }
    ),
    agentProxyImage(
        {
            name: 'foreign repository',
            github: { ...push(), repository_owner: 'octocat' },
            vars: { CD_DEPLOY_ENABLED: 'true' },
        },
        { skipped: ['build', 'deploy', 'ordered_image_alias'] }
    ),
    agentProxyImage(
        {
            name: 'failed build',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true' },
            steps: { build: { push: { outcome: 'failure' } } },
        },
        {
            results: {
                build: 'failure',
                deploy: 'skipped',
                ordered_image_alias: 'skipped',
            },
        }
    ),
    agentProxyImage(
        {
            name: 'failed dispatch',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true' },
            steps: { deploy: { deployer: { outcome: 'failure' } } },
        },
        {
            results: {
                build: 'success',
                deploy: 'failure',
                ordered_image_alias: 'success',
            },
        }
    ),
    ...[push(), workflowDispatch()].map((github, index) =>
        aeoImage(
            { name: index ? 'master dispatch' : 'master push', github, vars: { CD_DEPLOY_ENABLED: 'true' } },
            { runs: ['posthog_aeo_build', 'ordered_image_alias'] }
        )
    ),
    containerImages(
        { name: 'master push, public images paused', github: push(), vars: PUBLIC_IMAGES_PAUSED },
        { runs: ['posthog_build', 'paused_release_fanout'] }
    ),
    containerImages(
        { name: 'master push', github: push(), vars: { CD_DEPLOY_ENABLED: 'true' } },
        { runs: ['posthog_build'], skipped: ['paused_release_fanout'] }
    ),
    containerImages(
        { name: 'master dispatch, public images paused', github: workflowDispatch(), vars: PUBLIC_IMAGES_PAUSED },
        { runs: ['posthog_build'], skipped: ['paused_release_fanout'] }
    ),
    containerImages(
        {
            name: 'publishing disabled, public images paused',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'false', PUBLIC_IMAGE_PUSH_PAUSED: 'true' },
        },
        { skipped: ['posthog_build', 'paused_release_fanout'] }
    ),
    aeoImage(
        {
            name: 'publication paused',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true', ORDERED_IMAGE_ALIAS_PAUSED: 'true' },
        },
        { runs: ['posthog_aeo_build'], skipped: ['ordered_image_alias'] }
    ),
    aeoImage(
        { name: 'publishing disabled', github: push(), vars: { CD_DEPLOY_ENABLED: 'false' } },
        { runs: ['posthog_aeo_build'], skipped: ['ordered_image_alias'] }
    ),
    aeoImage(
        {
            name: 'labeled PR',
            github: pullRequest({ labels: ['build-aeo-image'] }),
            vars: { CD_DEPLOY_ENABLED: 'true' },
        },
        { runs: ['posthog_aeo_build'], skipped: ['ordered_image_alias'] }
    ),
    // A fork's labeled PR never reaches the AWS steps, which would fail without the repository's secrets.
    aeoImage(
        {
            name: 'labeled fork PR',
            github: pullRequest({ labels: ['build-aeo-image'], fork: true }),
            vars: { CD_DEPLOY_ENABLED: 'true' },
        },
        { skipped: ['posthog_aeo_build', 'ordered_image_alias'] }
    ),
    aeoImage(
        { name: 'ready PR', vars: { CD_DEPLOY_ENABLED: 'true' } },
        { skipped: ['posthog_aeo_build', 'ordered_image_alias'] }
    ),
    aeoImage(
        { name: 'branch dispatch', github: workflowDispatch('feat/example'), vars: { CD_DEPLOY_ENABLED: 'true' } },
        { runs: ['posthog_aeo_build'], skipped: ['ordered_image_alias'] }
    ),
    aeoImage(
        {
            name: 'foreign repository',
            github: { ...push(), repository_owner: 'octocat' },
            vars: { CD_DEPLOY_ENABLED: 'true' },
        },
        { skipped: ['posthog_aeo_build', 'ordered_image_alias'] }
    ),
    aeoImage(
        {
            name: 'failed build',
            github: push(),
            vars: { CD_DEPLOY_ENABLED: 'true' },
            steps: { posthog_aeo_build: { build: { outcome: 'failure' } } },
        },
        {
            results: {
                posthog_aeo_build: 'failure',
                ordered_image_alias: 'skipped',
            },
        }
    ),
    deltalite({ name: 'ready PR' }, { runs: ['check-version', 'build-wheels'], skipped: ['publish'] }),
    deltalite(
        { name: 'fork PR', github: pullRequest({ fork: true }) },
        { runs: ['check-version'], skipped: ['build-wheels', 'publish'] }
    ),
    deltalite(
        { name: 'master dispatch', github: workflowDispatch() },
        { runs: ['check-version', 'build-wheels', 'publish'] }
    ),
    deltalite(
        { name: 'branch dispatch', github: workflowDispatch('feat/example') },
        { runs: ['check-version', 'build-wheels'], skipped: ['publish'] }
    ),
    // The base branch's size reports are built beside the required check, not after it, and only
    // for a pull request that has a base commit to compare against.
    frontend(
        { name: 'ready PR, vs-base reports built beside the size check' },
        { runs: ['frontend-base-reports', 'frontend-size-report'] }
    ),
    frontend(
        { name: 'merge queue, no base to compare against', github: mergeQueue() },
        { skipped: ['frontend-base-reports', 'frontend-size-report'] }
    ),
    frontend(
        { name: 'master push, no base to compare against', github: push() },
        { skipped: ['frontend-base-reports', 'frontend-size-report'] }
    ),
]

interface StepExpectation {
    file: string
    job: string
    step: string
    scenario: Scenario
    runs: boolean
}

const E2E_DISPATCH: Scenario = {
    name: 'manual dispatch',
    github: workflowDispatch('feat/example'),
    steps: {
        changes: {
            decide: { outputs: { shouldRun: 'true' } },
            'schema-key': { outputs: { migrations_key: 'posthog-schema-mig-test' } },
        },
    },
}

const mirrorPullRequest = (): Scenario['github'] =>
    JSON.parse(JSON.stringify(pullRequest()).replaceAll('PostHog/posthog', 'PostHog/example'))

const pathsFilterJobs = workflowFiles.flatMap((file) =>
    Object.entries(workflow(file).jobs).flatMap(([job, definition]) =>
        definition.steps?.some(
            (step) =>
                step.id === 'app-token' &&
                String(step.with?.['client-id']).includes('GH_APP_POSTHOG_PATHS_FILTER_APP_ID')
        )
            ? [{ file, job }]
            : []
    )
)

const LABEL_REMOVAL_EXPECTATIONS: StepExpectation[] = [
    ...[
        { file: DEPOT_BACKEND, label: 'run-ci-backend', job: 'remove-full-run-label', step: 'full-run-label-token' },
        { file: 'ci-frontend.yml', label: 'run-ci-frontend', job: 'changes', step: 'full-run-label' },
    ].flatMap(({ file, label, job, step }) =>
        [
            { name: `ready PR labeled ${label}`, github: pullRequest({ labels: [label] }), runs: true },
            { name: `draft PR labeled ${label}`, github: pullRequest({ draft: true, labels: [label] }), runs: true },
            { name: 'unlabeled ready PR', github: pullRequest(), runs: false },
            {
                name: `re-run of a PR labeled ${label}`,
                github: { ...pullRequest({ labels: [label] }), run_attempt: '2' },
                runs: false,
            },
            { name: `merge queue labeled ${label}`, github: mergeQueue({ labels: [label] }), runs: false },
            { name: `fork PR labeled ${label}`, github: pullRequest({ fork: true, labels: [label] }), runs: false },
            { name: 'master push', github: push(), runs: false },
            { name: 'hourly schedule', github: schedule(), runs: false },
        ].map(
            ({ name, github, runs }): StepExpectation => ({
                file,
                job,
                step,
                scenario: { name, github, steps: allFiltersChanged(workflow(file)) },
                runs,
            })
        )
    ),
    ...(
        [
            {
                name: 'backend-only push labeled run-ci-frontend',
                filter: { outputs: { frontend_code: 'false' } },
                exclude: { outputs: { outside_node_product_workspaces: 'true' } },
                runs: false,
            },
            {
                name: 'Node-workspace-only push labeled run-ci-frontend',
                filter: { outputs: { frontend_code: 'true' } },
                exclude: { outputs: { outside_node_product_workspaces: 'false' } },
                runs: false,
            },
            {
                name: 'failed filter step on a PR labeled run-ci-frontend',
                filter: { outcome: 'failure' },
                exclude: {},
                runs: true,
            },
        ] as { name: string; filter: StepStub; exclude: StepStub; runs: boolean }[]
    ).map(({ name, filter, exclude, runs }): StepExpectation => {
        const filters = allFiltersChanged(workflow('ci-frontend.yml'))
        return {
            file: 'ci-frontend.yml',
            job: 'changes',
            step: 'full-run-label',
            scenario: {
                name,
                github: pullRequest({ labels: ['run-ci-frontend'] }),
                steps: { ...filters, changes: { ...filters.changes, filter, exclude } },
            },
            runs,
        }
    }),
    ...(
        [
            {
                name: 'App token minted on a PR labeled run-ci-backend',
                token: { outputs: { token: 'app-token' } },
                runs: true,
            },
            {
                name: 'App token mint failed on a PR labeled run-ci-backend',
                token: { outcome: 'failure' },
                runs: false,
            },
        ] as { name: string; token: StepStub; runs: boolean }[]
    ).map(({ name, token, runs }): StepExpectation => {
        const filters = allFiltersChanged(workflow(DEPOT_BACKEND))
        return {
            file: DEPOT_BACKEND,
            job: 'remove-full-run-label',
            step: 'full-run-label',
            scenario: {
                name,
                github: pullRequest({ labels: ['run-ci-backend'] }),
                steps: { ...filters, 'remove-full-run-label': { 'full-run-label-token': token } },
            },
            runs,
        }
    }),
]

const STEP_EXPECTATIONS: StepExpectation[] = [
    ...[
        { name: 'schema cache hit', matched: 'posthog-schema-mig-v2-hit', first: null, retry: null, prime: true },
        { name: 'schema cache miss, fallback ready', matched: '', first: 'success', retry: null, prime: true },
        {
            name: 'schema cache miss, fallback after the wait',
            matched: '',
            first: 'failure',
            retry: 'success',
            prime: true,
        },
        { name: 'schema cache miss, no fallback', matched: '', first: 'failure', retry: 'failure', prime: false },
    ].flatMap(({ name, matched, first, retry, prime }): StepExpectation[] => {
        const scenario: Scenario = {
            name,
            github: E2E_DISPATCH.github,
            steps: {
                ...E2E_DISPATCH.steps,
                playwright: {
                    'schema-cache': { outputs: { 'cache-matched-key': matched } },
                    'schema-fallback': { outcome: (first ?? 'success') as 'success' | 'failure' },
                    'schema-fallback-retry': { outcome: (retry ?? 'success') as 'success' | 'failure' },
                },
            },
        }
        const expectation = (step: string, runs: boolean): StepExpectation => ({
            file: 'ci-e2e-playwright.yml',
            job: 'playwright',
            step,
            scenario,
            runs,
        })
        return [
            expectation('schema-fallback', first !== null),
            expectation('schema-fallback-wait', first === 'failure'),
            expectation('prime-schema', prime),
        ]
    }),
    ...[
        {
            name: 'exact schema hit',
            matched: 'posthog-schema-mig-v2-hit',
            kept: '',
            first: null,
            retry: null,
            prime: true,
        },
        {
            name: 'kept hourly fallback',
            matched: 'posthog-schema-master-old',
            kept: 'true',
            first: null,
            retry: null,
            prime: true,
        },
        {
            name: 'discarded hourly fallback, fallback ready',
            matched: 'posthog-schema-master-old',
            kept: 'false',
            first: 'success',
            retry: null,
            prime: true,
        },
        {
            name: 'discarded hourly fallback, no fallback',
            matched: 'posthog-schema-master-old',
            kept: 'false',
            first: 'failure',
            retry: 'failure',
            prime: false,
        },
        {
            name: 'schema cache miss, fallback after the wait',
            matched: '',
            kept: '',
            first: 'failure',
            retry: 'success',
            prime: true,
        },
    ].flatMap(({ name, matched, kept, first, retry, prime }): StepExpectation[] => {
        const scenario: Scenario = {
            name,
            github: schedule(),
            steps: {
                ...allFiltersChanged(workflow('ci-mcp.yml')),
                'integration-tests': {
                    'schema-key': {
                        outputs: {
                            key: 'posthog-schema-master-merge-base',
                            migrations_key: 'posthog-schema-mig-v2-hit',
                        },
                    },
                    'schema-cache': { outputs: { 'cache-matched-key': matched } },
                    'validate-schema': { outputs: kept ? { kept } : {} },
                    'schema-fallback': { outcome: (first ?? 'success') as 'success' | 'failure' },
                    'schema-fallback-retry': { outcome: (retry ?? 'success') as 'success' | 'failure' },
                },
            },
        }
        const expectation = (step: string, runs: boolean): StepExpectation => ({
            file: 'ci-mcp.yml',
            job: 'integration-tests',
            step,
            scenario,
            runs,
        })
        return [
            expectation('schema-fallback', first !== null),
            expectation('schema-fallback-wait', first === 'failure'),
            expectation('prime-schema', prime),
        ]
    }),
    ...[
        { name: 'plan-only PR', mode: 'plan', matrix: [{}], fork: false, failed: false, runs: false },
        { name: 'upload-mode PR', mode: 'upload', matrix: [{}], fork: false, failed: false, runs: true },
        { name: 'upload-mode fork PR', mode: 'upload', matrix: [{}], fork: true, failed: false, runs: false },
        { name: 'upload-mode empty matrix', mode: 'upload', matrix: [], fork: false, failed: false, runs: false },
        { name: 'failed plan', mode: 'upload', matrix: [{}], fork: false, failed: true, runs: false },
    ].map(({ name, mode, matrix, fork, failed, runs }) => ({
        file: 'release.yml',
        job: 'plan',
        step: 'cache-dist',
        scenario: {
            name,
            github: pullRequest({ fork }),
            steps: {
                plan: {
                    plan: {
                        outcome: failed ? ('failure' as const) : ('success' as const),
                        outputs: {
                            manifest: JSON.stringify({
                                ci: { github: { pr_run_mode: mode, artifacts_matrix: { include: matrix } } },
                            }),
                        },
                    },
                },
            },
        },
        runs,
    })),
    // The backend test selector runs on a legacy diff, and on a ready PR's product-only diff,
    // where turbo-discover.js trusts a product cascade's selection by phase.
    ...[
        { name: 'ready legacy PR', legacy: true, github: pullRequest(), runs: true },
        { name: 'ready product-only PR', legacy: false, github: pullRequest(), runs: true },
        { name: 'draft legacy PR', legacy: true, github: pullRequest({ draft: true }), runs: true },
        { name: 'draft product-only PR', legacy: false, github: pullRequest({ draft: true }), runs: false },
        {
            name: 'product-only PR labeled run-ci-backend',
            legacy: false,
            github: pullRequest({ labels: ['run-ci-backend'] }),
            runs: false,
        },
        { name: 'merge queue product-only PR', legacy: false, github: mergeQueue(), runs: false },
    ].map(({ name, legacy, github, runs }) => ({
        file: DEPOT_BACKEND,
        job: 'turbo-discover',
        step: 'select',
        scenario: {
            name,
            github,
            steps: { changes: { filter: pathsFilter({ backend: true, legacy }) } },
        },
        runs,
    })),
    // The merge queue stays cold, so nothing a pull request influences can change what lands.
    ...[
        { name: 'ready product-only PR', legacy: false, github: pullRequest(), runs: true },
        { name: 'draft product-only PR', legacy: false, github: pullRequest({ draft: true }), runs: true },
        { name: 'ready legacy PR', legacy: true, github: pullRequest(), runs: false },
        { name: 'merge queue product-only PR', legacy: false, github: mergeQueue(), runs: false },
        { name: 'hourly schedule', legacy: false, github: schedule(), runs: false },
        { name: 'manual dispatch', legacy: false, github: workflowDispatch(), runs: false },
    ].map(({ name, legacy, github, runs }) => ({
        file: DEPOT_BACKEND,
        job: 'turbo-discover',
        step: 'hoglint-facts',
        scenario: { name, github, steps: { changes: { filter: pathsFilter({ backend: true, legacy }) } } },
        runs,
    })),
    ...[
        { name: 'ready PR', github: pullRequest(), runs: true },
        { name: 'draft PR', github: pullRequest({ draft: true }), runs: true },
        { name: 'merge queue', github: mergeQueue(), runs: false },
        { name: 'master push', github: push(), runs: false },
        { name: 'manual dispatch on master', github: workflowDispatch(), runs: false },
    ].map(({ name, github, runs }) => ({
        file: DEPOT_BACKEND,
        job: 'repo-checks',
        step: 'hoglint-facts',
        scenario: { name, github, steps: allFiltersChanged(workflow(DEPOT_BACKEND)) },
        runs,
    })),
    ...[
        { name: 'ready PR', github: pullRequest(), runs: true },
        {
            name: 'PR with the maintenance label',
            github: pullRequest({ labels: ['posthog-cli-maintenance'] }),
            runs: false,
        },
        { name: 'merge queue', github: mergeQueue(), runs: false },
        // Anyone can name a branch trunk-merge/, so only the Trunk app's pull request skips the check.
        {
            name: 'PR from a person on a trunk-merge/ branch',
            github: pullRequest({ headRef: 'trunk-merge/x' }),
            runs: true,
        },
    ].map(({ name, github, runs }) => ({
        file: DEPOT_BACKEND,
        job: 'repo-checks',
        step: 'posthog-cli-frozen',
        scenario: { name, github, steps: allFiltersChanged(workflow(DEPOT_BACKEND)) },
        runs,
    })),
    ...[
        { name: 'master push', github: push(), stubs: {}, runs: true },
        {
            name: 'master push, check failed',
            github: push(),
            stubs: { hoglint: { outcome: 'failure' as const } },
            runs: false,
        },
        {
            name: 'master push, staging failed',
            github: push(),
            stubs: { 'hoglint-facts-stage': { outcome: 'failure' as const } },
            runs: false,
        },
        { name: 'ready PR', github: pullRequest(), stubs: {}, runs: false },
        { name: 'merge queue', github: mergeQueue(), stubs: {}, runs: false },
        { name: 'manual dispatch on master', github: workflowDispatch(), stubs: {}, runs: false },
    ].map(({ name, github, stubs, runs }) => ({
        file: DEPOT_BACKEND,
        job: 'repo-checks',
        step: 'hoglint-facts-upload',
        scenario: {
            name,
            github,
            steps: { ...allFiltersChanged(workflow(DEPOT_BACKEND)), 'repo-checks': stubs },
        },
        runs,
    })),
    ...[
        { name: 'exact schema hit', matched: 'posthog-schema-mig-v2-exact', runs: false },
        { name: 'schema cache miss', matched: '', runs: false },
        { name: 'master snapshot fallback', matched: `posthog-schema-master-${'a'.repeat(40)}`, runs: true },
    ].map(({ name, matched, runs }) => ({
        file: DEPOT_BACKEND,
        job: 'check-migrations',
        step: 'validate-master-schema',
        scenario: {
            name,
            github: mergeQueue(),
            steps: {
                ...allFiltersChanged(workflow(DEPOT_BACKEND)),
                'check-migrations': {
                    'master-schema-key': { outputs: { key: 'posthog-schema-mig-v2-exact' } },
                    'master-schema-cache': { outputs: { 'cache-matched-key': matched } },
                },
            },
        },
        runs,
    })),
    ...pathsFilterJobs.flatMap(({ file, job }) => [
        {
            file,
            job,
            step: 'app-token',
            scenario: { name: 'canonical PR token', github: pullRequest() },
            runs: true,
        },
        {
            file,
            job,
            step: 'app-token',
            scenario: { name: 'mirror PR token', github: mirrorPullRequest() },
            runs: false,
        },
        {
            file,
            job,
            step: 'app-token',
            scenario: { name: 'fork PR token', github: pullRequest({ fork: true }) },
            runs: false,
        },
    ]),
    ...[
        { name: 'known fallback', needsDependencies: 'false', fork: false },
        { name: 'empty source selection', needsDependencies: 'false', fork: false },
        { name: 'selective PR', needsDependencies: 'true', fork: false },
        { name: 'selective fork PR', needsDependencies: 'true', fork: true },
    ].flatMap(({ name, needsDependencies, fork }) =>
        ['setup-gh-token', 'selector-install'].map((step) => ({
            file: 'ci-frontend.yml',
            job: 'select-jest-tests',
            step,
            scenario: {
                name,
                github: pullRequest({ fork }),
                steps: {
                    ...allFiltersChanged(workflow('ci-frontend.yml')),
                    'select-jest-tests': { prepare: { outputs: { needs_dependencies: needsDependencies } } },
                },
            },
            runs: needsDependencies === 'true' && (step === 'selector-install' || !fork),
        }))
    ),
    {
        file: 'ci-frontend.yml',
        job: 'changes',
        step: 'filter',
        scenario: { name: 'hourly schedule', github: schedule() },
        runs: false,
    },
    ...PINNED_WORKFLOWS.flatMap((file) => [
        {
            file,
            job: 'changes',
            step: 'filter',
            scenario: { name: 'ready PR', github: pullRequest() },
            runs: true,
        },
        { file, job: 'changes', step: 'filter', scenario: { name: 'master push', github: push() }, runs: false },
        {
            file,
            job: 'changes',
            step: 'app-token',
            scenario: { name: 'ready PR', github: pullRequest() },
            runs: true,
        },
        {
            file,
            job: 'changes',
            step: 'app-token',
            scenario: { name: 'fork PR', github: pullRequest({ fork: true }) },
            runs: false,
        },
    ]),
    { file: 'ci-e2e-playwright.yml', job: 'changes', step: 'schema-key', scenario: E2E_DISPATCH, runs: true },
    { file: 'ci-e2e-playwright.yml', job: 'playwright', step: 'schema-cache', scenario: E2E_DISPATCH, runs: true },
    ...[
        { name: 'ready PR', github: pullRequest(), runs: true },
        { name: 'hourly schedule', github: schedule(), runs: true },
        { name: 'manual dispatch', github: workflowDispatch(), runs: false },
    ].flatMap(({ name, github, runs }) =>
        [
            { job: 'turbo-discover', step: 'schema-key' },
            { job: 'django', step: 'prime-schema' },
        ].map(({ job, step }) => ({
            file: DEPOT_BACKEND,
            job,
            step,
            scenario: { name, github, steps: { ...allFiltersChanged(workflow(DEPOT_BACKEND)), ...backendSelectors } },
            runs,
        }))
    ),
    ...LABEL_REMOVAL_EXPECTATIONS,
    ...(
        [
            {
                name: 'passing shard',
                tests: 'success',
                gate: 'success',
                quarantine: 'true',
                rerun: 'success',
                nonTestFailure: 'false',
                reruns: false,
                verdictFails: false,
            },
            {
                name: 'masked failure the rerun clears',
                tests: 'failure',
                gate: 'success',
                quarantine: 'true',
                rerun: 'success',
                nonTestFailure: 'false',
                reruns: true,
                verdictFails: false,
            },
            {
                name: 'masked failure the rerun does not clear',
                tests: 'failure',
                gate: 'success',
                quarantine: 'true',
                rerun: 'failure',
                nonTestFailure: 'false',
                reruns: true,
                verdictFails: true,
            },
            {
                name: 'failure the gate does not clear',
                tests: 'failure',
                gate: 'failure',
                quarantine: 'true',
                rerun: 'success',
                nonTestFailure: 'false',
                reruns: false,
                verdictFails: true,
            },
            {
                name: 'failure with quarantine off',
                tests: 'failure',
                gate: 'success',
                quarantine: 'false',
                rerun: 'success',
                nonTestFailure: 'false',
                reruns: false,
                verdictFails: true,
            },
            // The other leg collected nothing or crashed, so neither the gate nor the rerun sees a failed test there.
            {
                name: 'masked failure the rerun clears beside a non-test failure',
                tests: 'failure',
                gate: 'success',
                quarantine: 'true',
                rerun: 'success',
                nonTestFailure: 'true',
                reruns: true,
                verdictFails: true,
            },
        ] as const
    ).flatMap(({ name, tests, gate, quarantine, rerun, nonTestFailure, reruns, verdictFails }) =>
        [
            { step: 'quarantine_rerun', runs: reruns },
            { step: 'test_verdict', runs: verdictFails },
        ].map(({ step, runs }) => ({
            file: DEPOT_BACKEND,
            job: 'turbo-tests',
            step,
            scenario: {
                name: `merge queue, ${name}`,
                github: mergeQueue(),
                vars: { TRUNK_UPLOAD_ENABLED: 'true', TRUNK_QUARANTINE_ENABLED: quarantine },
                steps: {
                    ...allFiltersChanged(workflow(DEPOT_BACKEND)),
                    ...backendSelectors,
                    'turbo-tests': {
                        'run-product-tests': { outcome: tests, outputs: { non_test_failure: nonTestFailure } },
                        quarantine_gate: { outcome: gate },
                        quarantine_rerun: { outcome: rerun },
                    },
                },
            },
            runs,
        }))
    ),
    frontend(
        { name: 'ready PR, vs-base reports built beside the size check', github: pullRequest() },
        { job: 'frontend-base-reports', step: 'base-reports-build', runs: true }
    ),
    frontend(
        { name: 'ready PR, vs-base sections posted after both builds', github: pullRequest() },
        { job: 'frontend-size-report', step: 'layer-graph', runs: true }
    ),
    ...['deploy-ingestion', 'deploy-self-driving'].flatMap((step) =>
        [
            { name: 'no worker changes', vars: { CD_DEPLOY_ENABLED: 'true' }, runs: false },
            { name: 'no worker changes, public images paused', vars: PUBLIC_IMAGES_PAUSED, runs: true },
        ].map(({ name, vars, runs }) => ({
            file: 'container-images-cd.yml',
            job: 'posthog_build',
            step,
            scenario: { name, github: push(), vars, steps: noWorkerChanges },
            runs,
        }))
    ),
    ...['dispatch-releases'].flatMap((step) =>
        [
            { name: 'a commit to release', releaseSha: 'a'.repeat(40), runs: true },
            { name: 'no commit to release', releaseSha: '', runs: false },
        ].map(({ name, releaseSha, runs }) => ({
            file: 'container-images-cd.yml',
            job: 'paused_release_fanout',
            step,
            scenario: {
                name,
                github: push(),
                vars: PUBLIC_IMAGES_PAUSED,
                steps: { paused_release_fanout: { 'branch-head': { outputs: { 'release-sha': releaseSha } } } },
            },
            runs,
        }))
    ),
    ...[
        { file: 'container-images-cd.yml', job: 'posthog_build' },
        { file: 'cd-llm-analytics-image.yml', job: 'posthog_llm_analytics_build' },
        { file: 'cd-aeo-image.yml', job: 'posthog_aeo_build' },
    ].flatMap(({ file, job }) =>
        [
            { name: 'master push', github: push(), runs: false },
            { name: 'plain dispatch', github: dispatchExpecting(''), runs: false },
            {
                name: 'dispatch at the expected commit',
                github: dispatchExpecting(String(workflowDispatch().sha)),
                runs: false,
            },
            { name: 'dispatch resolved to a newer commit', github: dispatchExpecting('f'.repeat(40)), runs: true },
        ].map(({ name, github, runs }) => ({
            file,
            job,
            step: 'expected-sha',
            scenario: { name, github, vars: PUBLIC_IMAGES_PAUSED },
            runs,
        }))
    ),
    ...[
        { name: 'master push', github: push(), runs: true },
        { name: 'break-glass dispatch', github: dispatchExpecting(''), runs: false },
        {
            name: 'paused-release fan-out dispatch',
            github: dispatchExpecting(String(workflowDispatch().sha)),
            runs: true,
        },
    ].map(({ name, github, runs }) => ({
        file: 'container-images-cd.yml',
        job: 'posthog_build',
        step: 'verify-boot',
        scenario: { name, github, vars: PUBLIC_IMAGES_PAUSED },
        runs,
    })),
]

const namedJobs = (file: string): Set<string> =>
    new Set(
        EXPECTATIONS.filter((expectation) => expectation.file === file).flatMap((expectation) => [
            ...(expectation.runs ?? []),
            ...(expectation.skipped ?? []),
            ...Object.keys(expectation.results ?? {}),
        ])
    )

describe('CI workflow run plans', () => {
    it.each([
        ['ready PR', pullRequest(), false, '["frontend/src/example.stories.tsx"]', true],
        ['fork PR', pullRequest({ fork: true }), false, '["frontend/src/example.stories.tsx"]', true],
        ['empty selection', pullRequest(), false, '[]', true],
        ['forced full PR', pullRequest({ labels: ['run-ci-frontend'] }), false, '[]', true],
        ['merge queue', mergeQueue(), false, '[]', false],
        ['master push', push(), false, '[]', false],
        ['nightly', schedule(), false, '[]', false],
        ['cancelled PR', pullRequest(), true, '["frontend/src/example.stories.tsx"]', false],
    ] as const)('Storybook changed-story verification (%s)', (name, github, cancelled, affected, blocking) => {
        const file = workflow('ci-storybook.yml')
        const plan = planWorkflow(file, {
            name,
            github,
            cancelled,
            steps: {
                ...allFiltersChanged(file),
                changes: {
                    ...allFiltersChanged(file).changes,
                    filter: { outputs: { frontend: 'true', frontend_count: '2', frontend_generated_count: '0' } },
                    exclude: { outputs: { outside_node_product_workspaces: 'true' } },
                },
                'select-stories': {
                    classify: {
                        outputs: {
                            affected_files_json: affected,
                            mode: 'selective',
                            should_run: 'true',
                            matrix: '{"include":[{"browser":"chromium","shard":1,"shard_count":1}]}',
                        },
                    },
                },
            },
        })
        expect(plan.errors).toEqual([])
        expect(runningJobs(plan).includes('flake-verification')).toBe(blocking)
        expect(file.jobs['flake-verification']?.needs).not.toContain('select-stories')
        expect(file.jobs.visual_regression_tests?.needs).toContain('flake-verification')
    })

    it.each([
        ['MCP-only PR', pullRequest(), 'true', 'false', 'false', '2', 2, 'success', false, true],
        ['MCP-only fork PR', pullRequest({ fork: true }), 'true', 'false', 'false', '2', 2, 'success', false, true],
        ['Rust CLI change', pullRequest(), 'true', 'true', 'false', '2', 2, 'success', true, true],
        ['Rust-only PR', pullRequest(), 'false', 'true', 'false', '2', 2, 'success', true, false],
        ['Rust-only fork PR', pullRequest({ fork: true }), 'false', 'true', 'false', '2', 2, 'success', true, false],
        ['missing filter output', pullRequest(), 'false', '', '', '', 2, 'success', true, true],
        ['missing unmatched output', pullRequest(), 'false', 'false', '', '2', 2, 'success', true, true],
        ['newline input with rename', pullRequest(), 'false', 'false', 'true', '3', 3, 'success', true, true],
        ['newline rename source', pullRequest(), 'false', 'false', 'true', '2', 2, 'success', true, true],
        ['newline rename destination', pullRequest(), 'false', 'false', 'true', '2', 2, 'success', true, true],
        ['incomplete file list', pullRequest(), 'false', 'false', 'false', '1', 2, 'success', true, true],
        ['API file cap', pullRequest(), 'false', 'false', 'false', '3000', 3000, 'success', true, true],
        ['failed detector', pullRequest(), 'false', '', '', '', 2, 'failure', true, true],
        ['merge queue', mergeQueue(), 'true', 'true', 'false', '2', 2, 'success', false, false],
    ] as const)(
        'CLI checks retain coverage (%s)',
        (name, github, apiBundle, rust, unmatched, count, changedFiles, outcome, runs, bundleRuns) => {
            const event = github.event as Record<string, JsonValue>
            const plan = planWorkflow(workflow('ci-cli.yml'), {
                name,
                github: {
                    ...github,
                    event: {
                        ...event,
                        pull_request: { ...(event.pull_request as object), changed_files: changedFiles },
                    },
                },
                steps: {
                    changes: {
                        filter: {
                            outcome,
                            outputs: { rust, api_bundle: apiBundle, unmatched_paths: unmatched, all_count: count },
                        },
                    },
                },
            })
            expect(plan.errors).toEqual([])
            for (const job of ['tests', 'clippy', 'format']) {
                expect(runningJobs(plan).includes(job)).toBe(runs)
            }
            expect(runningJobs(plan).includes('api-cli-release-bundle')).toBe(bundleRuns)
        }
    )

    it.each([
        ['success', 'true', 'success', 0],
        ['success', 'true', 'skipped', 1],
        ['success', 'true', 'failure', 1],
        ['success', 'true', 'cancelled', 1],
        ['success', 'false', 'skipped', 0],
        ['success', '', 'skipped', 1],
        ['success', '', 'success', 1],
        ['success', 'unknown', 'success', 1],
        ['failure', 'false', 'skipped', 1],
        ['cancelled', '', 'skipped', 1],
        ['skipped', '', 'skipped', 0],
    ])('OAuth proxy gate handles detector=%s output=%s build=%s', (detector, changed, build, exitCode) => {
        const script = evaluateValue(
            workflow('ci-oauth-proxy.yml').jobs.oauth_proxy_tests?.steps?.[0]?.run,
            {
                needs: {
                    changes: { result: detector, outputs: { 'oauth-proxy': changed } },
                    'build-and-test': { result: build },
                },
            },
            planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        )
        const gate = spawnSync('bash', ['-eu', '-c', String(script)], { encoding: 'utf8' })
        expect(gate.error).toBeUndefined()
        expect(gate.status, gate.stderr || gate.stdout).toBe(exitCode)
    })

    it.each([
        ['unrelated master push', push(), 'false', false],
        ['changed master push', push(), 'true', true],
        ['missing filter output', push(), '', true],
        ['unrelated PR', pullRequest(), 'false', false],
        ['changed fork PR', pullRequest({ fork: true }), 'true', true],
        ['unrelated merge queue', mergeQueue(), 'false', false],
    ])('OAuth proxy build follows the input filter (%s)', (name, github, changed, runs) => {
        const plan = planWorkflow(workflow('ci-oauth-proxy.yml'), {
            name,
            github,
            steps: { changes: { filter: { outputs: { 'oauth-proxy': changed } } } },
        })
        expect(plan.errors).toEqual([])
        expect(plan.jobs.changes?.steps.find((step) => step.id === 'filter')?.runs).toBe(true)
        expect(plan.jobs['build-and-test']?.result).toBe(runs ? 'success' : 'skipped')
        expect(plan.jobs.oauth_proxy_tests?.result).toBe('success')
    })

    it.each(['', '0000000000000000000000000000000000000000'])(
        'OAuth proxy runs the full build without a push base (%s)',
        (before) => {
            const github = push()
            const plan = planWorkflow(workflow('ci-oauth-proxy.yml'), {
                name: 'missing push base',
                github: { ...github, event: { ...(github.event as object), before } },
            })
            expect(plan.errors).toEqual([])
            expect(plan.jobs.changes?.steps.find((step) => step.id === 'filter')?.runs).toBe(false)
            expect(plan.jobs['build-and-test']?.result).toBe('success')
            expect(plan.jobs.oauth_proxy_tests?.result).toBe('success')
        }
    )

    it.each([
        ['unrelated PR', pullRequest(), 'false', '2', 2, false],
        ['unrelated fork PR', pullRequest({ fork: true }), 'false', '2', 2, false],
        ['Markdown inputs changed', pullRequest(), 'true', '2', 2, true],
        ['missing filter output', pullRequest(), '', '', 2, true],
        ['missing file count', pullRequest(), 'false', '', 2, true],
        ['missing event count', pullRequest(), 'false', '0', null, true],
        ['incomplete list', pullRequest(), 'false', '2', 3, true],
        ['rename expands the list', pullRequest(), 'false', '3', 2, true],
        ['API file cap', pullRequest(), 'false', '3000', 3000, true],
        ['API truncated list', pullRequest(), 'false', '3000', 3001, true],
        ['merge queue', mergeQueue(), 'false', '2', 2, true],
        ['master push', push(), 'false', '2', 2, true],
        ['manual run', workflowDispatch(), 'false', '2', 2, true],
    ])('frontend Markdown lint keeps full coverage (%s)', (name, github, markdown, count, changedFiles, runs) => {
        const wf = workflow('ci-frontend.yml')
        const event = github.event as Record<string, JsonValue>
        const scenarioGithub = {
            ...github,
            event: { ...event, pull_request: { ...(event.pull_request as object), changed_files: changedFiles } },
        }
        const plan = planWorkflow(wf, {
            name,
            github: scenarioGithub,
            steps: {
                ...allFiltersChanged(wf),
                changes: { filter: { outputs: { frontend: 'true', markdown, all_files_count: count } } },
            },
        })
        expect(plan.errors).toEqual([])
        const steps = plan.jobs['frontend-format']?.steps ?? []
        expect(steps.find((step) => step.name === 'Lint markdown files')?.runs).toBe(runs)
        expect(steps.find((step) => step.name === 'Check markdown formatting with oxfmt')?.runs).toBe(true)
    })

    it.each([
        ['ready PR', pullRequest(), true, true],
        ['merge queue', mergeQueue(), true, false],
        ['master push', push(), true, false],
        ['hourly schedule', schedule(), false, false],
    ])('frontend size comparison runs only when consumed (%s)', (name, github, headBuild, baseBuild) => {
        const wf = workflow('ci-frontend.yml')
        const plan = planWorkflow(wf, {
            name,
            github,
            steps: { ...allFiltersChanged(wf), ...frontendSelectors },
        })
        expect(plan.errors).toEqual([])
        const steps = plan.jobs['frontend-bundle-size']?.steps ?? []
        // The base build and the vs-base sections live in their own jobs now, so the required
        // check neither waits on them nor reads their artifact.
        expect(plan.jobs['frontend-base-reports']?.result).toBe(baseBuild ? 'success' : 'skipped')
        expect(plan.jobs['frontend-size-report']?.result).toBe(baseBuild ? 'success' : 'skipped')
        expect(
            plan.jobs['frontend-base-reports']?.steps.find(
                (step) => step.name === 'Build base branch for size comparison'
            )?.runs ?? false
        ).toBe(baseBuild)
        for (const step of [
            'Build frontend (bundle-size + eager-graph report)',
            'Measure PR dist size',
            'Check toolbar bundle stays under the CloudFront gzip limit',
            'Check toolbar graph stays inside its module boundary',
            'Check toolbar for CSP eval violations',
            'Calculate dist folder size',
        ]) {
            expect(steps.find((candidate) => candidate.name === step)?.runs ?? false, step).toBe(headBuild)
        }
        expect(
            steps.find((step) => step.name === 'Check eager graph budgets and forbidden imports')?.runs ?? false
        ).toBe(headBuild && github.event_name === 'pull_request')
        expect(
            plan.jobs['frontend-size-report']?.steps.find((step) => step.name === 'Post CI report — bundle size')
                ?.runs ?? false
        ).toBe(baseBuild)
        expect(plan.jobs.frontend_tests?.result).toBe('success')
    })

    it.each([
        ['master push', push(), false, true, false],
        ['ready PR', pullRequest(), true, true, false],
        ['fork PR', pullRequest({ fork: true }), true, true, false],
        ['merge group', { ...push(), event_name: 'merge_group' }, false, false, false],
        ['cancelled master push', push(), false, false, true],
    ] as const)(
        'Desktop checks keep coverage without an empty detector (%s)',
        (name, github, changes, checkRuns, cancelled) => {
            for (const check of ['typecheck', 'quality']) {
                const wf = workflow(`desktop-${check}.yml`)
                const plan = planWorkflow(wf, { name, github, cancelled, steps: allFiltersChanged(wf) })
                expect(plan.errors).toEqual([])
                expect(plan.jobs.changes?.result === 'success', check).toBe(changes)
                expect(plan.jobs[check]?.result === 'success', check).toBe(checkRuns)
                expect(plan.jobs[`desktop-${check}-pass`]?.result === 'success', check).toBe(!cancelled)
            }
        }
    )

    it.each(['build', 'quality', 'typecheck', 'test'])('Desktop %s shares the fallback detector filters', (name) => {
        const filters = (file: string): Record<string, string[]> =>
            load(
                String(workflow(file).jobs.changes?.steps?.find((step) => step.id === 'filter')?.with?.filters)
            ) as Record<string, string[]>
        const shared = filters('desktop-ci.yml')
        const fallback = filters(`desktop-${name}.yml`)
        expect(shared[name === 'quality' ? 'quality_code' : 'code']).toEqual(fallback.code)
        expect(shared.agent).toEqual(fallback.agent)
        expect(shared[name]).toEqual(fallback.workflow)
        if (name === 'test') {
            expect(shared.packages).toEqual(fallback.packages)
        }
    })

    it.each(['success', 'failure', 'cancelled', 'skipped'] as const)(
        'Desktop callers pass shared decisions only after a successful detector (%s)',
        (result) => {
            const functions = planFunctions({
                dependenciesSucceeded: result === 'success' || result === 'skipped',
                dependenciesFailed: result === 'failure',
                cancelled: false,
            })
            for (const selected of ['true', 'false']) {
                const needs = {
                    changes: {
                        result,
                        outputs: Object.fromEntries(
                            ['build', 'quality', 'typecheck', 'test', 'test_e2e'].map((name) => [name, selected])
                        ),
                    },
                }
                for (const name of ['build', 'quality', 'typecheck', 'test']) {
                    const caller = workflow('desktop-ci.yml').jobs[name] as { with: Record<string, string> }
                    for (const input of Object.values(caller.with)) {
                        expect(evaluateValue(input, { needs }, functions)).toBe(result === 'success' ? selected : '')
                    }
                }
            }
        }
    )

    it.each([
        {
            name: 'mobile PR',
            github: pullRequest(),
            mobile: true,
            apiTypes: false,
            checks: 'full',
            install: true,
            appToken: true,
        },
        {
            name: 'fork PR',
            github: pullRequest({ fork: true }),
            mobile: true,
            apiTypes: false,
            checks: 'full',
            install: true,
            appToken: false,
        },
        {
            name: 'Dependabot PR',
            github: { ...pullRequest(), actor: 'dependabot[bot]' },
            mobile: true,
            apiTypes: false,
            checks: 'full',
            install: true,
            appToken: false,
        },
        {
            name: 'API types only',
            github: pullRequest(),
            mobile: false,
            apiTypes: true,
            checks: 'typecheck',
            install: true,
            appToken: true,
        },
        {
            name: 'mobile and API types',
            github: pullRequest(),
            mobile: true,
            apiTypes: true,
            checks: 'full',
            install: true,
            appToken: true,
        },
        {
            name: 'unrelated PR',
            github: pullRequest(),
            mobile: false,
            apiTypes: false,
            checks: 'none',
            install: false,
            appToken: true,
        },
        {
            name: 'master cache warmer',
            github: { ...push(), workflow: workflow('mobile-ci.yml').name! },
            mobile: true,
            apiTypes: false,
            checks: 'none',
            install: true,
            appToken: false,
        },
        {
            name: 'release checks',
            github: { ...push(), workflow: 'Mobile Release' },
            mobile: true,
            apiTypes: false,
            checks: 'full',
            install: true,
            appToken: false,
        },
    ])('mobile CI on $name', ({ name, github, mobile, apiTypes, checks, install, appToken }) => {
        const plan = planWorkflow(workflow('mobile-ci.yml'), {
            name,
            github,
            steps: { changes: { filter: pathsFilter({ mobile, api_types: apiTypes }) } },
        })
        const validationSteps = [
            'Typecheck',
            'Lint',
            'Test',
            'Fetch release validation base',
            'Validate release requests',
            'Test release policy',
        ]
        expect(plan.errors).toEqual([])
        expect(plan.jobs.changes?.steps.find((step) => step.id === 'app-token')?.runs).toBe(appToken)
        expect(plan.jobs.check?.steps.find((step) => step.name === 'Install dependencies')?.runs ?? false).toBe(install)
        expect(
            plan.jobs.check?.steps
                .filter((step) => step.runs && validationSteps.includes(step.name ?? ''))
                .map((step) => step.name)
        ).toEqual(checks === 'full' ? validationSteps : checks === 'typecheck' ? ['Typecheck'] : [])
    })

    it.each([
        ['both skipped', 'skipped', 'skipped', 'full', false],
        ['core only', 'success', 'skipped', 'full', true],
        ['products only', 'skipped', 'success', 'full', true],
        ['failed core shards', 'failure', 'skipped', 'full', true],
        ['failed product shards', 'skipped', 'failure', 'full', true],
        ['selected tests', 'success', 'success', 'selected', false],
    ])('backend coverage reporting with %s', (_name, django, products, mode, runs) => {
        expect(
            evaluateCondition(
                workflow(DEPOT_BACKEND).jobs['backend-coverage-report']!.if,
                {
                    github: pullRequest(),
                    needs: {
                        django: { result: django },
                        'turbo-tests': { result: products },
                        django_tests: { result: 'success' },
                        'turbo-discover': { outputs: { mode } },
                    },
                },
                planFunctions({
                    dependenciesSucceeded: django === 'success' && products === 'success',
                    dependenciesFailed: django === 'failure' || products === 'failure',
                    cancelled: false,
                })
            )
        ).toBe(runs)
    })

    it.each([
        {
            name: 'frontend-only ready PR',
            backend: 'false',
            django: 'skipped',
            products: 'skipped',
            gate: 'success',
            runs: true,
        },
        {
            name: 'backend changes',
            backend: 'true',
            django: 'skipped',
            products: 'skipped',
            gate: 'success',
            runs: false,
        },
        {
            name: 'core matrix ran',
            backend: 'false',
            django: 'success',
            products: 'skipped',
            gate: 'success',
            runs: false,
        },
        {
            name: 'product matrix ran',
            backend: 'false',
            django: 'skipped',
            products: 'success',
            gate: 'success',
            runs: false,
        },
        {
            name: 'upstream failure',
            backend: 'false',
            django: 'skipped',
            products: 'skipped',
            gate: 'failure',
            runs: false,
        },
        {
            name: 'unknown change result',
            backend: '',
            django: 'skipped',
            products: 'skipped',
            gate: 'success',
            runs: false,
        },
    ])('stale backend coverage cleanup on $name', ({ backend, django, products, gate, runs }) => {
        const step = workflow(DEPOT_BACKEND).jobs['calculate-running-time']!.steps!.find(
            (step) => step.id === 'coverage-cleanup'
        )!
        expect(
            evaluateCondition(
                step.if,
                {
                    github: pullRequest(),
                    needs: {
                        changes: { outputs: { backend } },
                        django: { result: django },
                        'turbo-tests': { result: products },
                        django_tests: { result: gate },
                    },
                },
                planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
            )
        ).toBe(runs)
    })

    it.each([
        { name: 'ready PR', github: pullRequest(), cancelled: false, runs: true },
        { name: 'draft PR', github: pullRequest({ draft: true }), cancelled: false, runs: false },
        {
            name: 'draft PR labeled no-ci',
            github: pullRequest({ draft: true, labels: ['no-ci'] }),
            cancelled: false,
            runs: false,
        },
        { name: 'fork PR', github: pullRequest({ fork: true }), cancelled: false, runs: false },
        { name: 'cancelled PR', github: pullRequest(), cancelled: true, runs: false },
        { name: 'master push', github: push(), cancelled: false, runs: false },
    ])('stale backend coverage cleanup policy on $name', ({ name, github, cancelled, runs }) => {
        const plan = planWorkflow(workflow(DEPOT_BACKEND), {
            name,
            github,
            cancelled,
            steps: {
                ...allFiltersChanged(workflow(DEPOT_BACKEND)),
                ...backendSelectors,
                ...frontendOnlyFilters,
                'calculate-running-time': { 'coverage-cleanup': { outputs: { needed: 'true' } } },
            },
        })
        expect(plan.errors).toEqual([])
        expect(
            plan.jobs['calculate-running-time']?.steps.find((step) => step.id === 'coverage-cleanup')?.runs ?? false
        ).toBe(runs)
        const cleanup = plan.jobs['calculate-running-time']?.steps.find(
            (step) => step.name === 'Clear stale backend coverage and test time warnings'
        )
        expect(cleanup?.runs ?? false).toBe(runs)
    })

    describe.each([
        { name: 'API-only typecheck', output: 'api_types', job: 'check' },
        { name: 'replay bundle verification', output: 'replay_bundle', job: 'replay_bundle' },
    ])('mobile gate for $name', ({ output, job }) => {
        it.each([
            { result: 'success', exitCode: 0 },
            { result: 'failure', exitCode: 1 },
            { result: 'cancelled', exitCode: 1 },
        ])('reports $result', ({ result, exitCode }) => {
            const script = evaluateValue(
                workflow('mobile-ci.yml').jobs.mobile_checks?.steps?.[0]?.run,
                {
                    needs: {
                        changes: {
                            result: 'success',
                            outputs: { mobile: 'false', api_types: 'false', replay_bundle: 'false', [output]: 'true' },
                        },
                        check: { result: 'skipped' },
                        replay_bundle: { result: 'skipped' },
                        [job]: { result },
                    },
                },
                planFunctions({
                    dependenciesSucceeded: result === 'success',
                    dependenciesFailed: result === 'failure',
                    cancelled: false,
                })
            )
            const gate = spawnSync('bash', ['-eu', '-c', String(script)], { encoding: 'utf8' })
            expect(gate.error).toBeUndefined()
            expect(gate.status, gate.stderr || gate.stdout).toBe(exitCode)
        })
    })

    it.each([
        { name: 'canonical PR', github: pullRequest(), runs: true },
        { name: 'mirror PR', github: mirrorPullRequest(), runs: false },
        { name: 'fork PR', github: pullRequest({ fork: true }), runs: false },
    ])('bot comment resolver on $name runs=$runs', ({ name, github, runs }) => {
        const plan = planWorkflow(workflow('pr-resolve-outdated-bot-comments.yml'), { name, github })
        expect(runningJobs(plan).includes('resolve-outdated')).toBe(runs)
    })

    it.each(pathsFilterJobs)('$file $job can read changed files without the App token', ({ file, job }) => {
        const wf = workflow(file)
        const definition = wf.jobs[job]!
        const tokens = definition
            .steps!.map((step) => step.with?.token ?? step.with?.['github-token'] ?? step.env?.GH_TOKEN)
            .filter((token) => String(token).includes('steps.app-token.outputs.token'))
        expect(tokens.length).toBeGreaterThan(0)
        for (const token of tokens) {
            expect(
                evaluateValue(
                    token,
                    { github: mirrorPullRequest(), steps: { 'app-token': { outputs: { token: '' } } } },
                    planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
                )
            ).toBe('stub-token')
        }
    })

    it.each([
        ['new bump', workflowDispatch(), 'bump', 'success', 'pass', true, false],
        ['missing image', workflowDispatch(), 'bump', 'failure', 'pass', false, false],
        ['failed gateway', workflowDispatch(), 'bump', 'success', 'broken', false, false],
        ['nightly with open PR', schedule(), 'current', 'success', 'pass', false, true],
    ] as const)('sandbox agent release: %s', (name, github, action, imageOutcome, result, enqueue, nightly) => {
        const plan = planWorkflow(workflow('update-sandbox-agent-version.yml'), {
            name,
            github,
            steps: {
                'update-sandbox-agent-version': {
                    state: { outputs: { action } },
                    smoke: { outputs: { conclusion: 'success' } },
                    image: { outcome: imageOutcome },
                    'gateway-smoke': { outputs: { result } },
                    'Stop when the gateway smoke did not pass': { outcome: 'failure' },
                    'nightly-smoke': { outputs: { result: 'pass' } },
                },
            },
        })
        expect(plan.errors).toEqual([])
        const steps = plan.jobs['update-sandbox-agent-version']?.steps ?? []
        expect(steps.find((step) => step.id === 'commit')?.runs).toBe(action === 'bump')
        expect(steps.find((step) => step.id === 'enqueue')?.runs).toBe(enqueue)
        expect(steps.find((step) => step.id === 'nightly-smoke')?.runs).toBe(nightly)
    })

    it('Phrocs executes tests even when setup-go restores a warm build cache', () => {
        const testStep = workflow('ci-phrocs.yml').jobs.test?.steps?.find((step) => step.name === 'Run tests')
        expect(testStep?.run).toMatch(/\bgo test\s+-count=1\b/)
    })

    it('Backend CI runs once every hour', () => {
        const crons = (file: string): string[] =>
            ((loadWorkflow(path.join(REPO_ROOT, file)).on as { schedule?: { cron: string }[] }).schedule ?? []).map(
                (entry) => entry.cron
            )

        expect(crons('.depot/workflows/ci-backend.yml')).toEqual([
            '23 */3 * * *',
            '23 1,2,4,5,7,8,10,11,13,14,16,17,19,20,22,23 * * *',
        ])
    })

    it.each(['refs/heads/master', ''])('the hourly Depot run keeps master coverage with ref %j', (ref) => {
        const depot = workflow(DEPOT_BACKEND)
        const plan = planWorkflow(depot, {
            name: 'hourly schedule',
            github: { ...schedule(), ref },
            steps: {
                ...allFiltersChanged(depot),
                ...backendSelectors,
            },
        })
        expect(plan.errors).toEqual([])
        const running = new Set(runningJobs(plan))
        const perCommit = ['repo-checks', 'sdk-major-guard', 'check-migrations', 'check-openapi-types']
        expect({
            didNotRun: ['changes', 'turbo-tests', 'django', 'django_tests', 'report-test-timings'].filter(
                (id) => !running.has(id)
            ),
            didNotSkip: perCommit.filter((id) => plan.jobs[id]?.result !== 'skipped'),
            filterRuns: plan.jobs.changes?.steps.find((step) => step.id === 'filter')?.runs,
            productTimings: plan.jobs['turbo-tests']?.steps.find((step) => step.name === 'Upload timing data')?.runs,
        }).toEqual({ didNotRun: [], didNotSkip: [], filterRuns: false, productTimings: true })
    })

    const fullDjangoLegs = ['Core', 'Core poe', 'Temporal', 'compat', 'json-targets']
    it.each([
        ['3-hourly schedule', { ...schedule(), event: { schedule: '23 */3 * * *' } }, fullDjangoLegs, 1],
        [
            'off-hour schedule',
            { ...schedule(), event: { schedule: '23 1,2,4,5,7,8,10,11,13,14,16,17,19,20,22,23 * * *' } },
            ['Core'],
            0,
        ],
        ['schedule without a cron string', { ...schedule(), event: {} }, fullDjangoLegs, 1],
        ['manual dispatch', workflowDispatch(), fullDjangoLegs, 1],
        ['merge queue', mergeQueue(), ['Core', 'Temporal', 'compat', 'json-targets'], 1],
    ] as const)('the core-only scheduled scope on %s', (_name, github, djangoLegs, productJobs) => {
        const depot = workflow(DEPOT_BACKEND)
        const functions = planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        const context = {
            github,
            needs: {
                changes: { outputs: { legacy: 'true' } },
                get_clickhouse_versions: {
                    outputs: {
                        oldest_supported_image: 'clickhouse/clickhouse-server:old',
                        compat_matrix: '[{"clickhouse-server-image":"clickhouse/clickhouse-server:compat"}]',
                    },
                },
                'turbo-discover': { outputs: { mode: 'full', run_legacy: 'true', matrix: '[{"group":"a"}]' } },
            },
        }
        const buildInclude = (job: string): Record<string, JsonValue>[] => {
            const step = depot.jobs[job]?.steps?.find((candidate) => candidate.id === 'build')
            const env = Object.fromEntries(
                Object.entries({ CORE_ONLY_RUN: depot.env?.CORE_ONLY_RUN, ...step?.env }).map(([name, value]) => [
                    name,
                    evaluateTemplate(value, context, functions),
                ])
            )
            const dir = mkdtempSync(path.join(tmpdir(), 'matrix-'))
            try {
                const output = path.join(dir, 'output')
                const result = spawnSync(
                    'bash',
                    ['--noprofile', '--norc', '-eo', 'pipefail', '-c', String(step?.run)],
                    {
                        env: { PATH: process.env.PATH, ...env, GITHUB_OUTPUT: output },
                        encoding: 'utf8',
                    }
                )
                expect(result.status, result.stderr || result.stdout).toBe(0)
                return JSON.parse(/^include=(.*)$/m.exec(readFileSync(output, 'utf8'))![1]!)
            } finally {
                rmSync(dir, { recursive: true, force: true })
            }
        }
        const legName = (entry: Record<string, JsonValue>): string =>
            entry.compat
                ? 'compat'
                : entry['json-targets']
                  ? 'json-targets'
                  : `${entry.segment}${entry['person-on-events'] ? ' poe' : ''}`
        expect({
            djangoLegs: [...new Set(buildInclude('build_django_matrix').map(legName))],
            productJobs: buildInclude('build-product-test-matrix').length,
        }).toEqual({ djangoLegs, productJobs })
    })

    it.each([
        ['ready PR', pullRequest(), false],
        ['merge queue', mergeQueue(), false],
        ['hourly schedule', schedule(), true],
        ['manual dispatch', workflowDispatch(), true],
    ] as const)('the persons-on-events legacy-mode leg on %s', (_name, github, runs) => {
        const depot = workflow(DEPOT_BACKEND)
        const step = depot.jobs.build_django_matrix?.steps?.find((step) => step.id === 'build')
        const functions = planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        expect(evaluateValue(step?.env?.RUN_LEGACY_MODE_LEG, { github }, functions)).toBe(runs)
    })

    function runProductTestStep(
        matrix: JsonValue,
        stubs: Record<string, string>
    ): { status: number | null; log: string; outputs: string; turboArgv: string[] } {
        const depot = workflow(DEPOT_BACKEND)
        const runTests = depot.jobs['turbo-tests']!.steps!.find((step) => step.id === 'run-product-tests')!
        const functions = planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        const context = {
            github: mergeQueue(),
            matrix,
            env: { IS_MASTER: 'false' },
            needs: {
                changes: { outputs: { tasks_temporal: 'false' } },
                'detect-snapshot-mode': { outputs: { mode: 'normal' } },
            },
            secrets: {},
        }
        const env = Object.fromEntries(
            Object.entries(runTests.env ?? {}).map(([name, value]) => [
                name,
                evaluateTemplate(value, context, functions),
            ])
        )
        const dir = mkdtempSync(path.join(tmpdir(), 'product-legs-'))
        try {
            const bin = path.join(dir, 'bin')
            mkdirSync(bin)
            // Drops the options and the duration of coreutils timeout, so that the step runs on a host without it.
            const scripts = { timeout: 'while [ "${1#-}" != "$1" ]; do shift; done\nshift\nexec "$@"', ...stubs }
            for (const [name, script] of Object.entries(scripts)) {
                writeFileSync(path.join(bin, name), `#!/bin/sh\n${script}\n`, { mode: 0o755 })
            }
            const output = path.join(dir, 'output')
            const turboArgv = path.join(dir, 'turbo-argv')
            const result = spawnSync('bash', ['--noprofile', '--norc', '-c', String(runTests.run)], {
                cwd: dir,
                env: {
                    PATH: `${bin}:${process.env.PATH}`,
                    ...env,
                    TEST_RUN_TIMEOUT: String(depot.env?.TEST_RUN_TIMEOUT),
                    GITHUB_OUTPUT: output,
                    TURBO_ARGV: turboArgv,
                },
                encoding: 'utf8',
            })
            const read = (file: string): string => (existsSync(file) ? readFileSync(file, 'utf8') : '')
            return {
                status: result.status,
                log: result.stderr || result.stdout,
                outputs: read(output),
                turboArgv: read(turboArgv).trim().split('\n').filter(Boolean),
            }
        } finally {
            rmSync(dir, { recursive: true, force: true })
        }
    }

    // A branch that has not merged master checks out a turbo-discover.js older than the pytest legs.
    it.each<[string, JsonValue]>([
        [
            'flat matrix entry',
            { group: 'a', filters: '--filter=@posthog/products-a', pytest_args: '-- --splits 2 --group 1' },
        ],
        [
            'legs without argv',
            { group: 'a', legs: [{ filters: '--filter=@posthog/products-a', pytest_args: '-- --splits 2 --group 1' }] },
        ],
    ])('product tests run a %s through turbo', (_name, matrix) => {
        const installTurbo = workflow(DEPOT_BACKEND).jobs['turbo-tests']!.steps!.find(
            (step) => step.name === 'Install turbo'
        )
        const functions = planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        const run = runProductTestStep(matrix, {
            turbo: 'printf "%s\\n" "$@" > "$TURBO_ARGV"',
            pytest: 'exit 99',
        })
        expect(run.status, run.log).toBe(0)
        expect({
            installsTurbo: evaluateCondition(installTurbo?.if, { matrix }, functions),
            turboArgv: run.turboArgv,
        }).toEqual({
            installsTurbo: true,
            turboArgv: [
                'run',
                'backend:test',
                '--filter=@posthog/products-a',
                '--concurrency=1',
                '--output-logs=full',
                '--force',
                '--log-order=stream',
                '--',
                '--splits',
                '2',
                '--group',
                '1',
            ],
        })
    })

    // turbo stops at the first failed package, so a failed turbo leg can hide packages that never ran.
    it.each([
        ['tests failed', 1, 1, true],
        ['interrupted', 2, 2, true],
        ['collected nothing', 5, 0, false],
    ] as const)('a product leg run through turbo that exits %s', (_name, exitCode, status, nonTest) => {
        const run = runProductTestStep(
            { group: 'a', legs: [{ filters: '--filter=@posthog/products-a', pytest_args: '' }] },
            { turbo: `exit ${exitCode}` }
        )
        expect({ status: run.status, nonTestFailure: run.outputs.includes('non_test_failure=true') }).toEqual({
            status,
            nonTestFailure: nonTest,
        })
    })

    // The quarantine rerun clears the failed tests a report lists, so only a run that pytest finished may reach it.
    it.each([
        ['tests failed', 1, false],
        ['interrupted', 2, true],
    ] as const)('a product leg whose pytest exits with a failed test in its report, %s', (_name, exitCode, nonTest) => {
        const run = runProductTestStep(
            { group: 'a', legs: [{ label: 'a', cwd: '.', argv: ['backend/'] }] },
            {
                pytest: `echo '<testsuites/>' > junit-product.xml\nexit ${exitCode}`,
                // Stands in for .github/scripts/junit_node_ids.py reading one failed test from the report.
                python: "echo 'backend/test_a.py::test_a'",
            }
        )
        expect({ status: run.status, nonTestFailure: run.outputs.includes('non_test_failure=true') }).toEqual({
            status: exitCode,
            nonTestFailure: nonTest,
        })
    })

    it.each([
        ['unrelated PR', pullRequest(), 'false', false],
        ['schema PR', pullRequest(), 'true', true],
        ['missing filter output', pullRequest(), '', true],
        ['unrelated fork PR', pullRequest({ fork: true }), 'false', false],
        ['schema fork PR', pullRequest({ fork: true }), 'true', true],
        ['merge queue', mergeQueue(), 'false', true],
        ['hourly schedule', schedule(), 'false', true],
    ] as const)('Python schema generation on %s', (name, github, schema, runs) => {
        const wf = workflow('ci-python.yml')
        const plan = planWorkflow(wf, {
            name,
            github,
            steps: { changes: { filter: { outputs: { python: 'true', schema_python: schema } } } },
        })
        expect(plan.errors).toEqual([])
        expect(
            plan.jobs['code-quality']?.steps.find((step) => step.name === 'Check if "schema.py" is up to date')?.runs
        ).toBe(runs)
    })

    it.each([
        ['the exact migration-set dump', ['posthog-schema-mig-v2-base'], false],
        ['the exact base dump', ['posthog-schema-master-base'], false],
        ['only an older migration set', ['posthog-schema-mig-v2-older'], false],
        ['no dump', [], true],
    ])('prime-schema-cache build step when the cache holds %s', (name, cached, builds) => {
        const github = pullRequest()
        const schemaKey = {
            migrations_key: 'posthog-schema-mig-v2-base',
            key: 'posthog-schema-master-base',
            ancestor_keys: 'posthog-schema-mig-v2-older\nposthog-schema-mig-v2-oldest',
        }
        const turboDiscover = {
            outputs: {
                schema_migrations_key: schemaKey.migrations_key,
                schema_cache_key: schemaKey.key,
                schema_ancestor_keys: schemaKey.ancestor_keys,
            },
        }
        const functions = planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        const lookup = workflow(DEPOT_BACKEND).jobs['prime-schema-cache']?.steps?.find(
            (step) => step.id === 'schema-cache'
        )
        const context = { github, needs: { 'turbo-discover': turboDiscover } }
        const primaryKey = evaluateTemplate(lookup?.with?.key, context, functions)
        const restoreKeys = evaluateTemplate(lookup?.with?.['restore-keys'], context, functions)
            .split('\n')
            .map((key) => key.trim())
            .filter(Boolean)
        const matched =
            cached.find((entry) => entry === primaryKey) ??
            restoreKeys.map((prefix) => cached.find((entry) => entry.startsWith(prefix))).find(Boolean) ??
            ''

        const plan = planWorkflow(workflow(DEPOT_BACKEND), {
            name,
            github,
            steps: {
                ...allFiltersChanged(workflow(DEPOT_BACKEND)),
                ...backendSelectors,
                'turbo-discover': { ...backendSelectors['turbo-discover'], 'schema-key': { outputs: schemaKey } },
                'prime-schema-cache': { 'schema-cache': { outputs: { 'cache-matched-key': matched } } },
            },
        })

        expect(plan.errors).toEqual([])
        expect(plan.jobs['prime-schema-cache']?.steps.find((step) => step.name === 'Build schema dump')?.runs).toBe(
            builds
        )
    })

    it.each([
        ['master schedule', schedule(), 'success', true],
        ['same-repo PR', pullRequest(), 'success', false],
        ['fork PR', pullRequest({ fork: true }), 'success', false],
        ['failed master typecheck', schedule(), 'failure', false],
    ] as const)('mypy cache writer on %s', (_name, github, outcome, runs) => {
        const wf = workflow('ci-python.yml')
        const plan = planWorkflow(wf, {
            name: _name,
            github,
            steps: {
                ...allFiltersChanged(wf),
                mypy: { 'Check static typing': { outcome } },
            },
        })
        expect(plan.errors).toEqual([])
        expect(plan.jobs['mypy']?.steps.find((step) => step.name === 'Save mypy cache')?.runs).toBe(runs)
    })

    it.each([
        ['PR', pullRequest(), false, true],
        ['merge queue', mergeQueue(), false, true],
        ['manual full rebuild', workflowDispatch(), false, false],
        ['hourly full rebuild', schedule(), false, false],
        ['all-crate change', pullRequest(), true, false],
    ] as const)('Rust change resolver on %s', (name, github, allCrates, runs) => {
        const wf = workflow('ci-rust.yml')
        const plan = planWorkflow(wf, {
            name,
            github,
            steps: {
                changes: { filter: pathsFilter({ rust: true, all_crates: allCrates }) },
                affected: { shards: { outputs: { matrix: '{"include":[{"packages":"common-types"}]}' } } },
            },
        })
        expect(plan.errors).toEqual([])
        expect(plan.jobs.affected?.steps.find((step) => step.name === 'Resolve the changed files')?.runs).toBe(runs)
    })

    it.each([
        ['PR', pullRequest(), 'success'],
        ['merge queue', mergeQueue(), 'success'],
        ['master push', push(), 'skipped'],
        ['hourly schedule', schedule(), 'success'],
        ['draft labeled no-ci', pullRequest({ draft: true, labels: ['no-ci'] }), 'skipped'],
        ['PR labeled no-ci marked ready', pullRequest({ labels: ['no-ci'], action: 'ready_for_review' }), 'success'],
    ] as const)('Rust suite on %s', (name, github, result) => {
        const wf = workflow('ci-rust.yml')
        const plan = planWorkflow(wf, {
            name,
            github,
            steps: {
                ...allFiltersChanged(wf),
                affected: { shards: { outputs: { matrix: '{"include":[{"packages":"common-types"}]}' } } },
            },
        })
        expect(plan.errors).toEqual([])
        for (const job of ['affected', 'build', 'test', 'linting']) {
            expect(plan.jobs[job]?.result).toBe(result)
        }
        expect(plan.jobs.rust_tests?.result).toBe('success')
    })

    it.each([
        ['PR', pullRequest(), 'success'],
        ['draft labeled no-ci', pullRequest({ draft: true, labels: ['no-ci'] }), 'skipped'],
        ['PR labeled no-ci marked ready', pullRequest({ labels: ['no-ci'], action: 'ready_for_review' }), 'success'],
    ] as const)('Python checks on %s', (name, github, result) => {
        const wf = workflow('ci-python.yml')
        const plan = planWorkflow(wf, { name, github, steps: allFiltersChanged(wf) })
        expect(plan.errors).toEqual([])
        for (const job of ['code-quality', 'mypy']) {
            expect(plan.jobs[job]?.result).toBe(result)
        }
        expect(plan.jobs.python_tests?.result).toBe('success')
    })

    it('a PR branch named scheduled does not share the hourly Rust concurrency group', () => {
        const group = workflow('ci-rust.yml').concurrency?.group
        const functions = planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        const groupFor = (github: Scenario['github']): unknown => evaluateValue(group, { github }, functions)
        expect(groupFor(pullRequest({ headRef: 'scheduled' }))).not.toBe(groupFor(schedule()))
    })

    it.each(['ci-rust.yml', 'ci-python.yml', 'ci-duplication.yml'])(
        '%s runs when a draft is marked ready, without a push',
        (file) => {
            const trigger = (workflow(file).on as { pull_request?: { types?: string[] } }).pull_request
            expect(trigger?.types).toContain('ready_for_review')
        }
    )

    it('agent egress serializes publication by commit and cancels only superseded PR runs', () => {
        const concurrency = workflow('ci-agent-egress.yml').concurrency
        const functions = planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        const groupFor = (github: Scenario['github']): unknown =>
            evaluateValue(concurrency?.group, { github }, functions)
        const otherCommit = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'

        expect(groupFor(push())).toBe(groupFor(workflowDispatch()))
        expect(groupFor(push())).not.toBe(groupFor({ ...push(), sha: otherCommit }))
        expect(groupFor(pullRequest())).toBe(groupFor({ ...pullRequest(), sha: otherCommit }))
        expect(groupFor(pullRequest())).not.toBe(groupFor(pullRequest({ headRef: 'feat/other' })))
        expect(groupFor(pullRequest({ fork: true, headRef: String(push().sha) }))).not.toBe(groupFor(push()))
        for (const github of [push(), workflowDispatch(), pullRequest()]) {
            expect(evaluateValue(concurrency?.['cancel-in-progress'], { github }, functions)).toBe(
                github.event_name === 'pull_request'
            )
        }
    })

    it.each([
        ['PR', pullRequest(), 'false', 'success', false],
        ['fork', pullRequest({ fork: true }), 'false', 'success', false],
        ['merge queue', mergeQueue(), 'false', 'success', false],
        ['master push', push(), 'false', 'success', false],
        ['manual dispatch', workflowDispatch(), 'false', 'success', false],
        ['schedule cache miss', schedule(), 'false', 'success', true],
        ['schedule cache hit', schedule(), 'true', 'success', false],
        ['schedule outside master', Object.assign(schedule(), { ref: 'refs/heads/test' }), 'false', 'success', false],
        ['schedule formatting failure', schedule(), 'false', 'failure', false],
    ] as const)('Node Prettier cache write on %s', (name, github, cacheHit, outcome, runs) => {
        const plan = planWorkflow(workflow('ci-nodejs.yml'), {
            name,
            github,
            steps: {
                changes: { filter: pathsFilter({ nodejs: true }) },
                build: {
                    'prettier-cache': { outputs: { 'cache-hit': cacheHit } },
                    'Check formatting with prettier': { outcome },
                },
            },
        })
        expect(plan.errors).toEqual([])
        expect(plan.jobs.build?.steps.find((step) => step.name === 'Save Prettier cache')?.runs).toBe(runs)
        for (const step of ['Restore Prettier cache', 'Check formatting with prettier']) {
            expect(plan.jobs.build?.steps.find((candidate) => candidate.name === step)?.runs).toBe(
                github.event_name === 'schedule'
            )
        }
    })

    it.each([
        ['draft PR', pullRequest({ draft: true }), true, true],
        ['ready PR', pullRequest(), true, true],
        ['fork PR', pullRequest({ fork: true }), true, true],
        ['merge queue', mergeQueue(), true, true],
        ['master push', push(), false, true],
        ['hourly schedule', schedule(), false, true],
        ['draft PR labeled no-ci', pullRequest({ draft: true, labels: ['no-ci'] }), false, false],
        ['no-ci PR marked ready', pullRequest({ labels: ['no-ci'], action: 'ready_for_review' }), true, true],
        ['merge queue labeled no-ci', mergeQueue({ labels: ['no-ci'] }), true, true],
    ] as const)('Node quality checks on %s', (name, github, runs, detects) => {
        const wf = workflow('ci-nodejs.yml')
        expect((wf.on as { pull_request?: { types?: string[] } }).pull_request?.types).toContain('ready_for_review')
        const plan = planWorkflow(wf, { name, github, steps: allFiltersChanged(wf) })
        expect(plan.errors).toEqual([])
        expect(plan.jobs.lint?.result).toBe(runs ? 'success' : 'skipped')
        expect(plan.jobs.changes?.result).toBe(detects ? 'success' : 'skipped')
        for (const job of ['build', 'tests', 'rust_ingestion_e2e']) {
            expect(plan.jobs[job]?.result, job).toBe(detects && github.event_name !== 'push' ? 'success' : 'skipped')
        }
        if (!detects) {
            expect(plan.jobs['dynamic-ci-filter']?.result).toBe('skipped')
        }
        expect(plan.jobs.node_tests?.result).toBe('success')
        expect(plan.jobs.node_tests?.steps.find((step) => step.name === 'Check outcomes')?.runs).toBe(true)
        const needs = Object.fromEntries(
            ['changes', 'tests', 'rust_ingestion_e2e', 'build', 'lint'].map((job) => [
                job,
                { result: plan.jobs[job]?.result },
            ])
        )
        const script = evaluateValue(
            wf.jobs.node_tests?.steps?.find((step) => step.name === 'Check outcomes')?.run,
            { needs },
            planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        )
        const gate = spawnSync('bash', ['-eu', '-c', String(script)], { encoding: 'utf8' })
        expect(gate.status, gate.stdout).toBe(0)
    })

    it.each([
        ['ready PR, backend Python only', pullRequest(), { mcp: false, 'mcp-backend': true }, 2, 2, false, false],
        ['ready PR, MCP change', pullRequest(), { mcp: true, 'mcp-backend': false }, 2, 2, true, true],
        ['ready PR, truncated list', pullRequest(), { mcp: false, 'mcp-backend': false }, 3000, 3500, false, false],
        [
            'ready PR labeled run-ci-mcp, backend Python only',
            pullRequest({ labels: ['run-ci-mcp'] }),
            { mcp: false, 'mcp-backend': true },
            2,
            2,
            false,
            true,
        ],
        [
            'draft PR labeled run-ci-mcp, backend Python only',
            pullRequest({ draft: true, labels: ['run-ci-mcp'] }),
            { mcp: false, 'mcp-backend': true },
            2,
            2,
            false,
            false,
        ],
        ['merge queue, backend Python only', mergeQueue(), { mcp: false, 'mcp-backend': true }, 2, 2, false, true],
        ['merge queue, nothing MCP reads', mergeQueue(), { mcp: false, 'mcp-backend': false }, 2, 2, false, false],
        ['merge queue, API file cap', mergeQueue(), { mcp: false, 'mcp-backend': false }, 3000, 3000, false, true],
        ['merge queue, truncated list', mergeQueue(), { mcp: false, 'mcp-backend': false }, 3000, 3500, false, true],
        ['merge queue, count mismatch', mergeQueue(), { mcp: false, 'mcp-backend': false }, 3, 2, false, true],
    ] as const)('MCP CI on a %s', (name, github, changed, fileCount, changedFiles, unitRuns, integrationRuns) => {
        const wf = workflow('ci-mcp.yml')
        const event = github.event as Record<string, JsonValue>
        const filter = pathsFilter({ ...changed, 'mcp-typescript': false })
        const plan = planWorkflow(wf, {
            name,
            github: {
                ...github,
                event: { ...event, pull_request: { ...(event.pull_request as object), changed_files: changedFiles } },
            },
            steps: {
                changes: {
                    filter: { outputs: { ...filter.outputs, all_files: 'true', all_files_count: `${fileCount}` } },
                },
            },
        })
        expect(plan.errors).toEqual([])
        for (const job of ['build', 'unit-tests']) {
            expect(plan.jobs[job]?.result, job).toBe(unitRuns ? 'success' : 'skipped')
        }
        expect(plan.jobs['integration-tests']?.result).toBe(integrationRuns ? 'success' : 'skipped')
        expect(plan.jobs['master-schema-fallback']?.result).toBe(integrationRuns ? 'success' : 'skipped')
        // The gate must still read a failed integration run when only mcp-backend matched,
        // or a backend change that breaks MCP passes the merge queue green.
        const needs = Object.fromEntries(
            ['changes', 'build', 'unit-tests', 'integration-tests', 'handle-snapshots'].map((job) => [
                job,
                {
                    result: job === 'integration-tests' && integrationRuns ? 'failure' : plan.jobs[job]?.result,
                    outputs: plan.jobs[job]?.outputs ?? {},
                },
            ])
        )
        const script = evaluateValue(
            wf.jobs.mcp_tests?.steps?.find((step) => step.name === 'Check all MCP jobs')?.run,
            { needs },
            planFunctions({ dependenciesSucceeded: false, dependenciesFailed: true, cancelled: false })
        )
        const gate = spawnSync('bash', ['-eu', '-c', String(script)], { encoding: 'utf8' })
        expect(gate.status, gate.stdout).toBe(integrationRuns ? 1 : 0)
    })

    it.each([
        ['PR with no workflow change', pullRequest(), false, 2, false, true, 0],
        ['PR with a workflow change', pullRequest(), true, 2, true, true, 0],
        ['PR with a workflow change that fails the lint', pullRequest(), true, 2, true, true, 1],
        ['PR at the file list cap', pullRequest(), false, 3000, true, false, 0],
        ['fork PR with a workflow change', pullRequest({ fork: true }), true, 2, true, false, 0],
        ['merge queue with no workflow change', mergeQueue(), false, 2, false, true, 0],
    ] as const)(
        'workflow lint on a %s',
        (name, github, workflowsChanged, changedFiles, lintRuns, appToken, gateStatus) => {
            const wf = workflow('ci-lint-workflows.yml')
            const event = github.event as Record<string, JsonValue>
            const plan = planWorkflow(wf, {
                name,
                github: {
                    ...github,
                    event: {
                        ...event,
                        pull_request: { ...(event.pull_request as object), changed_files: changedFiles },
                    },
                },
                steps: {
                    changes: {
                        oversized: { outputs: { force: 'true' } },
                        filter: pathsFilter({ workflows: workflowsChanged }),
                    },
                },
            })
            expect(plan.errors).toEqual([])
            expect(plan.jobs.changes?.steps.find((step) => step.id === 'app-token')?.runs).toBe(appToken)
            for (const job of ['lint-workflows', 'workflow-run-plans']) {
                expect(plan.jobs[job]?.result, job).toBe(lintRuns ? 'success' : 'skipped')
            }
            expect(plan.jobs['lint-workflows-pass']?.result).toBe('success')
            const needs = Object.fromEntries(
                ['changes', 'lint-workflows', 'workflow-run-plans'].map((job) => [
                    job,
                    {
                        result: job === 'lint-workflows' && gateStatus ? 'failure' : plan.jobs[job]?.result,
                        outputs: plan.jobs[job]?.outputs ?? {},
                    },
                ])
            )
            const step = wf.jobs['lint-workflows-pass']?.steps?.[0]
            const functions = planFunctions({
                dependenciesSucceeded: !gateStatus,
                dependenciesFailed: !!gateStatus,
                cancelled: false,
            })
            const env = Object.fromEntries(
                Object.entries(step?.env ?? {}).map(([key, value]) => [
                    key,
                    String(evaluateValue(value, { needs: needs as JsonValue }, functions)),
                ])
            )
            const gate = spawnSync('bash', ['-eu', '-c', String(step?.run)], {
                encoding: 'utf8',
                env: { ...process.env, ...env },
            })
            expect(gate.status, gate.stdout).toBe(gateStatus)
        }
    )

    it('workflow lint gate fails when change detection reports no verdict', () => {
        const step = workflow('ci-lint-workflows.yml').jobs['lint-workflows-pass']?.steps?.[0]
        const gate = spawnSync('bash', ['-eu', '-c', String(step?.run)], {
            encoding: 'utf8',
            env: {
                ...process.env,
                CHANGES_RESULT: 'success',
                WORKFLOWS_CHANGED: '',
                LINT_RESULT: 'skipped',
                RUN_PLANS_RESULT: 'skipped',
            },
        })
        expect(gate.status, gate.stdout).toBe(1)
    })

    it.each([
        ['opened', undefined, true],
        ['synchronize', undefined, true],
        ['reopened', undefined, true],
        ['edited', undefined, false],
        ['edited', { base: { ref: { from: 'feat/below' } } }, true],
        ['ready_for_review', undefined, false],
    ] as const)('PR housekeeping calls the workflow lint on %s (base change: %o)', (action, changes, runs) => {
        const github = pullRequest()
        const event = { ...(github.event as Record<string, JsonValue>), action, ...(changes ? { changes } : {}) }
        expect(
            evaluateCondition(
                workflow('pr-housekeeping.yml').jobs['lint-workflows']!.if,
                { github: { ...github, event } },
                planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
            )
        ).toBe(runs)
    })

    it('MCP CI reuses a result only when the backend the integration tests boot is unchanged', () => {
        const filterStep = workflow('ci-mcp.yml').jobs.changes?.steps?.find((step) => step.id === 'filter')
        const scope = String(filterStep?.with?.['reuse-filters']).trim().split('\n')
        expect(scope).toEqual(['mcp', 'mcp-backend', 'mcp-typescript'])
    })

    it.each(['ci-nodejs-container.yml', 'ci-recording-rasterizer-container.yml'])(
        '%s builds a PR image once the PR is ready, never for a draft',
        (file) => {
            const wf = workflow(file)
            const trigger = (wf.on as { pull_request?: { types?: string[] } }).pull_request
            expect(trigger?.types).toContain('ready_for_review')
            const vars = { CD_DEPLOY_ENABLED: 'true' }
            for (const [name, github, builds] of [
                ['draft PR', pullRequest({ draft: true }), false],
                ['draft PR labeled no-ci', pullRequest({ draft: true, labels: ['no-ci'] }), false],
                ['PR marked ready', pullRequest({ action: 'ready_for_review' }), true],
                ['ready PR push', pullRequest(), true],
                ['merge queue', mergeQueue(), false],
                ['master push', push(), true],
            ] as const) {
                const plan = planWorkflow(wf, { name, github, vars, steps: allFiltersChanged(wf) })
                expect(plan.errors).toEqual([])
                expect(plan.jobs.build?.result, name).toBe(builds ? 'success' : 'skipped')
            }
        }
    )

    it.each([
        ['Rust-only PR', pullRequest(), 'true', 'false', true, true],
        ['missing Node filter', pullRequest(), 'true', '', true, true],
        ['fork', pullRequest({ fork: true }), 'true', 'false', true, true],
        ['Rust-only merge queue', mergeQueue(), 'true', 'false', true, true],
        ['mixed Node/Rust PR', pullRequest(), 'true', 'true', false, true],
        ['mixed Node/Rust fork', pullRequest({ fork: true }), 'true', 'true', false, true],
        ['mixed Node/Rust merge queue', mergeQueue(), 'true', 'true', false, true],
        ['Node-only PR', pullRequest(), 'false', 'true', false, true],
        ['unrelated PR', pullRequest(), 'false', 'false', false, true],
        ['push', push(), 'true', 'false', false, false],
        ['schedule', schedule(), 'true', 'false', false, false],
    ] as const)('Node coordinator preparation on %s', (name, github, rust, nodejs, runs, checkoutRuns) => {
        const plan = planWorkflow(workflow('ci-nodejs.yml'), {
            name,
            github,
            steps: { changes: { filter: { outputs: { rust, nodejs } } } },
        })
        expect(plan.errors).toEqual([])
        expect(plan.jobs.changes?.steps.find((step) => step.uses?.startsWith('actions/checkout@'))?.runs).toBe(
            checkoutRuns
        )
        for (const name of [
            'Check out the Rust tree for affected-crate detection',
            'Resolve the Rust changed files',
            'Install rust for affected-crate detection',
            'Compute affected Rust crates',
        ]) {
            expect(plan.jobs.changes?.steps.find((step) => step.name === name)?.runs, name).toBe(runs)
        }
    })

    it.each([
        ['Node-only', pullRequest(), 'true', 'false', '[]', 'false', 'nodejs=true'],
        ['native addon', pullRequest(), 'true', 'true', '["replay-anonymizer"]', 'false', 'nodejs=true'],
        ['mixed Node/ingestion', pullRequest(), 'true', 'true', '["ingestion-consumer"]', 'false', 'nodejs=true'],
        ['mixed Node/personhog', pullRequest(), 'true', 'true', '["personhog-identity"]', 'false', 'nodejs=true'],
        ['Rust ingestion', pullRequest(), 'false', 'true', '["ingestion-consumer"]', 'false', 'nodejs=true'],
        [
            'Rust personhog',
            pullRequest(),
            'false',
            'true',
            '["personhog-identity"]',
            'false',
            'personhog_e2e=true\nnodejs=false',
        ],
        ['proto full rebuild', pullRequest(), 'false', 'true', '[]', 'true', 'nodejs=true'],
        ['unrelated Rust', pullRequest(), 'false', 'true', '["common-types"]', 'false', 'nodejs=false'],
        ['lockfile', pullRequest(), 'true', 'false', '[]', 'false', 'nodejs=true'],
        ['unrelated', pullRequest(), 'false', 'false', '[]', 'false', 'nodejs=false'],
        ['push', push(), '', '', '[]', 'false', 'nodejs=true'],
        ['schedule', schedule(), '', '', '[]', 'false', 'nodejs=true'],
    ] as const)(
        'Node decision preserves coverage for %s',
        (_name, github, nodejs, rust, crates, rebuildAll, expected) => {
            const wf = workflow('ci-nodejs.yml')
            const functions = planFunctions({
                dependenciesSucceeded: true,
                dependenciesFailed: false,
                cancelled: false,
            })
            const step = wf.jobs.changes?.steps?.find((step) => step.id === 'nodejs-changes')
            const context = {
                github,
                steps: {
                    filter: { outputs: { nodejs, rust } },
                    'rust-affected': { outputs: { crates: String(crates), 'rebuild-all': String(rebuildAll) } },
                },
            }
            const runDecision = (): string => {
                const env = Object.fromEntries(
                    Object.entries(step!.env!).map(([key, value]) => [
                        key,
                        String(evaluateValue(value, context, functions)),
                    ])
                )
                const script = evaluateValue(step!.run, context, functions)
                const result = spawnSync(
                    'bash',
                    [
                        '-eu',
                        '-o',
                        'pipefail',
                        '-c',
                        `
                export GITHUB_OUTPUT=$(mktemp)
                trap 'rm -f "$GITHUB_OUTPUT"' EXIT
                (
${script}
)
                cat "$GITHUB_OUTPUT"
            `,
                    ],
                    {
                        encoding: 'utf8',
                        env: { ...process.env, ...env },
                    }
                )
                expect(result.error).toBeUndefined()
                expect(result.status, result.stderr).toBe(0)
                return result.stdout.trim()
            }
            expect(runDecision()).toBe(expected)
            const plan = planWorkflow(wf, {
                name: _name,
                github,
                steps: { changes: { filter: { outputs: { nodejs, rust } } } },
            })
            if (!plan.jobs.changes?.steps.find((step) => step.id === 'rust-affected')?.runs) {
                context.steps['rust-affected'].outputs = { crates: '', 'rebuild-all': '' }
                expect(runDecision()).toBe(expected)
            }
        }
    )

    it.each([
        ['success', 'true', 'false'],
        ['success', 'false', 'true'],
        ['success', '', 'true'],
        ['failure', 'true', 'true'],
    ])('Node Rust fallback for resolver %s, resolved=%j', (outcome, resolved, rebuildAll) => {
        const step = workflow('ci-nodejs.yml').jobs.changes?.steps?.find((step) => step.id === 'rust-affected')
        const functions = planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        expect(
            evaluateValue(
                step?.with?.['rebuild-all'],
                { steps: { 'rust-changed-files': { outcome, outputs: { resolved } } } },
                functions
            )
        ).toBe(rebuildAll)
    })

    it.each(['success', 'failure'] as const)(
        'sccache counters survive a %s build without changing its verdict',
        (outcome) => {
            const wf = workflow('ci-rust.yml')
            const plan = planWorkflow(wf, {
                name: outcome,
                github: pullRequest(),
                steps: {
                    ...allFiltersChanged(wf),
                    affected: { shards: { outputs: { matrix: '{"include":[{"packages":"common-types"}]}' } } },
                    build: {
                        'Run cargo build': { outcome },
                        'Report sccache counters': { outcome: 'failure' },
                    },
                },
            })
            expect(plan.errors).toEqual([])
            expect(plan.jobs.build?.steps.find((step) => step.name === 'Report sccache counters')?.runs).toBe(true)
            expect(plan.jobs.build?.result).toBe(outcome)
        }
    )

    it.each([
        ['frontend PR', pullRequest(), false, true, 'false', 'skipped', false],
        ['frontend merge queue', mergeQueue(), false, true, 'true', 'success', false],
        ['hobby PR', pullRequest(), true, false, 'true', 'success', true],
        ['hobby merge queue', mergeQueue(), true, false, 'true', 'success', false],
        ['unrelated merge queue', mergeQueue(), false, false, 'false', 'skipped', false],
    ] as const)('Docker image build on %s', (name, github, hobby, buildInputs, shouldBuild, result, publish) => {
        const wf = workflow('container-images-ci.yml')
        const plan = planWorkflow(wf, {
            name,
            github,
            steps: { changes: { filter: pathsFilter({ hobby, build_inputs: buildInputs }) } },
        })
        expect(plan.errors).toEqual([])
        expect(plan.jobs.changes?.outputs.should_build).toBe(shouldBuild)
        expect(plan.jobs.posthog_build?.result).toBe(result)
        const build = wf.jobs.posthog_build?.steps?.find((step) => step.id === 'build')
        if (result === 'success') {
            const functions = planFunctions({
                dependenciesSucceeded: true,
                dependenciesFailed: false,
                cancelled: false,
            })
            expect(evaluateValue(build?.with?.['push-image'], { github }, functions)).toBe(publish)
            expect(evaluateValue(build?.with?.['pr-number'], { github }, functions)).toBe(publish ? 1 : '')
        }
        expect(plan.jobs.posthog_build?.steps.find((step) => step.name === 'Container image digest')?.runs).toBe(
            result === 'success' && publish
        )
    })

    it.each(PINNED_WORKFLOWS)('%s names every conditional job in an expectation row', (file) => {
        const unnamed = Object.entries(workflow(file).jobs)
            .filter(([id, job]) => job.if !== undefined && !namedJobs(file).has(id))
            .map(([id]) => id)
        expect(unnamed).toEqual([])
    })

    it.each([...workflowFiles, DEPOT_BACKEND])(
        '%s evaluates every job and step condition under the built-in scenarios',
        (file) => {
            const wf = workflow(file)
            const errors = defaultScenarios(wf, path.join(REPO_ROOT, workflowKey(file))).flatMap((scenario) =>
                planWorkflow(wf, scenario).errors.map((error) => formatPlanError(scenario.name, error))
            )
            expect(errors).toEqual([])
        }
    )

    // Kargo deploys these workers from the ordered release tags, so a deploy job must not come back.
    it.each([
        ['cd-llm-analytics-image.yml', ['ordered_image_alias', 'posthog_llm_analytics_build']],
        ['cd-aeo-image.yml', ['ordered_image_alias', 'posthog_aeo_build']],
    ])('%s defines only the build and ordered alias jobs', (file, jobs) => {
        expect(Object.keys(workflow(file).jobs).sort()).toEqual(jobs)
    })

    it.each(EXPECTATIONS)(
        '$file on $scenario.name runs the intended jobs',
        ({ file, scenario, runs, skipped, results }) => {
            const plan = planWorkflow(workflow(file), scenario)
            expect(plan.errors).toEqual([])
            const running = new Set(runningJobs(plan))
            const named = [...(runs ?? []), ...(skipped ?? []), ...Object.keys(results ?? {})]
            expect({
                unknownJobs: named.filter((id) => !(id in plan.jobs)),
                didNotRun: (runs ?? []).filter((id) => !running.has(id)),
                didNotSkip: (skipped ?? []).filter((id) => plan.jobs[id]?.result !== 'skipped'),
                results: Object.fromEntries(Object.keys(results ?? {}).map((id) => [id, plan.jobs[id]?.result])),
            }).toEqual({ unknownJobs: [], didNotRun: [], didNotSkip: [], results: results ?? {} })
        }
    )

    it.each(STEP_EXPECTATIONS)(
        '$file $job/$step on $scenario.name runs=$runs',
        ({ file, job, step, scenario, runs }) => {
            const plan = planWorkflow(workflow(file), scenario)
            const planned = plan.jobs[job]?.steps.find((candidate) => candidate.id === step)
            expect({ id: planned?.id, runs: planned?.runs }).toEqual({ id: step, runs })
        }
    )
})

describe('master schema artifact fallback', () => {
    const fallbacks = [
        ['ci-e2e-playwright.yml', 'playwright'],
        ['ci-mcp.yml', 'integration-tests'],
    ] as const

    const readOnly = { contents: 'read', actions: 'read' }
    const permissions = (job: RawJob | undefined): unknown => (job as { permissions?: unknown } | undefined)?.permissions

    it('looks the dump up in a job that runs no pull request code', () => {
        const callee = workflow('_master-schema-fallback.yml')
        const jobs = Object.values(callee.jobs)
        expect(jobs).toHaveLength(1)
        expect((callee as { permissions?: unknown }).permissions).toEqual(readOnly)
        expect(permissions(jobs[0])).toEqual(readOnly)
        const steps = flattenSteps(jobs[0]?.steps)
        expect(steps[0]?.with?.ref).toBe('master')
        for (const step of steps) {
            const uses = String(step.uses ?? '')
            expect(uses === '' || /@[0-9a-f]{40}$/.test(uses), uses).toBe(true)
        }
    })

    it.each(fallbacks)('%s calls the lookup with read-only permissions and the backend cache epoch', (file) => {
        const job = workflow(file).jobs['master-schema-fallback'] as
            | (RawJob & { with?: Record<string, unknown> })
            | undefined
        expect(job?.uses).toBe('./.github/workflows/_master-schema-fallback.yml')
        expect(permissions(job)).toEqual(readOnly)
        expect(job?.with?.epoch).toBe(workflow(DEPOT_BACKEND).env?.SCHEMA_CACHE_EPOCH)
    })

    it.each(fallbacks)('%s %s takes the dump without a token and without waiting on the lookup', (file, testJob) => {
        const job = workflow(file).jobs[testJob]
        const needs = [job?.needs ?? []].flat()
        expect(needs).not.toContain('master-schema-fallback')
        const downloads = flattenSteps(job?.steps).filter((step) => step.with?.name === 'master-schema-fallback')
        expect(downloads.map((step) => step.id)).toEqual(['schema-fallback', 'schema-fallback-retry'])
        expect(downloads.filter((step) => step.with?.['github-token'] !== undefined)).toEqual([])
    })

    it.each(fallbacks)('%s %s keeps the token out of its checkout', (file, testJob) => {
        const checkouts = flattenSteps(workflow(file).jobs[testJob]?.steps).filter((step) =>
            String(step.uses ?? '').startsWith('actions/checkout@')
        )
        expect(checkouts.length).toBeGreaterThan(0)
        for (const checkout of checkouts) {
            expect(checkout.with?.['persist-credentials']).toBe(false)
        }
    })

    it.each([
        ['shouldRun', 'true', 'success'],
        ['nothing to run', 'false', 'skipped'],
    ])('the E2E lookup follows playwright on %s', (_name, shouldRun, result) => {
        const plan = planWorkflow(workflow('ci-e2e-playwright.yml'), {
            ...E2E_DISPATCH,
            steps: { changes: { ...E2E_DISPATCH.steps?.changes, decide: { outputs: { shouldRun } } } },
        })
        expect(plan.errors).toEqual([])
        expect(plan.jobs.playwright?.result).toBe(result)
        expect(plan.jobs['master-schema-fallback']?.result).toBe(result)
    })
})

describe('paused release hand-off', () => {
    const images = workflow('container-images-cd.yml')
    const skipPattern = new RegExp(
        String(
            images.jobs.paused_release_fanout?.steps?.find((step) => step.id === 'branch-head')?.env
                ?.PATHS_THAT_SKIP_THE_IMAGE_BUILD
        )
    )
    const ignoredByTrigger = (images.on as { push: { 'paths-ignore': string[] } }).push['paths-ignore']
    const ignoredByChanges = String(images.jobs.changes?.steps?.find((step) => step.id === 'filter')?.with?.filters)
        .split('\n')
        .map((line) => line.trim().match(/^- '!(.+)'$/)?.[1])
        .filter((glob): glob is string => glob !== undefined)

    it.each([...ignoredByTrigger, ...ignoredByChanges])(
        'treats a push that only touches %s as one that builds no image',
        (glob) => {
            expect(skipPattern.test(glob.replace('**', 'any/file.txt'))).toBe(true)
        }
    )

    it.each(['posthog/api/__init__.py', 'frontend/src/index.tsx', 'rust-tools/x', 'products/desktop-ish/x'])(
        'treats a push touching %s as one that builds an image',
        (file) => {
            expect(skipPattern.test(file)).toBe(false)
        }
    )

    it('reads both lists of image-skipping paths', () => {
        expect(ignoredByTrigger.length).toBeGreaterThan(0)
        expect(ignoredByChanges.length).toBeGreaterThan(0)
    })
})

describe('run-ci label removal', () => {
    const removals = [
        { file: DEPOT_BACKEND, label: 'run-ci-backend', job: 'remove-full-run-label' },
        { file: 'ci-frontend.yml', label: 'run-ci-frontend', job: 'changes' },
    ]
    const removalSteps = (file: string, label: string): NonNullable<Workflow['jobs'][string]['steps']> =>
        Object.values(workflow(file).jobs).flatMap((job) =>
            (job.steps ?? []).filter((step) => String(step.run ?? '').includes(`labels/${label}`))
        )

    it.each(removals)('$file deletes $label from one step of its $job job', ({ file, label, job }) => {
        expect(removalSteps(file, label)).toEqual(
            workflow(file).jobs[job]?.steps?.filter((step) => String(step.run ?? '').includes(`labels/${label}`))
        )
        expect(removalSteps(file, label)).toHaveLength(1)
        expect([...workflowFiles, DEPOT_BACKEND].filter((other) => removalSteps(other, label).length > 0)).toEqual([
            file,
        ])
    })

    it('mints the PostHog tests App token in a backend job that runs no pull request code', () => {
        const steps = workflow(DEPOT_BACKEND).jobs['remove-full-run-label']?.steps ?? []
        expect(steps.find((step) => step.id === 'full-run-label-token')?.uses).toMatch(
            /^actions\/create-github-app-token@/
        )
        expect(
            steps.filter(
                (step) => /^(\.\/|actions\/checkout@)/.test(step.uses ?? '') || /\bgit\b/.test(String(step.run ?? ''))
            )
        ).toEqual([])
    })

    it('keeps every Depot attempt guard on a step, where Depot sets github.run_attempt', () => {
        expect(
            Object.entries(workflow(DEPOT_BACKEND).jobs)
                .filter(([, job]) => String(job.if ?? '').includes('run_attempt'))
                .map(([name]) => name)
        ).toEqual([])
    })

    const EVENT_UPDATED_AT = '2026-12-01T10:00:00Z'
    const OTHER_HEAD_SHA = 'f'.repeat(40)
    const labelEvents = (label: string, labeledAt: string[]): string => {
        const labeled = labeledAt.map((created_at) => ({ event: 'labeled', label: { name: label }, created_at }))
        return JSON.stringify([
            [
                ...labeled.slice(0, -1),
                { event: 'unlabeled', label: { name: label }, created_at: '2026-11-30T09:00:00Z' },
                { event: 'labeled', label: { name: 'other-label' }, created_at: '2026-12-01T12:00:00Z' },
            ],
            labeled.slice(-1),
        ])
    }
    const applied = { labeledAt: ['2026-11-30T08:00:00Z', '2026-12-01T09:00:00Z'] }
    const removed = ['GET pulls', 'GET events', 'DELETE labels']

    it.each(
        removals.flatMap(({ file, label }) =>
            [
                { answer: 'removed', ...applied, output: `Removed ${label}.`, requests: removed },
                {
                    answer: 'already removed',
                    ...applied,
                    deleteError: 'gh: Label does not exist (HTTP 404)',
                    output: `${label} is already gone.`,
                    requests: removed,
                },
                {
                    answer: 'not found',
                    ...applied,
                    deleteError: 'gh: Not Found (HTTP 404)',
                    output: `::warning::Could not remove the ${label} label.`,
                    requests: removed,
                },
                {
                    answer: 'forbidden',
                    ...applied,
                    deleteError: 'gh: Resource not accessible by integration (HTTP 403)',
                    output: `::warning::Could not remove the ${label} label.`,
                    requests: removed,
                },
                {
                    answer: 'newer head',
                    ...applied,
                    liveHead: OTHER_HEAD_SHA,
                    output: `A newer push is the head of this pull request, so ${label} stays for the runs of that push.`,
                    requests: ['GET pulls'],
                },
                {
                    answer: 'label added again after the event',
                    labeledAt: ['2026-12-01T11:00:00Z', '2026-11-30T08:00:00Z'],
                    output: `${label} was added no earlier than the event of this run, so it stays for the next push.`,
                    requests: ['GET pulls', 'GET events'],
                },
                {
                    answer: 'label added again in the second of the event',
                    labeledAt: ['2026-11-30T08:00:00Z', EVENT_UPDATED_AT],
                    output: `${label} was added no earlier than the event of this run, so it stays for the next push.`,
                    requests: ['GET pulls', 'GET events'],
                },
                {
                    answer: 'unreadable pull request',
                    ...applied,
                    pullError: 'gh: Bad credentials (HTTP 401)',
                    output: `::warning::Could not read this pull request, so ${label} stays`,
                    requests: ['GET pulls'],
                },
                {
                    answer: 'unreadable label history',
                    ...applied,
                    eventsError: 'gh: Bad credentials (HTTP 401)',
                    output: `::warning::Could not read the label history of this pull request, so ${label} stays`,
                    requests: ['GET pulls', 'GET events'],
                },
            ].map((answer) => ({ file, label, ...answer }))
        )
    )('$file removal of $label on a $answer answer', (testCase) => {
        const { file, label, output, requests } = testCase
        const base = pullRequest({ labels: [label] })
        const event = base.event as unknown as { pull_request: { number: number; head: { sha: string } } }
        const github: Context = {
            ...base,
            event: { ...event, pull_request: { ...event.pull_request, updated_at: EVENT_UPDATED_AT } },
            token: 'workflow-token',
        }
        const context = { github, steps: { 'full-run-label-token': { outputs: { token: 'app-token' } } } }
        const functions = planFunctions({ dependenciesSucceeded: true, dependenciesFailed: false, cancelled: false })
        const [step] = removalSteps(file, label)
        const env = Object.fromEntries(
            Object.entries(step!.env ?? {}).map(([key, value]) => [
                key,
                String(evaluateValue(value, context, functions)),
            ])
        )
        const dir = mkdtempSync(path.join(tmpdir(), 'label-removal-'))
        try {
            const calls = path.join(dir, 'calls')
            writeFileSync(
                path.join(dir, 'gh'),
                [
                    '#!/bin/bash',
                    '[ "$1" = api ] || { echo "unknown command $1" >&2; exit 2; }',
                    'line="token=$GH_TOKEN"; for arg in "$@"; do line+=$\'\\t\'"$arg"; done; echo "$line" >> "$FAKE_CALLS"',
                    'case "$2" in',
                    '    */pulls/*) [ -z "$FAKE_PULL_ERROR" ] || { echo "$FAKE_PULL_ERROR" >&2; exit 1; }; body="{\\"head\\":{\\"sha\\":\\"$FAKE_LIVE_HEAD\\"}}" ;;',
                    '    */events\?*) [ -z "$FAKE_EVENTS_ERROR" ] || { echo "$FAKE_EVENTS_ERROR" >&2; exit 1; }; pages=$FAKE_EVENT_PAGES ;;',
                    '    */labels/*) [ -z "$FAKE_DELETE_ERROR" ] || { echo "$FAKE_DELETE_ERROR" >&2; exit 1; }; body="[]" ;;',
                    '    *) echo "unexpected endpoint $2" >&2; exit 2 ;;',
                    'esac',
                    'for ((i = 1; i <= $#; i++)); do [ "${!i}" = --jq ] && { j=$((i + 1)); filter=${!j}; }; done',
                    'if [ -n "$pages" ]; then',
                    '    [[ " $* " == *" --paginate "* ]] && count=$(jq length <<<"$pages") || count=1',
                    '    for ((p = 0; p < count; p++)); do jq -r ".[$p] | $filter" <<<"$pages"; done',
                    'elif [ -n "$filter" ]; then',
                    '    jq -r "$filter" <<<"$body"',
                    'fi',
                    'exit 0',
                    '',
                ].join('\n'),
                { mode: 0o755 }
            )
            const result = spawnSync('bash', ['--noprofile', '--norc', '-eo', 'pipefail', '-c', String(step!.run)], {
                env: {
                    PATH: `${dir}:${process.env.PATH}`,
                    GITHUB_REPOSITORY: String(github.repository),
                    FAKE_CALLS: calls,
                    FAKE_LIVE_HEAD: 'liveHead' in testCase ? testCase.liveHead : event.pull_request.head.sha,
                    FAKE_EVENT_PAGES: labelEvents(label, testCase.labeledAt),
                    FAKE_PULL_ERROR: 'pullError' in testCase ? testCase.pullError : '',
                    FAKE_EVENTS_ERROR: 'eventsError' in testCase ? testCase.eventsError : '',
                    FAKE_DELETE_ERROR: 'deleteError' in testCase ? testCase.deleteError : '',
                    ...env,
                },
                encoding: 'utf8',
            })
            expect(result.status, result.stderr).toBe(0)
            expect(result.stdout).toContain(output)
            const prefix = `repos/${String(github.repository)}/`
            const made = readFileSync(calls, 'utf8')
                .split('\n')
                .filter(Boolean)
                .map((line) => line.split('\t'))
            expect(new Set(made.map(([token]) => token))).toEqual(
                new Set([file === DEPOT_BACKEND ? 'token=app-token' : 'token=workflow-token'])
            )
            expect(
                made.map((fields) => {
                    const target = fields.find((field) => field.startsWith(prefix)) ?? ''
                    const method = fields.includes('--method') ? fields[fields.indexOf('--method') + 1] : 'GET'
                    return `${method} ${target.slice(prefix.length)}`
                })
            ).toEqual(
                requests.map((request) => {
                    const [method, kind] = request.split(' ')
                    const n = event.pull_request.number
                    const targets: Record<string, string> = {
                        pulls: `pulls/${n}`,
                        events: `issues/${n}/events?per_page=100`,
                        labels: `issues/${n}/labels/${label}`,
                    }
                    return `${method} ${targets[kind!]}`
                })
            )
        } finally {
            rmSync(dir, { recursive: true, force: true })
        }
    })
})
