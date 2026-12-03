import {execFileSync} from 'child_process'
import {Filter, POLICY_PATH, loadPolicy} from '../src/shared-image'

const FILTER_RULES_DOC =
  '.agents/skills/gating-production-deploys/references/ordered-image-releases.md (section "Channel filters and the shared worker base")'

const GLOB_CHARACTERS = /[*?[\]{}()\\]/

export type PolicyPathIssue =
  | {filter: string; row: string; kind: 'missing' | 'unmatched-wildcard'; negated: boolean}
  | {filter: string; row: string; kind: 'duplicate'}

interface CompiledRow {
  statusKey?: string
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
  const ruleCache = new Map<string, CompiledRow>()
  const issues: PolicyPathIssue[] = []

  const evaluate = (raw: string | {[qualifier: string]: string}, pattern: string): CompiledRow => {
    const cacheKey = JSON.stringify(raw)
    const cached = ruleCache.get(cacheKey)
    if (cached !== undefined) return cached
    const [rule] = new Filter(JSON.stringify({row: [raw]})).rules.row
    const positive = rule.negated ? pattern.slice(1) : pattern
    const matched =
      (trackedSet.has(positive) && rule.isMatch(positive)) || trackedFiles.some(file => rule.isMatch(file))
    const statusKey = rule.status === undefined ? undefined : [...new Set(rule.status)].sort().join('|')
    const result: CompiledRow = {
      statusKey,
      negated: rule.negated,
      unmatchedKind: matched ? undefined : GLOB_CHARACTERS.test(positive) ? 'unmatched-wildcard' : 'missing'
    }
    ruleCache.set(cacheKey, result)
    return result
  }

  for (const [filterName, entries] of Object.entries(policy.filters)) {
    const seen = new Set<string>()
    for (const entry of entries) {
      const rows: {row: string; pattern: string; raw: string | {[qualifier: string]: string}}[] =
        typeof entry === 'string'
          ? [{row: entry, pattern: entry, raw: entry}]
          : Object.entries(entry).flatMap(([qualifier, value]) => {
              const patterns = typeof value === 'string' ? [value] : value
              return patterns.map(pattern => ({
                row: `${qualifier}: ${pattern}`,
                pattern,
                raw: {[qualifier]: pattern}
              }))
            })

      for (const {row, pattern, raw} of rows) {
        const {statusKey, negated, unmatchedKind} = evaluate(raw, pattern)
        const dedupeKey = statusKey !== undefined ? `status:${statusKey}:${pattern}` : `pattern:${pattern}`
        if (seen.has(dedupeKey)) {
          issues.push({filter: filterName, row, kind: 'duplicate'})
          continue
        }
        seen.add(dedupeKey)
        if (unmatchedKind !== undefined) {
          issues.push({filter: filterName, row, kind: unmatchedKind, negated})
        }
      }
    }
  }

  return issues
}

function formatPolicyPathIssues(issues: readonly PolicyPathIssue[], policyPath = POLICY_PATH): string {
  const lines = issues.map(issue => {
    if (issue.kind === 'duplicate') {
      return `- filters.${issue.filter}: '${issue.row}' (duplicate pattern after YAML aliases are resolved). Remove '${issue.row}', or remove a repeated alias only if every other row it brings is still covered.`
    }
    const prefix = issue.negated ? 'negated ' : ''
    if (issue.kind === 'missing') {
      return `- filters.${issue.filter}: '${issue.row}' (${prefix}path is not a tracked file, and a directory needs '/**'). Replace '${issue.row}' with the file's new path, or remove it if the code is gone.`
    }
    return `- filters.${issue.filter}: '${issue.row}' (${prefix}wildcard matches no tracked file). Replace '${issue.row}' with the code's new path, or remove it if the code is gone.`
  })
  return [
    `Found ${issues.length} policy filter path issue(s) in ${policyPath}:`,
    ...lines,
    `Filter rules: ${FILTER_RULES_DOC}.`
  ].join('\n')
}

export function assertPolicyPathsValid(
  policyText: string,
  trackedFiles: readonly string[],
  policyPath = POLICY_PATH
): void {
  const issues = checkPolicyPaths(policyText, trackedFiles)
  if (issues.length > 0) {
    throw new Error(formatPolicyPathIssues(issues, policyPath))
  }
}
