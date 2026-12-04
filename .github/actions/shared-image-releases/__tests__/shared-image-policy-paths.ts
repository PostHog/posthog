import {execFileSync} from 'child_process'
import {Filter, POLICY_PATH, loadPolicy} from '../src/shared-image'

const FILTER_RULES_DOC =
  '.agents/skills/gating-production-deploys/references/ordered-image-releases.md (section "Channel filters and the shared worker base")'

const GLOB_CHARACTERS = /[*?[\]{}()\\]/

export interface PolicyPathIssue {
  filter: string
  row: string
  kind: 'missing' | 'unmatched-wildcard'
  negated: boolean
}

interface CompiledPattern {
  negated: boolean
  unmatchedKind?: 'missing' | 'unmatched-wildcard'
}

export function listTrackedFiles(repositoryRoot: string): string[] {
  // Reading from the Git index works in sparse checkouts where only .github is materialized on disk.
  const output = execFileSync('git', ['-C', repositoryRoot, 'ls-files', '-z'], {
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024
  })
  return output.split('\0').filter(Boolean)
}

export function checkPolicyPaths(policyText: string, trackedFiles: readonly string[]): PolicyPathIssue[] {
  const policy = loadPolicy(policyText)
  const trackedSet = new Set(trackedFiles)
  const patternCache = new Map<string, CompiledPattern>()
  const issues: PolicyPathIssue[] = []

  const evaluate = (pattern: string): CompiledPattern => {
    const cached = patternCache.get(pattern)
    if (cached !== undefined) return cached
    const [rule] = new Filter(JSON.stringify({row: [pattern]})).rules.row
    const positive = rule.negated ? pattern.slice(1) : pattern
    const matched =
      (trackedSet.has(positive) && rule.isMatch(positive)) || trackedFiles.some(file => rule.isMatch(file))
    const result: CompiledPattern = {
      negated: rule.negated,
      unmatchedKind: matched ? undefined : GLOB_CHARACTERS.test(positive) ? 'unmatched-wildcard' : 'missing'
    }
    patternCache.set(pattern, result)
    return result
  }

  for (const [filterName, entries] of Object.entries(policy.filters)) {
    const checkedRows = new Set<string>()
    for (const entry of entries) {
      const rows =
        typeof entry === 'string'
          ? [{row: entry, pattern: entry}]
          : Object.entries(entry).flatMap(([qualifier, value]) => {
              const patterns = typeof value === 'string' ? [value] : value
              return patterns.map(pattern => ({row: `${qualifier}: ${pattern}`, pattern}))
            })

      for (const {row, pattern} of rows) {
        if (checkedRows.has(row)) continue
        checkedRows.add(row)
        const {negated, unmatchedKind} = evaluate(pattern)
        if (unmatchedKind !== undefined) {
          issues.push({filter: filterName, row, kind: unmatchedKind, negated})
        }
      }
    }
  }

  return issues
}

function formatPolicyPathIssues(issues: readonly PolicyPathIssue[]): string {
  const lines = issues.map(issue => {
    const prefix = issue.negated ? 'negated ' : ''
    if (issue.kind === 'missing') {
      return `- filters.${issue.filter}: '${issue.row}' (${prefix}path is not a tracked file, and a directory needs '/**'). Replace '${issue.row}' with the file's new path, or remove it if the code is gone.`
    }
    return `- filters.${issue.filter}: '${issue.row}' (${prefix}wildcard matches no tracked file). Replace '${issue.row}' with the code's new path, or remove it if the code is gone.`
  })
  return [
    `Found ${issues.length} policy filter path issue(s) in ${POLICY_PATH}:`,
    ...lines,
    `Filter rules: ${FILTER_RULES_DOC}.`
  ].join('\n')
}

export function assertPolicyPathsValid(policyText: string, trackedFiles: readonly string[]): void {
  const issues = checkPolicyPaths(policyText, trackedFiles)
  if (issues.length > 0) {
    throw new Error(formatPolicyPathIssues(issues))
  }
}
