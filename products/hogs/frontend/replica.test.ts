import { chatReferences } from './chatReferences'
import { conversation, type HogSnapshot } from './replica'

jest.mock('lib/api', () => ({}))

const thread = {
    id: 'ask',
    state: 'Sorted',
    messages: [
        {
            id: 'ask',
            author: 'You',
            producer: 'User',
            origin: null,
            text: 'Read this\n\nFile · report.txt (attachment)\nfile contents',
        },
    ],
    outcomes: [{ Task: 'answer' }],
}

function snapshot(column: string, extra = {}): HogSnapshot {
    return {
        revision: 1,
        state: {
            topic: { id: 'hog', name: 'Researcher', mission: 'Study reports' },
            archived: false,
            deleted: false,
            threads: [{ ...thread, messages: [...thread.messages], outcomes: [...thread.outcomes] }],
            tasks: [{ id: 'answer', from_thread: 'ask', assignment: 'ChatAnswer', column, ...extra }],
        },
    }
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

it('places a delegated task on the request, its fact receipt on the reply, and a later routine in time order', () => {
    const hog = snapshot('Done')
    const ask = hog.state.threads[0]
    ask.messages[0] = { ...ask.messages[0], at: '2025-01-01T10:00:00Z' }
    ask.updated_at = '2025-01-01T10:30:00Z'
    ask.outcomes = [{ Task: 'work' }, { Reply: { to: 'User', text: 'Ready' } }]
    hog.state.tasks = [{ id: 'work', title: 'Review the report', column: 'Done' }]
    hog.state.activity = [
        { at: '2025-01-01T10:09:00Z', actor: 'Agent', subject: { Fact: 'finding' }, text: 'Saved a finding' },
    ]
    hog.state.routine_report_runs = [{ event: 'sweep', routine: 'Sweep', threads: [], at: '2025-01-01T10:20:00Z' }]
    const messages = conversation(hog)
    expect(messages.map((message) => message.text)).toEqual([
        'Read this\n\nFile · report.txt',
        'Ready',
        'Sweep ran · nothing new',
    ])
    const references = chatReferences(hog, messages)
    expect(references.get(ask.id)).toEqual([
        { text: 'Review the report', section: 'tasks', item: 'work', task: hog.state.tasks[0] },
    ])
    expect(references.get(messages[1].id)).toEqual([{ text: 'Saved a finding', section: 'facts', item: 'finding' }])
    ask.outcomes.push({ Reply: { to: 'User', text: 'Update', at: '2025-01-01T10:40:00Z', run: 'resume' } })
    expect(conversation(hog).map(({ text, run }) => [text, run])).toEqual([
        ['Read this\n\nFile · report.txt', undefined],
        ['Ready', undefined],
        ['Sweep ran · nothing new', undefined],
        ['Update', 'resume'],
    ])
})
