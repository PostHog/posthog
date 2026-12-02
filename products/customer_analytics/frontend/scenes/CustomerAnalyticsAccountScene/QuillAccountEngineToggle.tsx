import { useActions, useValues } from 'kea'

import { ToggleGroup, ToggleGroupItem } from '@posthog/quill'

import type { AccountViewEngineEnumApi } from '../../generated/api.schemas'
import { ACCOUNT_ENGINE_OPTIONS, accountDashboardLogic } from './accountDashboardLogic'

export function QuillAccountEngineToggle(): JSX.Element {
    const { engine } = useValues(accountDashboardLogic)
    const { setEngine } = useActions(accountDashboardLogic)

    return (
        <ToggleGroup
            value={[engine]}
            onValueChange={(next: string[]) => {
                if (next[0]) {
                    setEngine(next[0] as AccountViewEngineEnumApi)
                }
            }}
            data-attr="account-detail-engine-toggle"
        >
            {ACCOUNT_ENGINE_OPTIONS.map((option) => (
                <ToggleGroupItem key={option.value} value={option.value}>
                    {option.label}
                </ToggleGroupItem>
            ))}
        </ToggleGroup>
    )
}
