import { chatReferences } from './chatReferences'
import type { HogSnapshotApi, HogTaskApi } from './generated/api.schemas'
import { hogMessage, hogSnapshot, hogState, hogTask, hogThread } from './hogTestFixtures'
import { conversation } from './replica'

jest.mock('lib/api', () => ({}))

function snapshot(column: HogTaskApi['column'], extra: Partial<HogTaskApi> = {}): HogSnapshotApi {
    return hogSnapshot(
        hogState({
            topic: { name: 'Researcher', mission: 'Study reports' },
            threads: [
                hogThread('ask', {
                    state: 'Sorted',
                    messages: [
                        hogMessage('ask', { text: 'Read this\n\nFile · report.txt (attachment)\nfile contents' }),
                    ],
                    outcomes: [{ Task: 'answer' }],
                }),
            ],
            tasks: [hogTask('answer', { from_thread: 'ask', assignment: 'ChatAnswer', column, ...extra })],
        })
    )
}

it('shows the attachment label and a pending reply only while the linked chat task has a live run', () => {
    const hog = snapshot('InProgress')
    expect(conversation(hog)).toEqual([
        expect.objectContaining({ text: 'Read this\n\nFile · report.txt', waiting: false }),
    ])
    hog.live = { threads: [], tasks: ['answer'] }
    expect(conversation(hog)).toEqual([
        expect.objectContaining({ text: 'Read this\n\nFile · report.txt', waiting: true }),
    ])
})

it('shows the linked task question until the Hog replies', () => {
    const hog = snapshot('NeedsYou', { input_question: 'Which section?' })
    expect(conversation(hog).at(-1)).toMatchObject({ text: 'Which section?', waiting: false })
    hog.state.threads[0].outcomes.push({ Reply: { to: 'User', text: 'Finished' } })
    expect(conversation(hog).map((message) => message.text)).toEqual(['Read this\n\nFile · report.txt', 'Finished'])
})

it('places a delegated task on the request, its fact receipt on the reply, and a later reply with its run', () => {
    const hog = snapshot('Done')
    const ask = hog.state.threads[0]
    ask.messages[0] = { ...ask.messages[0], at: '2025-01-01T10:00:00Z' }
    ask.updated_at = '2025-01-01T10:30:00Z'
    ask.outcomes = [{ Task: 'work' }, { Reply: { to: 'User', text: 'Ready' } }]
    hog.state.tasks = [hogTask('work', { title: 'Review the report', column: 'Done' })]
    hog.state.activity = [
        { at: '2025-01-01T10:09:00Z', actor: 'Agent', subject: { Fact: 'finding' }, text: 'Saved a finding' },
    ]
    const messages = conversation(hog)
    expect(messages.map((message) => message.text)).toEqual(['Read this\n\nFile · report.txt', 'Ready'])
    const references = chatReferences(hog, messages)
    expect(references.get(ask.id)).toEqual([
        { text: 'Review the report', section: 'tasks', item: 'work', task: hog.state.tasks[0] },
    ])
    expect(references.get(messages[1].id)).toEqual([{ text: 'Saved a finding', section: 'facts', item: 'finding' }])
    ask.outcomes.push({ Reply: { to: 'User', text: 'Update', at: '2025-01-01T10:40:00Z', run: 'resume' } })
    expect(conversation(hog).map(({ text, run }) => [text, run])).toEqual([
        ['Read this\n\nFile · report.txt', undefined],
        ['Ready', undefined],
        ['Update', 'resume'],
    ])
    hog.state.activity[0].text = 'Learned “Saved a finding about the upload page”.'
    ask.outcomes.splice(1, 0, {
        Reply: { to: 'User', text: 'Learned “Saved a finding about…', system: true, at: '2025-01-01T10:09:00Z' },
    })
    const noticed = conversation(hog)
    expect(noticed.map(({ text }) => text)).toEqual([
        'Read this\n\nFile · report.txt',
        'Ready',
        'Learned “Saved a finding about…',
        'Update',
    ])
    expect([...chatReferences(hog, noticed).values()].flat()).toEqual([expect.objectContaining({ section: 'tasks' })])
})
