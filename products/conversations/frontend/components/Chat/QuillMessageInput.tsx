import { useState } from 'react'
import { createPortal } from 'react-dom'

import { IconChevronDown, IconCollapse45, IconExpand45, IconLock } from '@posthog/icons'
import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    ButtonGroup,
    ButtonGroupSeparator,
    Checkbox,
    Composer,
    ComposerFooter,
    ComposerFooterEnd,
    ComposerFooterStart,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    Switch,
    ToolbarButton,
    ToolbarGroup,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { cn } from 'lib/utils/css-classes'

import { QuillComposerHeader } from '../ComposerHeader/QuillComposerHeader'
import { QuillSupportEditor } from '../Editor/QuillSupportEditor'
import { QuillSendMenu } from '../SendMenu/QuillSendMenu'
import type { MessageInputProps } from './MessageInput'
import { type SendConfirmation, useMessageInput } from './useMessageInput'

/** A hint tooltip for a control that is enabled. A disabled control shows its own reason instead. */
function Hint({ hint, children }: { hint: string | null; children: JSX.Element }): JSX.Element {
    if (!hint) {
        return children
    }
    return (
        <Tooltip>
            <TooltipTrigger render={children} />
            <TooltipContent>{hint}</TooltipContent>
        </Tooltip>
    )
}

/**
 * The reply composer on quill, for the `today-rail-nav` UI. Formatting sits above the text and every action,
 * the send button last, in the row below it. It always shows in full: `collapseUntilActive` only applies to
 * the Lemon composer.
 */
export function QuillMessageInput(props: MessageInputProps): JSX.Element {
    const { messageSending, macroPicker } = props
    const [sendConfirmation, setSendConfirmation] = useState<SendConfirmation | null>(null)
    const {
        tone,
        sendVerb,
        sendLabel,
        sendsThroughMenu,
        sendBlockedReason,
        handleSubmit,
        sendWithStatusOptions,
        sendMenuProps,
        editorProps,
        replyHeader,
        expand,
        overlay,
        privateNote,
        draftModeSwitch,
        cancelEdit,
        portal,
    } = useMessageInput(props, setSendConfirmation)

    const sendControl = sendsThroughMenu ? (
        <QuillSendMenu {...sendMenuProps}>{sendLabel}</QuillSendMenu>
    ) : sendWithStatusOptions.length ? (
        <DropdownMenu>
            <ToolbarGroup render={<ButtonGroup />}>
                <ToolbarButton
                    variant="primary"
                    onClick={() => handleSubmit()}
                    loading={messageSending}
                    disabledReason={sendBlockedReason}
                >
                    {sendLabel}
                </ToolbarButton>
                <ButtonGroupSeparator />
                <DropdownMenuTrigger
                    disabled={!!sendBlockedReason || messageSending}
                    render={
                        <ToolbarButton
                            variant="primary"
                            size="icon"
                            aria-label={`${sendVerb} and set ticket status`}
                            tooltip={`${sendVerb} and set ticket status`}
                            disabledReason={sendBlockedReason}
                            disabled={messageSending}
                        />
                    }
                >
                    <IconChevronDown />
                </DropdownMenuTrigger>
            </ToolbarGroup>
            <DropdownMenuContent side="top" align="end">
                {sendWithStatusOptions.map((option) => (
                    <DropdownMenuItem key={option.value} onClick={() => handleSubmit(option.value)}>
                        {`${sendVerb} and set ${option.statusLabel}`}
                    </DropdownMenuItem>
                ))}
            </DropdownMenuContent>
        </DropdownMenu>
    ) : (
        <ToolbarButton
            variant="primary"
            onClick={() => handleSubmit()}
            loading={messageSending}
            disabledReason={sendBlockedReason}
        >
            {sendLabel}
        </ToolbarButton>
    )

    const composer = (
        <div
            className={
                expand.isExpanded
                    ? 'fixed inset-0 z-[var(--z-modal)] flex items-center justify-center p-4 bg-[var(--modal-backdrop-color)] backdrop-blur-[var(--modal-backdrop-blur)]'
                    : undefined
            }
            {...overlay.backdropProps}
        >
            <Composer
                {...overlay.composerProps}
                className={cn(
                    expand.isExpanded &&
                        'h-[80vh] w-full max-w-4xl rounded-lg border border-border bg-card p-4 text-card-foreground shadow-lg'
                )}
            >
                <QuillSupportEditor
                    {...editorProps}
                    tone={tone}
                    header={replyHeader ? <QuillComposerHeader {...replyHeader} /> : undefined}
                    actions={macroPicker}
                    toolbarEnd={
                        <>
                            <ToolbarButton
                                size="icon"
                                aria-label={expand.label}
                                tooltip={expand.tooltip}
                                onClick={expand.toggle}
                                data-attr={expand.isExpanded ? 'message-input-collapse' : 'message-input-expand'}
                            >
                                {expand.isExpanded ? <IconCollapse45 /> : <IconExpand45 />}
                            </ToolbarButton>
                            {cancelEdit && (
                                <ToolbarButton variant="outline" onClick={cancelEdit} disabled={messageSending}>
                                    Cancel
                                </ToolbarButton>
                            )}
                            {sendControl}
                        </>
                    }
                />
                {privateNote || draftModeSwitch ? (
                    <ComposerFooter>
                        <ComposerFooterStart>
                            {privateNote ? (
                                <Hint hint={privateNote.hint}>
                                    <Checkbox
                                        checked={privateNote.checked}
                                        onCheckedChange={privateNote.onChange}
                                        disabledReason={privateNote.disabledReason}
                                    >
                                        <span className="inline-flex items-center gap-1">
                                            <IconLock />
                                            {privateNote.label}
                                        </span>
                                    </Checkbox>
                                </Hint>
                            ) : null}
                        </ComposerFooterStart>
                        <ComposerFooterEnd>
                            {draftModeSwitch ? (
                                <Hint hint={draftModeSwitch.hint}>
                                    <Switch
                                        checked={draftModeSwitch.checked}
                                        onCheckedChange={draftModeSwitch.onChange}
                                        disabledReason={draftModeSwitch.disabledReason}
                                    >
                                        Draft mode
                                    </Switch>
                                </Hint>
                            ) : null}
                        </ComposerFooterEnd>
                    </ComposerFooter>
                ) : null}
            </Composer>
        </div>
    )

    return (
        <div ref={portal.inlineSlotRef}>
            {portal.attached ? createPortal(composer, portal.portalHost) : null}
            <AlertDialog
                open={!!sendConfirmation}
                onOpenChange={(open) => {
                    if (!open) {
                        setSendConfirmation(null)
                    }
                }}
            >
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>{sendConfirmation?.title}</AlertDialogTitle>
                        <AlertDialogDescription render={<div />} className="flex flex-col gap-2 [&_p]:m-0">
                            {sendConfirmation?.description}
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                        <AlertDialogClose
                            render={<Button variant="primary" />}
                            onClick={() => {
                                sendConfirmation?.onConfirm()
                                setSendConfirmation(null)
                            }}
                        >
                            {sendConfirmation?.confirmLabel}
                        </AlertDialogClose>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </div>
    )
}
