import { useActions, useValues } from 'kea'

import { DateFilter } from 'lib/components/DateFilter/DateFilter'

import { shellScopeLogic } from './shellScopeLogic'

export function ShellDateRangeHost(): JSX.Element {
    const { dateFrom, dateTo } = useValues(shellScopeLogic)
    const { setDateRange } = useActions(shellScopeLogic)

    return <DateFilter dateFrom={dateFrom} dateTo={dateTo} onChange={setDateRange} size="small" quill={false} />
}
