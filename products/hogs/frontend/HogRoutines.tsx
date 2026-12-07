import './hogWork.scss'
import './hogReports.scss'

import { useValues } from 'kea'
import { createPortal } from 'react-dom'

import { IconChevronRight, IconGitBranch, IconPlus, IconSearch } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { HogFloat } from './HogFloat'
import { hogLogic } from './hogLogic'
import { HogNotFound } from './HogNotFound'
import { HogRoutinePage } from './HogRoutinePage'
import { HogScoutPage } from './HogScoutPage'
import type { HogSectionProps } from './hogSections'
import { HogSectionSkeleton } from './HogSectionSkeleton'
import { variantName } from './hogWorkState'
import { NewHogRoutine } from './NewHogRoutine'
import { useHogHeaderActions } from './useHogHeaderActions'

export function HogRoutines(props: HogSectionProps): JSX.Element {
    const { state } = useValues(hogLogic({ project: props.project, hog: props.hog }))
    const header = useHogHeaderActions()
    if (!state) {
        return <HogSectionSkeleton shape="routines" label="Loading routines" />
    }
    const routines = state.topic.routines.filter((r) => r.backend === 'posthog')
    const routine = routines.find((r) => r.id === props.item)
    const scout = state.scouts?.find((s) => s.id === props.item)
    if (routine) {
        return <HogRoutinePage {...props} key={routine.id} routine={routine} />
    }
    if (scout) {
        return <HogScoutPage {...props} key={scout.id} scout={scout} />
    }
    if (props.item === 'new') {
        return <NewHogRoutine {...props} />
    }
    if (props.item) {
        return (
            <HogNotFound
                title="Routine not found"
                description="It may have been deleted, or the link is out of date."
                action="Back to routines"
                onAction={() => props.onItem(null)}
            />
        )
    }
    if (!routines.length && !state.scouts?.length) {
        return (
            <section className="HogsWorkZero">
                <HogFloat size={112} />
                <h3>No routines yet</h3>
                <p>
                    A routine follows fixed steps and always returns a result. A Scout researches and files a report
                    only when it finds something.
                </p>
                <Button variant="outline" onClick={() => props.onItem('new')}>
                    <IconPlus />
                    New routine
                </Button>
            </section>
        )
    }
    const grouped = routines.length > 0 && !!state.scouts?.length
    return (
        <section className="HogsRoutines space-y-3">
            {header &&
                createPortal(
                    <Button variant="outline" onClick={() => props.onItem('new')}>
                        <IconPlus />
                        New routine
                    </Button>,
                    header
                )}
            {!!state.scouts?.length && (
                <div>
                    {grouped && (
                        <h4>
                            Scouts <small>{state.scouts.length}</small>
                        </h4>
                    )}
                    {state.scouts.map((s) => (
                        <button type="button" className="HogsRoutineCard" key={s.id} onClick={() => props.onItem(s.id)}>
                            <span className="HogsRoutineTile">
                                <IconSearch />
                            </span>
                            <strong>{s.name}</strong>
                            <small className="HogsRoutineStatus" data-on={s.enabled}>
                                {s.enabled ? 'On' : 'Off'}
                            </small>
                            <IconChevronRight />
                        </button>
                    ))}
                </div>
            )}
            {!!routines.length && (
                <div>
                    {grouped && (
                        <h4>
                            Routines <small>{routines.length}</small>
                        </h4>
                    )}
                    {routines.map((r) => (
                        <button type="button" className="HogsRoutineCard" key={r.id} onClick={() => props.onItem(r.id)}>
                            <span className="HogsRoutineTile">
                                <IconGitBranch />
                            </span>
                            <span className="flex-1 text-left">
                                <strong>{r.name}</strong>
                                <small className="block text-left">{r.trigger}</small>
                            </span>
                            <small
                                className="HogsRoutineStatus"
                                data-on={r.enabled && variantName(r.health) !== 'Failing'}
                            >
                                {r.enabled === false
                                    ? 'Off'
                                    : variantName(r.health) === 'Failing'
                                      ? 'Needs attention'
                                      : variantName(r.health) === 'Ok'
                                        ? 'Healthy'
                                        : 'On'}
                            </small>
                            <IconChevronRight />
                        </button>
                    ))}
                </div>
            )}
        </section>
    )
}
