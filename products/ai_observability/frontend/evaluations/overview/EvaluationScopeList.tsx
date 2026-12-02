import { useActions, useValues } from 'kea'
import { useState } from 'react'

import { IconCheck } from '@posthog/icons'
import { LemonButton, LemonDivider, LemonInput } from '@posthog/lemon-ui'

import { evaluationsOverviewLogic } from './evaluationsOverviewLogic'

/** Picks which evaluations the page shows, as a searchable list inside the Quick filters menu. */
export function EvaluationScopeList(): JSX.Element {
    const { scopeEvaluations, pickedIds } = useValues(evaluationsOverviewLogic)
    const { setPickedIds } = useActions(evaluationsOverviewLogic)
    const [search, setSearch] = useState('')
    const matching = scopeEvaluations.filter((evaluation) =>
        evaluation.name.toLowerCase().includes(search.toLowerCase())
    )
    const toggle = (id: string): void =>
        setPickedIds(pickedIds.includes(id) ? pickedIds.filter((current) => current !== id) : [...pickedIds, id])

    return (
        <div className="flex flex-col w-72 max-h-96" data-attr="evaluation-overview-scope-picker">
            <LemonInput
                type="search"
                size="small"
                fullWidth
                autoFocus
                placeholder="Search evaluations"
                value={search}
                onChange={setSearch}
            />
            <div className="flex flex-col overflow-y-auto mt-1">
                {matching.length === 0 ? (
                    <div className="px-2 py-1 text-secondary">No evaluations match this search</div>
                ) : (
                    matching.map((evaluation) => {
                        const picked = pickedIds.includes(evaluation.id)
                        return (
                            <LemonButton
                                key={evaluation.id}
                                fullWidth
                                size="small"
                                icon={picked ? <IconCheck /> : <span className="size-4" />}
                                active={picked}
                                onClick={() => toggle(evaluation.id)}
                            >
                                <span className="truncate">{evaluation.name}</span>
                            </LemonButton>
                        )
                    })
                )}
            </div>
            {pickedIds.length > 0 && (
                <>
                    <LemonDivider className="my-1" />
                    <LemonButton
                        size="small"
                        fullWidth
                        onClick={() => setPickedIds([])}
                        data-attr="evaluation-overview-scope-clear"
                    >
                        Show all evaluations
                    </LemonButton>
                </>
            )}
        </div>
    )
}
