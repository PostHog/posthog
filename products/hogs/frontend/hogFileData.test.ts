import { hogFileContentUrl, hogFileRevision, readHogFile } from './hogFileData'

describe('Hog file previews', () => {
    const rows = [{ fruit: 'pear', count: 3 }, { fruit: 'fig' }]

    it.each([
        { structuredContent: { results: rows } },
        { content: [{ type: 'text', text: JSON.stringify({ results: rows }) }] },
    ])('shows the data inside a routine tool result', (envelope) => {
        expect(readHogFile('Routine results/weekly/report.json', JSON.stringify(envelope)).table).toEqual([
            ['count', 'fruit'],
            ['3', 'pear'],
            ['', 'fig'],
        ])
    })

    it('keeps prose from a routine readable as a report', () => {
        const envelope = {
            content: [
                { type: 'text', text: 'First note' },
                { type: 'text', text: 'Second note' },
            ],
        }
        expect(readHogFile('Routine results/weekly/report.json', JSON.stringify(envelope)).report).toBe(
            'First note\n\nSecond note'
        )
    })
})

describe('file revision links', () => {
    it('requests a pinned topic revision for the preview and composer while artifacts keep their immutable URL', () => {
        const revision = hogFileRevision('42')
        expect(hogFileContentUrl({ url: '/topic/files/report.csv/' }, revision)).toBe(
            '/topic/files/report.csv/?revision=42'
        )
        expect(hogFileContentUrl({ url: '/topic/artifacts/report/', artifact: {} }, revision)).toBe(
            '/topic/artifacts/report/'
        )
        expect(hogFileContentUrl({ url: '/topic/files/report.csv/' }, hogFileRevision('42&latest=1'))).toBe(
            '/topic/files/report.csv/'
        )
    })
})
