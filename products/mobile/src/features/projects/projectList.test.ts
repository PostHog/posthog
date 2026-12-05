import { recentProjects } from '@/auth/account'
import type { AuthProject } from '@/auth/authStore'

import { filterProjects } from './projectList'

const web: AuthProject = { id: 1, name: 'Web app', organizationId: 'org-a', organizationName: 'Example Co' }
const api: AuthProject = { id: 2, name: 'Public API', organizationId: 'org-a', organizationName: 'Example Co' }
const docs: AuthProject = { id: 3, name: 'Docs site', organizationId: 'org-b', organizationName: 'Sample Labs' }
const projects = [web, api, docs]

describe('projectList', () => {
    test.each<[string, string, AuthProject[]]>([
        ['an empty query returns every project', '', projects],
        ['a whitespace query returns every project', '   ', projects],
        ['matches by project name', 'api', [api]],
        ['matches by organization name', 'example', [web, api]],
        ['ignores case and surrounding spaces', '  WEB ', [web]],
        ['returns nothing when no project matches', 'mobile', []],
    ])('filterProjects: %s', (_name, query, expected) => {
        expect(filterProjects(projects, query)).toEqual(expected)
    })

    test('recents keep the last four distinct accessible projects in visit order', () => {
        const all = [...projects, { ...web, id: 4 }, { ...web, id: 5 }]
        expect(recentProjects(all, [null, 99, 2, 1, 2, 4, 3, 5]).map((project) => project.id)).toEqual([2, 1, 4, 3])
    })
})
