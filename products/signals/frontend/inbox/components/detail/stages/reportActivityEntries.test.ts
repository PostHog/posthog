import { SignalReportArtefact } from '../../../types'
import { reportActivityEntries } from './reportActivityEntries'

describe('reportActivityEntries', () => {
    const person = { id: 1, uuid: 'u1', distinct_id: 'd1', first_name: 'Ada', email: 'ada@example.com' }
    const artefact = (
        overrides: Partial<SignalReportArtefact> & { actor_agent?: string | null }
    ): SignalReportArtefact =>
        ({
            id: 'a1',
            type: 'note',
            content: { note: 'Looked into it.' },
            created_at: '2026-01-01T00:00:00Z',
            created_by: person,
            actor_kind: 'user',
            ...overrides,
        }) as SignalReportArtefact

    it.each([
        ['a person', artefact({}), { kind: 'person', name: 'Ada', email: 'ada@example.com' }],
        [
            "a person's external agent",
            artefact({ actor_kind: 'agent', actor_agent: 'codex' }),
            { kind: 'agent', name: 'codex' },
        ],
        [
            'an external agent claim',
            artefact({
                type: 'work_claim',
                content: { display_name: "Ada's Codex" },
                actor_kind: 'agent',
                actor_agent: 'codex',
            }),
            { kind: 'agent', name: "Ada's Codex" },
        ],
    ])('attributes an entry written by %s', (_name, written, actor) => {
        expect(reportActivityEntries({ monitoring_started_at: null }, [written])[0].actor).toEqual(actor)
    })

    it('describes a pull request artefact as a link, not as opening it', () => {
        const [entry] = reportActivityEntries({ monitoring_started_at: null }, [
            artefact({ type: 'pull_request', content: { url: 'https://github.com/example/repo/pull/7' } }),
        ])
        expect(entry.action).toEqual('linked pull request')
    })
})
