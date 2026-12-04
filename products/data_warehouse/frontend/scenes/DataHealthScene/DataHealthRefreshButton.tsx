import { useActions, useValues } from 'kea'

import { IconRefresh } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { dataHealthSceneLogic } from './dataHealthSceneLogic'

// pinned: the data-attr value in this file feeds autocapture and dashboards, so renaming it breaks both.

export function DataHealthRefreshButton(): JSX.Element {
    const { refreshing } = useValues(dataHealthSceneLogic)
    const { refresh } = useActions(dataHealthSceneLogic)

    return (
        <Button variant="outline" onClick={refresh} loading={refreshing} data-attr="data-health-refresh">
            <IconRefresh />
            Refresh
        </Button>
    )
}
