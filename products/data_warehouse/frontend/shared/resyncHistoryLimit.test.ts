import { ExternalDataSourceSchema } from '~/types'

import { resyncHistoryLimitNote } from './resyncHistoryLimit'

const schema = (name: string, days: number | null): ExternalDataSourceSchema =>
    ({ id: name, name, label: null, resync_history_limit_days: days }) as ExternalDataSourceSchema

describe('resyncHistoryLimitNote', () => {
    test.each([
        ['no limited table', [schema('cohorts', null)], ''],
        [
            'one limited table',
            [schema('events', 30)],
            "A resync re-imports only the last 30 days of this table. Rows older than that are deleted and can't be imported again.",
        ],
        [
            'a limited table among others',
            [schema('events', 30), schema('cohorts', null), schema('daily', 1)],
            "Some tables re-import only recent history: events (last 30 days), daily (last 1 day). Older rows in these tables are deleted and can't be imported again.",
        ],
    ])('%s', (_name, schemas, expected) => {
        // pluralize joins the number and the unit with a non-breaking space.
        expect(resyncHistoryLimitNote(schemas).replace(/\u00a0/g, ' ')).toEqual(expected)
    })
})
