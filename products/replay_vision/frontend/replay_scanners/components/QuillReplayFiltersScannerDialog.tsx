import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { IconSparkles } from '@posthog/icons'
import {
    Badge,
    Button,
    Dialog,
    DialogBody,
    DialogClose,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
    Field,
    FieldDescription,
    FieldGroup,
    FieldLabel,
    FieldLegend,
    FieldSet,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    InputGroupText,
    Text,
    Textarea,
    ToggleGroup,
    ToggleGroupItem,
} from '@posthog/quill'

import { AIConsentPopoverWrapper } from 'scenes/settings/organization/AIConsentPopoverWrapper'
import { urls } from 'scenes/urls'

import { creditsToUsd, formatCreditCount } from '../../utils/credits'
import { type ReplayFiltersCreditCap, replayFiltersScannerLogic } from '../replayFiltersScannerLogic'
import type { ScannerHandoffFromFilters } from '../scannerHandoffFromFilters'
import { QuillReplayFiltersScannerTrigger } from './QuillReplayFiltersScannerTrigger'
import { GOAL_PLACEHOLDER, useReplayFiltersScannerDraft } from './useReplayFiltersScannerDraft'

/** The entry point's button and the dialog it opens, once the scanner logic is worth mounting. */
export function QuillReplayFiltersScannerDialog({
    handoff,
    openOnMount,
}: {
    handoff: ScannerHandoffFromFilters
    /** Set when this replaces the entry point's placeholder, so the click that swapped them opens the dialog. */
    openOnMount?: boolean
}): JSX.Element {
    const { popoverOpen } = useValues(replayFiltersScannerLogic)
    const { setPopoverOpen } = useActions(replayFiltersScannerLogic)

    useEffect(() => {
        if (openOnMount) {
            setPopoverOpen(true)
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [])

    return (
        <>
            <QuillReplayFiltersScannerTrigger handoff={handoff} onClick={() => setPopoverOpen(true)} />
            <Dialog open={popoverOpen} onOpenChange={setPopoverOpen}>
                <DialogContent data-attr="replay-filters-scanner-dialog">
                    {popoverOpen && <ScannerForm handoff={handoff} />}
                </DialogContent>
            </Dialog>
        </>
    )
}

function ScannerForm({ handoff }: { handoff: ScannerHandoffFromFilters }): JSX.Element {
    const { goal, budget, spendChoice, freeCreditsLeft, consentSpend } = useValues(replayFiltersScannerLogic)
    const { setGoal, setCreditCap, setBudget, draftWithAi, setUpManually, confirmConsent, cancelConsent } =
        useActions(replayFiltersScannerLogic)
    const { filterGroups, notKept, editDisabledReason, draftDisabledReason, draft } =
        useReplayFiltersScannerDraft(handoff)
    const creditCap: ReplayFiltersCreditCap = spendChoice.mode === 'free' ? 'free' : 'cap'

    return (
        <>
            <DialogHeader>
                <DialogTitle>
                    {handoff.narrowsSessions
                        ? 'Create a Replay vision scanner from these filters'
                        : 'Create a Replay vision scanner'}
                </DialogTitle>
                <DialogDescription>A Replay vision scanner watches new session recordings for you.</DialogDescription>
            </DialogHeader>
            <DialogBody>
                <FieldGroup>
                    <FieldSet>
                        <FieldLegend variant="label">Which recordings it watches</FieldLegend>
                        <div className="flex flex-wrap gap-1">
                            {filterGroups.length > 0 ? (
                                filterGroups.flatMap((group) =>
                                    group.values.map((value) => (
                                        <Badge key={`${group.key}:${value}`}>
                                            {group.label}: {value}
                                        </Badge>
                                    ))
                                )
                            ) : (
                                // Some filters (custom durations, console logs) have no chip, so only claim "all" when nothing narrows.
                                <Badge>
                                    {handoff.narrowsSessions
                                        ? 'The replay filters you picked'
                                        : 'All new session recordings'}
                                </Badge>
                            )}
                        </div>
                        <FieldDescription>
                            New recordings only. PostHog AI can narrow them to fit your goal.
                            {notKept ? <span> Not kept: {notKept}.</span> : null}
                        </FieldDescription>
                    </FieldSet>

                    <Field>
                        <FieldLabel htmlFor="replay-filters-scanner-goal">
                            What should it watch for or answer?
                        </FieldLabel>
                        <Textarea
                            id="replay-filters-scanner-goal"
                            value={goal}
                            onChange={(event) => setGoal(event.target.value)}
                            placeholder={GOAL_PLACEHOLDER}
                            rows={3}
                            autoFocus
                            data-attr="replay-filters-scanner-goal"
                        />
                    </Field>

                    <FieldSet>
                        <FieldLegend variant="label">Do you want to set a credit cap for this scanner?</FieldLegend>
                        <ToggleGroup
                            variant="outline"
                            value={[creditCap]}
                            onValueChange={(value) => value[0] && setCreditCap(value[0] as ReplayFiltersCreditCap)}
                            className="w-fit"
                        >
                            <ToggleGroupItem
                                value="free"
                                disabledReason={spendChoice.freeDisabledReason ?? undefined}
                                data-attr="replay-filters-scanner-spend-free"
                            >
                                No, use free credits only
                            </ToggleGroupItem>
                            <ToggleGroupItem value="cap" data-attr="replay-filters-scanner-spend-cap">
                                Yes, set a cap
                            </ToggleGroupItem>
                        </ToggleGroup>
                        {creditCap === 'free' ? (
                            <FieldDescription>
                                The Replay vision scanner only uses your free monthly credits
                                {/* Its own span, so page translation cannot strand the changing balance. */}
                                <span>
                                    {freeCreditsLeft != null ? ` (${formatCreditCount(freeCreditsLeft)} left)` : ''}
                                </span>
                                . It pauses when they run out, so it never adds to your bill.
                            </FieldDescription>
                        ) : (
                            <div className="flex flex-wrap items-center gap-2">
                                <InputGroup className="w-56">
                                    <InputGroupInput
                                        aria-label="Monthly credit cap"
                                        type="number"
                                        min={1}
                                        value={budget ?? ''}
                                        onChange={(event) =>
                                            setBudget(event.target.value === '' ? null : Number(event.target.value))
                                        }
                                        data-attr="replay-filters-scanner-budget"
                                    />
                                    <InputGroupAddon align="inline-end">
                                        <InputGroupText>credits a month</InputGroupText>
                                    </InputGroupAddon>
                                </InputGroup>
                                {budget != null && budget > 0 ? (
                                    <Text size="xs" variant="muted" render={<span />}>
                                        ≈ <span translate="no">{creditsToUsd(budget)}</span> a month
                                    </Text>
                                ) : null}
                            </div>
                        )}
                    </FieldSet>

                    <Text size="xs" variant="muted">
                        You can review the draft before the scanner is created.
                    </Text>
                </FieldGroup>
            </DialogBody>
            <DialogFooter>
                <Button
                    variant="link-muted"
                    className="sm:mr-auto"
                    disabledReason={editDisabledReason}
                    onClick={() => setUpManually(handoff)}
                    data-attr="replay-filters-scanner-manual"
                >
                    Set up manually
                </Button>
                <DialogClose render={<Button variant="outline" />}>Cancel</DialogClose>
                <AIConsentPopoverWrapper
                    placement="bottom-end"
                    showArrow
                    ignoreDismissal
                    hideTrainingDisclaimer
                    pendingRedirectUrl={urls.replayVisionNewScanner()}
                    hidden={!consentSpend}
                    onBeforeApprove={() => consentSpend && confirmConsent(handoff, consentSpend)}
                    onApprove={() => draftWithAi(handoff, consentSpend ?? undefined)}
                    onDismiss={cancelConsent}
                >
                    <Button
                        variant="primary"
                        disabledReason={draftDisabledReason}
                        onClick={draft}
                        data-attr="replay-filters-scanner-draft"
                    >
                        <IconSparkles />
                        Draft with AI
                    </Button>
                </AIConsentPopoverWrapper>
            </DialogFooter>
        </>
    )
}
