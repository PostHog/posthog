import type { CheckAnswer } from '../../../apps/get-started-card'
import type { HomeSetup } from '../../../apps/home-data'
import type { HomeLoad } from '../home-data-client'

export type SetupPath = 'github' | 'coding_agent' | 'site_builder' | 'data_source'

export interface SetupLayout {
    lead: SetupPath | null
    others: SetupPath[]
}

// When the client only may have a shell, or there is no pull request to offer, no path is clearly first, so none is
// folded away.
export function setupLayout(setup: Pick<HomeSetup, 'shell_access' | 'github'>): SetupLayout {
    const github: SetupPath[] = setup.github.state === 'unavailable' ? [] : ['github']
    if (setup.shell_access === 'yes') {
        return { lead: 'coding_agent', others: [...github, 'site_builder', 'data_source'] }
    }
    if (setup.shell_access === 'no' && github.length > 0) {
        return { lead: 'github', others: ['site_builder', 'coding_agent', 'data_source'] }
    }
    return { lead: null, others: [...github, 'site_builder', 'coding_agent', 'data_source'] }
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
