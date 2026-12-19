import {readFileSync} from 'fs'
import * as path from 'path'
import {POLICY_PATH} from '../src/shared-image'
import {
  PolicyPathIssue,
  assertPolicyPathsValid,
  checkPolicyPaths,
  listTrackedFiles
} from './shared-image-policy-paths'

const REPOSITORY_ROOT = path.join(__dirname, '../../../..')

const sampleTrackedFiles = [
  '.dockerignore',
  'Dockerfile',
  'manage.py',
  'posthog/settings/web.py',
  'posthog/models/team.py',
  'posthog/models/user.py',
  'posthog/api/capture.py',
  'posthog/api/embedding_worker.py',
  'posthog/migrations/0001_initial.py',
  'products/worker/backend/tasks.py',
  'products/worker/backend/tests/test_tasks.py',
  'products/worker/frontend/[slug]/page.tsx'
]

function samplePolicy(filtersBlock: string): string {
  return [
    'version: 1',
    'filters:',
    filtersBlock,
    'images:',
    '  posthog-cloud:',
    '    channels:',
    '      worker:',
    '        repository: posthog-temporal-workers/worker',
    '        filter: worker'
  ].join('\n')
}

describe('shared-image policy paths', () => {
  test('every committed policy filter row matches at least one tracked file', () => {
    const policyText = readFileSync(path.join(REPOSITORY_ROOT, POLICY_PATH), 'utf8')
    const trackedFiles = listTrackedFiles(REPOSITORY_ROOT)
    expect(trackedFiles.length).toBeGreaterThan(0)
    assertPolicyPathsValid(policyText, trackedFiles)
  })

  test('accepts valid plain paths, dotfiles, wildcards, braces, brackets, extglobs, negations, status objects, and aliases', () => {
    const policyText = samplePolicy(
      [
        '  base: &base',
        '    - Dockerfile',
        '    - .dockerignore',
        '    - "posthog/settings/**"',
        '  worker:',
        '    - *base',
        '    - "posthog/api/{capture,embedding_worker}.py"',
        '    - "posthog/migrations/[0-9]*.py"',
        '    - "!(tests)/**"',
        '    - "products/worker/backend/**"',
        '    - "!products/worker/backend/tests/test_tasks.py"',
        '    - "!products/worker/backend/tests/**"',
        '    - added: "posthog/models/team.py"',
        '    - deleted: "posthog/models/team.py"',
        '    - added|modified:',
        '        - "posthog/models/user.py"'
      ].join('\n')
    )
    expect(checkPolicyPaths(policyText, sampleTrackedFiles)).toEqual([])
  })

  test.each<[string, string, PolicyPathIssue[]]>([
    [
      'missing plain file path and plain directory path without glob',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - posthog/deleted_file.py',
          '    - posthog/settings'
        ].join('\n')
      ),
      [
        {filter: 'worker', row: 'posthog/deleted_file.py', kind: 'missing', negated: false},
        {filter: 'worker', row: 'posthog/settings', kind: 'missing', negated: false}
      ]
    ],
    [
      'unmatched wildcard, brace, and bracket patterns',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - "products/gone/backend/**"',
          '    - "posthog/api/{missing_a,missing_b}.py"',
          '    - "posthog/migrations/[a-z]_none.py"'
        ].join('\n')
      ),
      [
        {filter: 'worker', row: 'products/gone/backend/**', kind: 'unmatched-wildcard', negated: false},
        {filter: 'worker', row: 'posthog/api/{missing_a,missing_b}.py', kind: 'unmatched-wildcard', negated: false},
        {filter: 'worker', row: 'posthog/migrations/[a-z]_none.py', kind: 'unmatched-wildcard', negated: false}
      ]
    ],
    [
      'unmatched bracketed path while accepting a tracked file with the same brackets',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - "products/worker/frontend/[slug]/page.tsx"',
          '    - "products/worker/frontend/[slug]/missing.tsx"'
        ].join('\n')
      ),
      [{filter: 'worker', row: 'products/worker/frontend/[slug]/missing.tsx', kind: 'unmatched-wildcard', negated: false}]
    ],
    [
      'negated missing plain file path and negated unmatched wildcard',
      samplePolicy(
        [
          '  worker:',
          '    - "products/worker/backend/**"',
          '    - "!products/worker/backend/old_helper.py"',
          '    - "!products/worker/backend/fixtures/**"'
        ].join('\n')
      ),
      [
        {filter: 'worker', row: '!products/worker/backend/old_helper.py', kind: 'missing', negated: true},
        {filter: 'worker', row: '!products/worker/backend/fixtures/**', kind: 'unmatched-wildcard', negated: true}
      ]
    ],
    [
      'missing patterns inside status mappings',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - added|modified:',
          '        - posthog/models/team.py',
          '        - posthog/missing_status.py',
          '    - deleted: "!posthog/missing_veto.py"'
        ].join('\n')
      ),
      [
        {filter: 'worker', row: 'added|modified: posthog/missing_status.py', kind: 'missing', negated: false},
        {filter: 'worker', row: 'deleted: !posthog/missing_veto.py', kind: 'missing', negated: true}
      ]
    ],
    [
      'dead row shared across two filters and repeated in one filter through two aliases',
      samplePolicy(
        [
          '  partA: &partA',
          '    - Dockerfile',
          '    - posthog/deleted_alias.py',
          '  partB: &partB',
          '    - Dockerfile',
          '    - posthog/deleted_alias.py',
          '  worker:',
          '    - *partA',
          '    - *partB'
        ].join('\n')
      ),
      [
        {filter: 'partA', row: 'posthog/deleted_alias.py', kind: 'missing', negated: false},
        {filter: 'partB', row: 'posthog/deleted_alias.py', kind: 'missing', negated: false},
        {filter: 'worker', row: 'posthog/deleted_alias.py', kind: 'missing', negated: false},
        {filter: 'worker', row: 'posthog/deleted_alias.py', kind: 'missing', negated: false}
      ]
    ],
    [
      'quoted literal matching the display text of an earlier status row',
      samplePolicy(
        [
          '  worker:',
          '    - added: Dockerfile',
          '    - "added: Dockerfile"'
        ].join('\n')
      ),
      [{filter: 'worker', row: 'added: Dockerfile', kind: 'missing', negated: false}]
    ]
  ])('reports %s', (_label, policyText, expected) => {
    expect(checkPolicyPaths(policyText, sampleTrackedFiles)).toEqual(expected)
  })

  test('formats actionable error messages and points to a tracked guide file', () => {
    const policyText = samplePolicy(
      [
        '  worker:',
        '    - Dockerfile',
        '    - added:',
        '        - manage.py',
        '        - posthog/gone_status.py',
        '    - posthog/gone.py',
        '    - "products/gone/**"',
        '    - "!posthog/gone_veto.py"'
      ].join('\n')
    )
    let message = ''
    try {
      assertPolicyPathsValid(policyText, sampleTrackedFiles)
    } catch (error) {
      message = error instanceof Error ? error.message : String(error)
    }
    const guideRelativePath = '.agents/skills/gating-production-deploys/references/ordered-image-releases.md'

    expect(message).toContain('filters.worker')
    expect(message).not.toContain('manage.py')
    expect(message).toContain("'added: posthog/gone_status.py' (path is not a tracked file, and a directory needs '/**')")
    expect(message).toContain("Replace 'added: posthog/gone_status.py' with the file's new path, or remove it if the code is gone.")
    expect(message).toContain("'posthog/gone.py' (path is not a tracked file, and a directory needs '/**')")
    expect(message).toContain("Replace 'posthog/gone.py' with the file's new path, or remove it if the code is gone.")
    expect(message).toContain("'products/gone/**' (wildcard matches no tracked file)")
    expect(message).toContain("Replace 'products/gone/**' with the code's new path, or remove it if the code is gone.")
    expect(message).toContain("'!posthog/gone_veto.py' (negated path is not a tracked file, and a directory needs '/**')")
    expect(message).toContain(guideRelativePath)
    expect(message).toContain('section "Channel filters and the shared worker base"')
    expect(listTrackedFiles(REPOSITORY_ROOT)).toContain(guideRelativePath)
  })
})
