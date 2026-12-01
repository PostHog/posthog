import { headingsFromMarkdown } from './scoutInstructionsOutline'

describe('headingsFromMarkdown', () => {
    it.each([
        [
            'skips a comment line inside a fenced code block',
            '# Checks\n```bash\n# not a heading\n```\n## After the fence',
            [
                { level: 1, label: 'Checks', slug: 'checks' },
                { level: 2, label: 'After the fence', slug: 'after-the-fence' },
            ],
        ],
        [
            'gives a linked heading the id LemonMarkdown renders, from the link label',
            '## See [the runbook](https://example.com/runbook)',
            [{ level: 2, label: 'See the runbook', slug: 'see-the-runbook' }],
        ],
        [
            'drops a closing run of hashes but keeps a hash that is part of the text',
            '### Using C# ###',
            [{ level: 3, label: 'Using C#', slug: 'using-c' }],
        ],
    ])('%s', (_name, markdown, expected) => {
        expect(headingsFromMarkdown(markdown)).toEqual(expected)
    })
})
