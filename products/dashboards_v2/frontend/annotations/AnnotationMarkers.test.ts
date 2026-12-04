import { clusterByBucket } from './AnnotationMarkers'

const at = (id: number, date: string): { id: number; date: string; content: string; scope: 'project' } => ({
    id,
    date,
    content: `a${id}`,
    scope: 'project',
})

describe('clusterByBucket', () => {
    it('puts each annotation in the bucket it falls in, including the last, and drops ones outside the range', () => {
        const labels = ['2026-11-01', '2026-11-02', '2026-11-03']
        const clusters = clusterByBucket(
            labels,
            [
                at(1, '2026-10-31T23:00:00Z'),
                at(2, '2026-11-01T10:00:00Z'),
                at(3, '2026-11-01T20:00:00Z'),
                at(4, '2026-11-03T12:00:00Z'),
                at(5, '2026-11-04T00:00:00Z'),
            ],
            'UTC'
        )
        expect(clusters.map((c) => [c.index, c.annotations.map((a) => a.id)])).toEqual([
            [0, [2, 3]],
            [2, [4]],
        ])
    })

    it('reads date-only labels as days in the project timezone', () => {
        // 20:00 on Nov 1 in Los Angeles is already Nov 2 in UTC.
        const clusters = clusterByBucket(
            ['2026-11-01', '2026-11-02'],
            [at(1, '2026-11-02T04:00:00Z')],
            'America/Los_Angeles'
        )
        expect(clusters.map((c) => c.index)).toEqual([0])
    })
})
