import {readFileSync} from 'fs'
import * as path from 'path'
import {POLICY_PATH} from '../src/shared-image'
import {
  FILTER_RULES_DOC,
  PolicyPathIssue,
  assertPolicyPathsValid,
  checkPolicyPaths,
  listTrackedFiles
} from './shared-image-policy-paths'

const sampleTrackedFiles = [
  '.dockerignore',
  'Dockerfile',
  'posthog/settings/web.py',
  'posthog/models/team.py',
  'posthog/models/user.py',
  'posthog/api/capture.py',
  'posthog/api/embedding_worker.py',
  'posthog/migrations/0001_initial.py',
  'products/worker/backend/tasks.py',
  'products/worker/backend/tests/test_tasks.py'
]

function samplePolicy(filtersBlock: string, channelFilter = 'worker'): string {
  return [
    'version: 1',
    'filters:',
    filtersBlock,
    'images:',
    '  posthog-cloud:',
    '    channels:',
    '      worker:',
    '        repository: posthog-temporal-workers/worker',
    `        filter: ${channelFilter}`
  ].join('\n')
}

describe('shared-image policy paths', () => {
  test('every committed policy filter row matches tracked files without duplicates', () => {
    const repositoryRoot = path.join(__dirname, '../../../..')
    const policyText = readFileSync(path.join(repositoryRoot, POLICY_PATH), 'utf8')
    const trackedFiles = listTrackedFiles(repositoryRoot)
    expect(trackedFiles.length).toBeGreaterThan(0)
    assertPolicyPathsValid(policyText, trackedFiles, POLICY_PATH)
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
      'missing plain file path',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - posthog/deleted_file.py'
        ].join('\n')
      ),
      [{filter: 'worker', row: 'posthog/deleted_file.py', kind: 'missing', negated: false}]
    ],
    [
      'plain directory paths without glob, with trailing slash, leading dot-slash, or negation',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - posthog/settings',
          '    - posthog/settings/',
          '    - ./posthog/settings',
          '    - "!posthog/settings/"'
        ].join('\n')
      ),
      [
        {
          filter: 'worker',
          row: 'posthog/settings',
          kind: 'directory',
          negated: false,
          suggestedGlob: 'posthog/settings/**'
        },
        {
          filter: 'worker',
          row: 'posthog/settings/',
          kind: 'directory',
          negated: false,
          suggestedGlob: 'posthog/settings/**'
        },
        {
          filter: 'worker',
          row: './posthog/settings',
          kind: 'directory',
          negated: false,
          suggestedGlob: 'posthog/settings/**'
        },
        {
          filter: 'worker',
          row: '!posthog/settings/',
          kind: 'directory',
          negated: true,
          suggestedGlob: '!posthog/settings/**'
        }
      ]
    ],
    [
      'unmatched wildcard pattern',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - "products/gone/backend/**"'
        ].join('\n')
      ),
      [{filter: 'worker', row: 'products/gone/backend/**', kind: 'unmatched-wildcard', negated: false}]
    ],
    [
      'unmatched brace and bracket patterns',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - "posthog/api/{missing_a,missing_b}.py"',
          '    - "posthog/migrations/[a-z]_none.py"'
        ].join('\n')
      ),
      [
        {filter: 'worker', row: 'posthog/api/{missing_a,missing_b}.py', kind: 'unmatched-wildcard', negated: false},
        {filter: 'worker', row: 'posthog/migrations/[a-z]_none.py', kind: 'unmatched-wildcard', negated: false}
      ]
    ],
    [
      'negated missing plain file path',
      samplePolicy(
        [
          '  worker:',
          '    - "products/worker/backend/**"',
          '    - "!products/worker/backend/old_helper.py"'
        ].join('\n')
      ),
      [{filter: 'worker', row: '!products/worker/backend/old_helper.py', kind: 'missing', negated: true}]
    ],
    [
      'negated unmatched wildcard pattern',
      samplePolicy(
        [
          '  worker:',
          '    - "products/worker/backend/**"',
          '    - "!products/worker/backend/fixtures/**"'
        ].join('\n')
      ),
      [{filter: 'worker', row: '!products/worker/backend/fixtures/**', kind: 'unmatched-wildcard', negated: true}]
    ],
    [
      'duplicate row inside one filter',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - Dockerfile'
        ].join('\n')
      ),
      [{filter: 'worker', row: 'Dockerfile', kind: 'duplicate'}]
    ],
    [
      'duplicate row introduced through a YAML alias included twice',
      samplePolicy(
        [
          '  base: &base',
          '    - Dockerfile',
          '  worker:',
          '    - *base',
          '    - *base'
        ].join('\n')
      ),
      [{filter: 'worker', row: 'Dockerfile', kind: 'duplicate'}]
    ],
    [
      'duplicate row introduced through overlapping nested YAML aliases',
      samplePolicy(
        [
          '  base: &base',
          '    - Dockerfile',
          '  partA: &partA',
          '    - *base',
          '    - posthog/models/team.py',
          '  partB: &partB',
          '    - *base',
          '    - posthog/models/user.py',
          '  worker:',
          '    - *partA',
          '    - *partB'
        ].join('\n')
      ),
      [{filter: 'worker', row: 'Dockerfile', kind: 'duplicate'}]
    ],
    [
      'missing and duplicate rows inside status mappings',
      samplePolicy(
        [
          '  worker:',
          '    - Dockerfile',
          '    - added|modified: posthog/models/team.py',
          '    - modified|added:',
          '        - posthog/models/team.py',
          '        - posthog/missing_status.py',
          '    - deleted: "!posthog/missing_veto.py"'
        ].join('\n')
      ),
      [
        {filter: 'worker', row: 'modified|added: posthog/models/team.py', kind: 'duplicate'},
        {filter: 'worker', row: 'modified|added: posthog/missing_status.py', kind: 'missing', negated: false},
        {filter: 'worker', row: 'deleted: !posthog/missing_veto.py', kind: 'missing', negated: true}
      ]
    ],
    [
      'dead status mappings accepted on an unbound filter',
      samplePolicy(
        [
          '  unbound:',
          '    - {}',
          '    - added: []',
          '    - "": Dockerfile',
          '    - changed: Dockerfile',
          '    - __proto__: Dockerfile',
          '  worker:',
          '    - Dockerfile'
        ].join('\n')
      ),
      [
        {filter: 'unbound', row: '{}', kind: 'invalid-status'},
        {filter: 'unbound', row: 'added: []', kind: 'invalid-status'},
        {filter: 'unbound', row: ': Dockerfile', kind: 'invalid-status'},
        {filter: 'unbound', row: 'changed: Dockerfile', kind: 'invalid-status'},
        {filter: 'unbound', row: '__proto__: Dockerfile', kind: 'invalid-status'}
      ]
    ]
  ])('reports %s', (_label, policyText, expected) => {
    expect(checkPolicyPaths(policyText, sampleTrackedFiles)).toEqual(expected)
  })

  test('formats actionable error messages naming filter, row, problem, remediation, and rules doc', () => {
    const policyText = samplePolicy(
      [
        '  unbound:',
        '    - changed: Dockerfile',
        '  worker:',
        '    - Dockerfile',
        '    - Dockerfile',
        '    - posthog/settings/',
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
    expect(message).toContain('filters.unbound')
    expect(message).toContain("'changed: Dockerfile' (empty or unsupported status mapping)")
    expect(message).toContain('filters.worker')
    expect(message).toContain("'Dockerfile' (duplicate row after YAML aliases are resolved)")
    expect(message).toContain('Remove the duplicate row or redundant alias.')
    expect(message).toContain("'posthog/settings/' (plain path names a directory, not a tracked file)")
    expect(message).toContain("Replace the row with 'posthog/settings/**' or specific tracked files, or delete it if the code is gone.")
    expect(message).toContain("'posthog/gone.py' (path is not a tracked file)")
    expect(message).toContain("Replace the row with the file's new path, or delete it if the code is gone.")
    expect(message).toContain("'products/gone/**' (wildcard matches no tracked file)")
    expect(message).toContain("'!posthog/gone_veto.py' (negated path is not a tracked file)")
    expect(message).toContain(FILTER_RULES_DOC)
  })
})
