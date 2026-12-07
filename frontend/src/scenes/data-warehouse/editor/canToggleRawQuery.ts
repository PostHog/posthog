import { MANAGED_TRINO_CONNECTION } from './useConnectionSelectorState'

/** Whether the editor offers the "Send raw query" toggle. Raw-only connections are forced to raw SQL, so they get none. */
export function canToggleRawQuery({
    rawSqlAllowed,
    executionTarget,
    selectedConnectionId,
    selectedConnectionSupportsHogQL,
}: {
    rawSqlAllowed: boolean
    executionTarget: string | null | undefined
    selectedConnectionId: string | null | undefined
    selectedConnectionSupportsHogQL: boolean
}): boolean {
    return (
        rawSqlAllowed &&
        (executionTarget === MANAGED_TRINO_CONNECTION || (!!selectedConnectionId && selectedConnectionSupportsHogQL))
    )
}
