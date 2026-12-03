import {execFileSync} from 'child_process'
import {ChangeStatus, Filter, POLICY_PATH, loadPolicy} from '../src/shared-image'

export const FILTER_RULES_DOC =
  '.agents/skills/gating-production-deploys/references/ordered-image-releases.md (section "Channel filters and the shared worker base")'

const GLOB_CHARACTERS = /[*?[\]{}()\\]/
const VALID_STATUSES = new Set<string>(Object.values(ChangeStatus))

export type PolicyPathIssue =
  | {filter: string; row: string; kind: 'missing' | 'unmatched-wildcard'; negated: boolean}
  | {filter: string; row: string; kind: 'directory'; negated: boolean; suggestedGlob: string}
  | {filter: string; row: string; kind: 'invalid-status'}
  | {filter: string; row: string; kind: 'duplicate'}

interface AtomicFilterItem {
  row: string
  pattern: string
  rawKey: string
}

export function listTrackedFiles(repositoryRoot: string): string[] {
  // Reading from the Git index works in sparse checkouts where only .github is materialized on disk.
  const output = execFileSync('git', ['-C', repositoryRoot, 'ls-files', '-z'], {
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
    env: {...process.env, GIT_NO_LAZY_FETCH: '1'}
  })
  return output.split('\0').filter(Boolean)
}

function classifyUnmatched(
  filter: string,
  row: string,
  positive: string,
  negated: boolean,
  trackedFiles: readonly string[]
): PolicyPathIssue {
  if (GLOB_CHARACTERS.test(positive)) {
    return {filter, row, kind: 'unmatched-wildcard', negated}
  }
  const dir = positive.replace(/^(?:\.\/)+/, '').replace(/\/+$/, '')
  if (dir.length > 0 && trackedFiles.some(file => file.startsWith(`${dir}/`))) {
    const suggestedGlob = `${negated ? '!' : ''}${dir}/**`
    return {filter, row, kind: 'directory', negated, suggestedGlob}
  }
  return {filter, row, kind: 'missing', negated}
}

export function checkPolicyPaths(policyText: string, trackedFiles: readonly string[]): PolicyPathIssue[] {
  const policy = loadPolicy(policyText)
  const trackedSet = new Set(trackedFiles)
  const issues: PolicyPathIssue[] = []
  const atomicByFilter = new Map<string, (AtomicFilterItem | PolicyPathIssue)[]>()
  const batch: Record<string, unknown> = Object.create(null)
  const idByRawKey = new Map<string, string>()
  let nextId = 0

  for (const [filterName, entries] of Object.entries(policy.filters)) {
    const expanded: (AtomicFilterItem | PolicyPathIssue)[] = []
    for (const entry of entries) {
      if (typeof entry === 'string') {
        const rawKey = JSON.stringify(entry)
        if (!idByRawKey.has(rawKey)) {
          const id = `r${nextId++}`
          idByRawKey.set(rawKey, id)
          batch[id] = [entry]
        }
        expanded.push({row: entry, pattern: entry, rawKey})
        continue
      }

      const pairs = Object.entries(entry)
      if (pairs.length === 0) {
        expanded.push({filter: filterName, row: '{}', kind: 'invalid-status'})
        continue
      }
      for (const [qualifier, value] of pairs) {
        const patterns = typeof value === 'string' ? [value] : value
        if (patterns.length === 0) {
          expanded.push({filter: filterName, row: `${qualifier}: []`, kind: 'invalid-status'})
          continue
        }
        for (const pattern of patterns) {
          // Object.fromEntries keeps prototype-named keys such as __proto__ as own enumerable properties.
          const raw = Object.fromEntries([[qualifier, pattern]])
          const rawKey = JSON.stringify(raw)
          if (!idByRawKey.has(rawKey)) {
            const id = `r${nextId++}`
            idByRawKey.set(rawKey, id)
            batch[id] = [raw]
          }
          expanded.push({row: `${qualifier}: ${pattern}`, pattern, rawKey})
        }
      }
    }
    atomicByFilter.set(filterName, expanded)
  }

  // Compile every unique pattern once through the action's Filter so status and negation parsing cannot diverge.
  const compiled = nextId > 0 ? new Filter(JSON.stringify(batch)).rules : {}
  const matchCache = new Map<string, boolean>()

  for (const [filterName, expanded] of atomicByFilter.entries()) {
    const seen = new Set<string>()
    for (const item of expanded) {
      if ('kind' in item) {
        issues.push(item)
        continue
      }
      const id = idByRawKey.get(item.rawKey)!
      const rule = compiled[id][0]
      const dedupeKey =
        rule.status === undefined
          ? `pattern:${item.pattern}`
          : `status:${[...new Set(rule.status)].sort().join('|')}:${item.pattern}`
      if (seen.has(dedupeKey)) {
        issues.push({filter: filterName, row: item.row, kind: 'duplicate'})
        continue
      }
      seen.add(dedupeKey)

      if (rule.status !== undefined && (rule.status.length === 0 || rule.status.some(s => !VALID_STATUSES.has(s)))) {
        issues.push({filter: filterName, row: item.row, kind: 'invalid-status'})
        continue
      }

      const positive = rule.negated ? item.pattern.slice(1) : item.pattern
      let matched = matchCache.get(item.pattern)
      if (matched === undefined) {
        matched = (trackedSet.has(positive) && rule.isMatch(positive)) || trackedFiles.some(file => rule.isMatch(file))
        matchCache.set(item.pattern, matched)
      }
      if (!matched) {
        issues.push(classifyUnmatched(filterName, item.row, positive, rule.negated, trackedFiles))
      }
    }
  }

  return issues
}

export function formatPolicyPathIssues(issues: readonly PolicyPathIssue[], policyPath = POLICY_PATH): string {
  const lines = issues.map(issue => {
    switch (issue.kind) {
      case 'missing': {
        const prefix = issue.negated ? 'negated ' : ''
        return `- filters.${issue.filter}: '${issue.row}' (${prefix}path is not a tracked file). Replace the row with the file's new path, or delete it if the code is gone.`
      }
      case 'directory': {
        const prefix = issue.negated ? 'negated ' : ''
        return `- filters.${issue.filter}: '${issue.row}' (${prefix}plain path names a directory, not a tracked file). Replace the row with '${issue.suggestedGlob}' or specific tracked files, or delete it if the code is gone.`
      }
      case 'unmatched-wildcard': {
        const prefix = issue.negated ? 'negated ' : ''
        return `- filters.${issue.filter}: '${issue.row}' (${prefix}wildcard matches no tracked file). Replace the pattern with the code's new path, or delete it if the code is gone.`
      }
      case 'invalid-status':
        return `- filters.${issue.filter}: '${issue.row}' (empty or unsupported status mapping). Replace the row with a valid status and path, or delete it.`
      case 'duplicate':
        return `- filters.${issue.filter}: '${issue.row}' (duplicate row after YAML aliases are resolved). Remove the duplicate row or redundant alias.`
    }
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
