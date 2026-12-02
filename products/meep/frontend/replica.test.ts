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
            threads: [thread],
            tasks: [{ id: 'answer', from_thread: 'ask', assignment: 'ChatAnswer', column, ...extra }],
        },
    }
}

it('shows the attachment label and pending reply while a linked chat task runs', () => {
    expect(conversation(snapshot('InProgress'))).toEqual([
        expect.objectContaining({ text: 'Read this\n\nFile · report.txt', waiting: true }),
    ])
})

it('shows the linked task question until the Hog replies', () => {
    const hog = snapshot('NeedsYou', { input_question: 'Which section?' })
    expect(conversation(hog).at(-1)).toMatchObject({ text: 'Which section?', waiting: false })
    hog.state.threads[0].outcomes.push({ Reply: { to: 'User', text: 'Finished' } })
    expect(conversation(hog).map((message) => message.text)).toEqual(['Read this\n\nFile · report.txt', 'Finished'])
})
