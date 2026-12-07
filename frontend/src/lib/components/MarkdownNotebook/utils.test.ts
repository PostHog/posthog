import { parseMarkdownNotebook } from './markdown'
import { buildHeadingAnchorIds, getSerializableProps } from './utils'

describe('utils', () => {
    describe('getSerializableProps', () => {
        it('preserves a query whose nested filter carries undefined fields, stripping the undefined', () => {
            // A completed person-property filter from the DataTable carries an absent
            // label/group_type_index as `undefined`. The `query` prop has to survive that, or the
            // People table never re-queries when a filter is added.
            const result = getSerializableProps({
                query: {
                    kind: 'DataTableNode',
                    source: {
                        kind: 'ActorsQuery',
                        properties: [
                            { type: 'person', key: 'email', operator: 'exact', value: 'x@y.com', label: undefined },
                        ],
                    },
                },
            })

            expect(result.query).toEqual({
                kind: 'DataTableNode',
                source: {
                    kind: 'ActorsQuery',
                    properties: [{ type: 'person', key: 'email', operator: 'exact', value: 'x@y.com' }],
                },
            })
        })

        it('keeps a fully-serializable filter (e.g. cohort) untouched', () => {
            const query = {
                kind: 'DataTableNode',
                source: {
                    kind: 'ActorsQuery',
                    properties: [{ type: 'cohort', key: 'id', value: 42, operator: 'in' }],
                },
            }

            expect(getSerializableProps({ query }).query).toEqual(query)
        })

        it.each([
            ['undefined', { a: undefined }, {}],
            ['function', { a: () => undefined }, {}],
        ])('omits the key entirely when the value is not serializable (%s)', (_label, attributes, expected) => {
            expect(getSerializableProps(attributes)).toEqual(expected)
        })

        it('preserves primitive, array and nested object props', () => {
            expect(
                getSerializableProps({ id: 'abc', count: 3, enabled: true, items: ['a', 'b'], nested: { x: 1 } })
            ).toEqual({ id: 'abc', count: 3, enabled: true, items: ['a', 'b'], nested: { x: 1 } })
        })

        it('strips undefined nested in an object while keeping its siblings', () => {
            expect(getSerializableProps({ nested: { keep: 'yes', drop: undefined } })).toEqual({
                nested: { keep: 'yes' },
            })
        })
    })

    describe('buildHeadingAnchorIds', () => {
        it.each([
            [
                'slugs the heading text',
                '# Launch plan\n\n## Goals & non-goals',
                ['section-launch-plan', 'section-goals-non-goals'],
            ],
            ['drops inline formatting', '## **Bold** and [a link](https://example.com)', ['section-bold-and-a-link']],
            [
                'ignores blocks that are not headings',
                'Goals\n\n- Goals\n\n## Goals\n\n```\n## Goals\n```',
                ['section-goals'],
            ],
            [
                'numbers duplicates in document order',
                '## Goals\n\n## Goals\n\n## Goals',
                ['section-goals', 'section-goals-1', 'section-goals-2'],
            ],
            [
                'skips a suffix that another heading already owns',
                '## Goals\n\n## Goals 1\n\n## Goals',
                ['section-goals', 'section-goals-1', 'section-goals-2'],
            ],
            ['falls back when the slug is empty', '## 日本語\n\n## 🎉', ['section-untitled', 'section-untitled-1']],
            [
                'includes headings inside columns',
                '<Columns>\n\n<Column>\n\n## Left\n\n</Column>\n\n<Column>\n\n## Right\n\n</Column>\n\n</Columns>',
                ['section-left', 'section-right'],
            ],
        ])('%s', (_label, markdown, expected) => {
            const { nodes } = parseMarkdownNotebook(markdown)
            const anchorIds = buildHeadingAnchorIds(nodes)

            expect([...anchorIds.values()]).toEqual(expected)
            expect([...anchorIds.keys()]).toEqual(
                nodes.filter((node) => node.type === 'heading').map((node) => node.id)
            )
        })
    })
})
