import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { urls } from 'scenes/urls'

export type TemplateSection = 'transactional' | 'broadcasts' | 'workflows'

export function templateSectionFor(pathname: string): TemplateSection {
    const path = removeProjectIdIfPresent(pathname)
    if (path.startsWith('/transactional/')) {
        return 'transactional'
    }
    if (path.startsWith('/broadcasts/')) {
        return 'broadcasts'
    }
    return 'workflows'
}

export function templateUrlInSection(id: string, section: TemplateSection): string {
    if (section === 'transactional') {
        return urls.transactionalTemplate(id)
    }
    if (section === 'broadcasts') {
        return urls.broadcastsTemplate(id)
    }
    return urls.workflowsLibraryTemplate(id)
}

export function templateLibraryUrl(section: TemplateSection): string {
    if (section === 'transactional') {
        return urls.transactional('library')
    }
    if (section === 'broadcasts') {
        return urls.broadcasts('library')
    }
    return urls.workflows('library')
}
