import { useValues } from 'kea'

import { Skeleton } from '@posthog/quill'

import { WarehouseStatStrip } from '../WarehouseConsole/WarehouseStatStrip'
import { WarehouseStatTile } from '../WarehouseConsole/WarehouseStatTile'
import { ENDPOINTS_LIMIT, dataHealthSceneLogic } from './dataHealthSceneLogic'
import { SIGNAL_COPY } from './dataHealthSignalCopy'

// pinned: the data-attr values in this file feed autocapture and dashboards, so renaming them breaks both.

/** One tile for each signal, with the number of failing items. */
export function DataHealthStats(): JSX.Element {
    const { signals } = useValues(dataHealthSceneLogic)

    return (
        <WarehouseStatStrip maxColumns={signals.length === 4 ? 4 : 2} data-attr="data-health-stats">
            {signals.map((signal) => {
                const { label } = SIGNAL_COPY[signal.key]
                const dataAttr = `data-health-stat-${signal.key}`
                if (signal.error) {
                    return (
                        <WarehouseStatTile
                            key={signal.key}
                            label={label}
                            value="-"
                            detail={signal.error === 'forbidden' ? 'No access' : "Couldn't load"}
                            data-attr={dataAttr}
                        />
                    )
                }
                if (signal.rows === null) {
                    return <Skeleton key={signal.key} className="h-24 w-full" />
                }
                const failing = signal.rows.length
                return (
                    <WarehouseStatTile
                        key={signal.key}
                        label={label}
                        value={String(failing)}
                        detail={failing === 0 ? 'All healthy' : 'Failing'}
                        note={signal.truncated ? `Checked the first ${ENDPOINTS_LIMIT} active endpoints` : undefined}
                        tone={failing > 0 ? 'danger' : 'default'}
                        data-attr={dataAttr}
                    />
                )
            })}
        </WarehouseStatStrip>
    )
}
