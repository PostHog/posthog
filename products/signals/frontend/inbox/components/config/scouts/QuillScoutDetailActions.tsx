import { useActions, useValues } from 'kea'

import { IconChevronDown, IconGear, IconPencil, IconRefresh, IconTrash } from '@posthog/icons'
import { Button, ButtonGroup, Popover, PopoverContent, PopoverTrigger, Switch } from '@posthog/quill'

import { useSceneMenuBarSlotFilled } from '~/layout/scenes/components/SceneMenuBarSlotProvider'

import type { SignalScoutConfigApi as SignalScoutConfig } from 'products/signals/frontend/generated/api.schemas'

import { scoutDetailActionsLogic } from '../../../logics/scoutDetailActionsLogic'
import { scoutDisplayName } from '../../../utils/scoutRunsWindow'
import { QuillScoutRunNoteForm } from './QuillScoutRunNoteForm'
import { SCOUT_RUN_NOW_TOOLTIP } from './scoutDetailActionCopy'

export function QuillScoutDetailActions({ config }: { config: SignalScoutConfig }): JSX.Element {
    const logic = scoutDetailActionsLogic({ skillName: config.skill_name })
    const {
        running,
        updating,
        deleting,
        canDelete,
        savingNote,
        noteDisabledReason,
        runNoteDisabledReason,
        runNoteOpen,
        spendLimitRunDisabledReason,
    } = useValues(logic)
    const { runNow, leaveNote, setEnabled, setRunNoteOpen, openDialog, confirmDelete } = useActions(logic)
    // The menu bar offers every other action, so the row keeps only the run and the switch beside it.
    const menuBarShown = useSceneMenuBarSlotFilled()

    return (
        <div className="flex flex-wrap items-center gap-1.5">
            {!menuBarShown && (
                <Button variant="outline" loading={savingNote} disabledReason={noteDisabledReason} onClick={leaveNote}>
                    <IconPencil />
                    Tell it something
                </Button>
            )}
            <ButtonGroup>
                <Button
                    variant="outline"
                    loading={running}
                    disabledReason={running ? 'Starting a run' : spendLimitRunDisabledReason}
                    tooltip={SCOUT_RUN_NOW_TOOLTIP}
                    onClick={runNow}
                >
                    <IconRefresh />
                    Run now
                </Button>
                <Popover open={runNoteOpen} onOpenChange={setRunNoteOpen}>
                    <PopoverTrigger
                        render={
                            <Button
                                variant="outline"
                                size="icon"
                                aria-label="Run with a note"
                                tooltip="Run with a note"
                                disabledReason={spendLimitRunDisabledReason ?? runNoteDisabledReason}
                                data-attr="scout-run-now-with-note"
                            />
                        }
                    >
                        <IconChevronDown />
                    </PopoverTrigger>
                    <PopoverContent align="end">
                        <QuillScoutRunNoteForm configId={config.id} />
                    </PopoverContent>
                </Popover>
            </ButtonGroup>
            {!menuBarShown && (
                <Button variant="outline" onClick={() => openDialog('settings')}>
                    <IconGear />
                    Settings
                </Button>
            )}
            <Switch
                checked={config.enabled}
                onCheckedChange={(checked: boolean) => setEnabled(checked)}
                disabledReason={updating ? 'Saving scout settings' : undefined}
                aria-label={`${scoutDisplayName(config)} enabled`}
            />
            {canDelete && !menuBarShown && (
                <Button
                    variant="destructive-outline"
                    size="icon"
                    loading={deleting}
                    disabledReason={deleting ? 'Deleting…' : undefined}
                    tooltip="Delete scout"
                    aria-label="Delete scout"
                    data-attr="scout-detail-delete"
                    onClick={confirmDelete}
                >
                    <IconTrash />
                </Button>
            )}
        </div>
    )
}
