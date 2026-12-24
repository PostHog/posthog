import type { ListedHealthCheck } from './healthPanelChecks'
import { type HealthPanelFinding, healthIssues } from './healthPanelFindings'

export type HealthPanelSelection =
    | { kind: 'overview' }
    | { kind: 'setup' }
    | { kind: 'finding'; key: string }
    | { kind: 'check'; key: ListedHealthCheck['key'] }

export type ResolvedHealthPanelSelection =
    | { kind: 'overview' }
    | { kind: 'setup' }
    | { kind: 'finding'; key: string; finding: HealthPanelFinding }
    | { kind: 'check'; key: ListedHealthCheck['key']; check: ListedHealthCheck }

export function healthFindingKey(finding: HealthPanelFinding): string {
    return `${finding.code}:${finding.subcode ?? ''}`
}

// A refresh can remove the picked finding or check, so the pick holds only while it is still on the list. Without a
// pick, the panel opens on the most severe issue, because the cause and its fix are what a reader with an issue needs
// first. A note needs no action, so without an issue the panel opens on the overview, which says that nothing needs
// attention.
export function resolveHealthPanelSelection(
    picked: HealthPanelSelection | null,
    findings: HealthPanelFinding[],
    checks: ListedHealthCheck[]
): ResolvedHealthPanelSelection {
    switch (picked?.kind) {
        case 'overview':
        case 'setup':
            return picked
        case 'finding': {
            const finding = findings.find((candidate) => healthFindingKey(candidate) === picked.key)
            if (finding) {
                return { ...picked, finding }
            }
            break
        }
        case 'check': {
            const check = checks.find((candidate) => candidate.key === picked.key)
            if (check) {
                return { ...picked, check }
            }
            break
        }
    }
    const [topIssue] = healthIssues(findings)
    return topIssue ? { kind: 'finding', key: healthFindingKey(topIssue), finding: topIssue } : { kind: 'overview' }
}
