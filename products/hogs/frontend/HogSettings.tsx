import './hogsWorkspace.scss'

import { useAsyncActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useId, useRef, useState } from 'react'

import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaHeader,
    CredenzaTitle,
    Input,
    toast,
} from '@posthog/quill'

import type { HogSnapshotApi } from './generated/api.schemas'
import { budgetDraft, draftWeeklyUsd, INVALID_BUDGET } from './hogBudget'
import { HogBudgetControl } from './HogBudgetControl'
import { hogCommandLogic } from './hogCommandLogic'
import { hogColors, HogPortrait, portraitSlugs } from './HogPortrait'
import { HOG_NAME_MAX_LENGTH, hogUrl } from './hogSections'
import { hogSettingsLogic } from './hogSettingsLogic'
import { hogsLogic } from './hogsLogic'
import { failureMessage, submitCommand } from './replica'

function portraitName(slug: string): string {
    const words = slug.replace(/-/g, ' ')
    return `${words.charAt(0).toUpperCase()}${words.slice(1)} portrait`
}

async function undoArchive(project: number, hog: string): Promise<void> {
    try {
        await submitCommand(project, { id: crypto.randomUUID(), topic: hog, command: { kind: 'UnarchiveTopic' } })
        hogsLogic.findMounted({ project })?.actions.refresh()
        router.actions.push(hogUrl(hog))
    } catch (failure) {
        toast.error({
            title: failureMessage(failure, 'Could not restore the Hog. Restore it from Archived Hogs.'),
        })
    }
}

export function HogSettings({
    snapshot,
    project,
    onClose,
    onLeave,
}: {
    snapshot: HogSnapshotApi
    project: number
    onClose: () => void
    onLeave: () => void
}): JSX.Element {
    const { topic } = snapshot.state
    const [name, setName] = useState(topic.name)
    const [confirm, setConfirm] = useState(false)
    const nameId = useId()
    const appearanceId = useId()
    const posthogChangesId = useId()
    const posthogChangesHintId = useId()
    const commandLogic = hogCommandLogic({ project, hog: topic.id, intent: 'settings' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const budgetId = useId()
    const budgetLabelId = useId()
    const budgetField = useRef<HTMLFormElement>(null)
    const { settingsFocus } = useValues(hogSettingsLogic({ project, hog: topic.id }))
    const budgetLogic = hogCommandLogic({ project, hog: topic.id, intent: 'budget' })
    const { busy: budgetBusy, error: budgetError } = useValues(budgetLogic)
    const { runCommand: runBudget } = useAsyncActions(budgetLogic)
    const savedBudget = topic.budget.weekly_usd
    const [budget, setBudget] = useState(() => budgetDraft(savedBudget))
    const weeklyUsd = draftWeeklyUsd(budget)
    const budgetInvalid = weeklyUsd === undefined && budget.amount.trim() !== ''
    const budgetUnchanged = weeklyUsd === savedBudget
    useEffect(() => {
        if (settingsFocus === 'budget') {
            budgetField.current?.scrollIntoView({ block: 'nearest' })
            budgetField.current?.querySelector<HTMLElement>('[aria-pressed="true"], button')?.focus()
        }
    }, [settingsFocus])
    const currentSlug = topic.icon?.hedgehog ?? portraitSlugs[parseInt(topic.id.slice(0, 2), 16) % 16]
    const currentColor = topic.icon?.color ?? hogColors[parseInt(topic.id.slice(2, 6), 16) % 7]
    const changeIcon = (hedgehog: string, color: string): void => {
        void run({ kind: 'SetTopicIcon', icon: { hedgehog, color } })
    }
    const leave = async (kind: 'ArchiveTopic' | 'UnarchiveTopic' | 'DeleteTopic'): Promise<void> => {
        if (!(await run({ kind }))) {
            return
        }
        onLeave()
        if (kind === 'ArchiveTopic') {
            toast.success({
                title: 'Hog archived',
                description: topic.name,
                action: { label: 'Undo', onClick: () => void undoArchive(project, topic.id) },
            })
        }
    }
    return (
        <Credenza
            open
            onOpenChange={(open) => {
                if (!open) {
                    onClose()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-115">
                <CredenzaHeader className="min-w-0 md:pe-10">
                    <CredenzaTitle className="truncate">{topic.name}</CredenzaTitle>
                </CredenzaHeader>
                <CredenzaBody>
                    <div className="HogsSection" data-quill>
                        {error && (
                            <p role="alert" className="text-danger">
                                {error}
                            </p>
                        )}
                        <form
                            className="HogsSettings__field"
                            onSubmit={async (e) => {
                                e.preventDefault()
                                if (await run({ kind: 'RenameTopic', name: name.trim() })) {
                                    onClose()
                                }
                            }}
                        >
                            <label htmlFor={nameId} className="HogsSettings__label">
                                Hog name
                            </label>
                            <div className="HogsSettings__row">
                                <Input
                                    id={nameId}
                                    value={name}
                                    onChange={(e) => setName(e.target.value)}
                                    maxLength={HOG_NAME_MAX_LENGTH}
                                    required
                                />
                                <Button
                                    type="submit"
                                    variant="outline"
                                    disabled={busy || !name.trim() || name.trim() === topic.name}
                                >
                                    Rename
                                </Button>
                            </div>
                        </form>
                        <form
                            ref={budgetField}
                            className="HogsSettings__field"
                            role="group"
                            aria-labelledby={budgetLabelId}
                            onSubmit={(e) => {
                                e.preventDefault()
                                if (weeklyUsd !== undefined && !budgetUnchanged) {
                                    void runBudget({ kind: 'SetBudget', weekly_usd: weeklyUsd })
                                }
                            }}
                        >
                            <span id={budgetLabelId} className="HogsSettings__label">
                                Weekly budget
                            </span>
                            <div className="HogsSettings__row HogsSettings__row--top">
                                <HogBudgetControl
                                    id={budgetId}
                                    draft={budget}
                                    invalid={budgetInvalid || !!budgetError}
                                    disabled={budgetBusy}
                                    onChange={setBudget}
                                />
                                <Button
                                    type="submit"
                                    variant="outline"
                                    loading={budgetBusy}
                                    disabled={budgetUnchanged || weeklyUsd === undefined}
                                    data-attr="hogs-settings-budget-save"
                                >
                                    Save
                                </Button>
                            </div>
                            {budgetInvalid || budgetError ? (
                                <p role="alert" className="HogsSettings__hint text-danger">
                                    {budgetInvalid ? INVALID_BUDGET : budgetError}
                                </p>
                            ) : (
                                <p className="HogsSettings__hint">
                                    When this week’s spend reaches the limit, new runs wait for the reset on Monday at
                                    00:00 UTC.
                                </p>
                            )}
                        </form>
                        <div
                            className="HogsSettings__field"
                            role="group"
                            aria-labelledby={posthogChangesId}
                            aria-describedby={posthogChangesHintId}
                        >
                            <div className="flex items-center justify-between gap-2">
                                <span id={posthogChangesId} className="HogsSettings__label">
                                    PostHog changes
                                </span>
                                <Button
                                    variant="link"
                                    size="sm"
                                    onClick={() => {
                                        onClose()
                                        router.actions.push(hogUrl(topic.id, 'rules'))
                                    }}
                                >
                                    Rules
                                </Button>
                            </div>
                            <div className="flex flex-wrap gap-2">
                                {(
                                    [
                                        ['ask_first', 'Ask first'],
                                        ['allow_all', 'Allow all'],
                                    ] as const
                                ).map(([value, label]) => {
                                    const selected = (topic.posthog_changes ?? 'ask_first') === value
                                    return (
                                        <Button
                                            key={value}
                                            variant={selected ? 'primary' : 'outline'}
                                            aria-pressed={selected}
                                            disabled={busy || snapshot.state.archived}
                                            onClick={() => {
                                                if (!selected) {
                                                    void run({ kind: 'SetPostHogChanges', posthog_changes: value })
                                                }
                                            }}
                                        >
                                            {label}
                                        </Button>
                                    )
                                })}
                            </div>
                            <p id={posthogChangesHintId} className="HogsSettings__hint">
                                Allow all lets this Hog make available PostHog changes without asking.
                            </p>
                        </div>
                        <div className="HogsSettings__field" role="group" aria-labelledby={appearanceId}>
                            <span id={appearanceId} className="HogsSettings__label">
                                Appearance
                            </span>
                            <div className="HogsIconPicker">
                                {portraitSlugs.map((slug) => (
                                    <button
                                        type="button"
                                        key={slug}
                                        title={portraitName(slug)}
                                        aria-label={portraitName(slug)}
                                        aria-pressed={slug === currentSlug}
                                        disabled={busy}
                                        onClick={() => changeIcon(slug, currentColor)}
                                    >
                                        <HogPortrait
                                            topic={{ id: topic.id, icon: { hedgehog: slug, color: currentColor } }}
                                            size={38}
                                        />
                                    </button>
                                ))}
                            </div>
                        </div>
                        <div className="HogsActions">
                            <Button
                                variant="outline"
                                disabled={busy}
                                onClick={() => void leave(snapshot.state.archived ? 'UnarchiveTopic' : 'ArchiveTopic')}
                            >
                                {snapshot.state.archived ? 'Restore from archive' : 'Archive Hog'}
                            </Button>
                            <Button
                                variant="destructive-outline"
                                disabled={busy}
                                data-attr="hogs-settings-delete"
                                onClick={() => setConfirm(true)}
                            >
                                Delete Hog…
                            </Button>
                        </div>
                    </div>
                    <AlertDialog open={confirm} onOpenChange={setConfirm}>
                        <AlertDialogContent>
                            <AlertDialogHeader>
                                <AlertDialogTitle className="flex min-w-0">
                                    <span className="truncate">{`Delete ${topic.name}`}</span>
                                    <span>?</span>
                                </AlertDialogTitle>
                                <AlertDialogDescription>
                                    This removes the Hog and all of its work. You cannot undo this.
                                </AlertDialogDescription>
                            </AlertDialogHeader>
                            <AlertDialogFooter>
                                <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                                <AlertDialogClose
                                    render={<Button variant="destructive" disabled={busy} />}
                                    data-attr="hogs-settings-delete-confirm"
                                    onClick={() => void leave('DeleteTopic')}
                                >
                                    Delete Hog
                                </AlertDialogClose>
                            </AlertDialogFooter>
                        </AlertDialogContent>
                    </AlertDialog>
                </CredenzaBody>
            </CredenzaContent>
        </Credenza>
    )
}
