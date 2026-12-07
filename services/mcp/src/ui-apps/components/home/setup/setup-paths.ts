import type { CheckAnswer } from '../../../apps/get-started-card'
import type { HomeSetup } from '../../../apps/home-data'
import type { HomeLoad } from '../home-data-client'

export type SetupPath = 'github' | 'coding_agent' | 'site_builder' | 'data_source' | 'by_hand'

// A host that only may have a shell might not run the install prompt, so the coding agent leads only on a host that has
// one. Either host can still be sent the prompt.
export function setupPaths(setup: Pick<HomeSetup, 'shell_access' | 'github'>): SetupPath[] {
    const github: SetupPath[] = setup.github.state === 'unavailable' ? [] : ['github']
    const lead: SetupPath[] =
        setup.shell_access === 'yes'
            ? ['coding_agent', ...github, 'site_builder']
            : [...github, 'site_builder', 'coding_agent']
    return [...lead, 'data_source', 'by_hand']
}

export function sendsPromptHere(shellAccess: HomeSetup['shell_access']): boolean {
    return shellAccess !== 'no'
}

export function firstEventAnswer(outcome: HomeLoad): CheckAnswer {
    switch (outcome.state) {
        case 'loaded': {
            const { project_id, has_events } = outcome.data
            return { card: has_events === null ? null : { project_id, has_events } }
        }
        case 'unavailable':
        case 'unsupported':
            return { unsupported: true }
        case 'failed':
            return { card: null }
    }
}
