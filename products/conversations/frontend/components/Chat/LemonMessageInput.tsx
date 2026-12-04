import { createPortal } from 'react-dom'

import { IconCollapse45, IconExpand45, IconLock } from '@posthog/icons'
import { LemonButton, LemonCheckbox, LemonInput, LemonSwitch, Tooltip } from '@posthog/lemon-ui'

import { LemonDialog } from 'lib/lemon-ui/LemonDialog'
import { cn } from 'lib/utils/css-classes'

import { getReplyPlaceholder } from '../Channels/ChannelsTag'
import { ComposerHeader } from '../ComposerHeader/ComposerHeader'
import { SupportEditor } from '../Editor'
import { SendMenu } from '../SendMenu/SendMenu'
import type { MessageInputProps } from './MessageInput'
import { type SendConfirmation, useMessageInput } from './useMessageInput'

function openSendConfirmation({ title, description, confirmLabel, onConfirm }: SendConfirmation): void {
    LemonDialog.open({
        title,
        description,
        primaryButton: { children: confirmLabel, type: 'primary', onClick: onConfirm },
        secondaryButton: { children: 'Cancel' },
    })
}

export function LemonMessageInput(props: MessageInputProps): JSX.Element {
    const { messageSending, channel, macroPicker } = props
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
        showFullComposer,
        expandComposer,
        collapsedDisabledReason,
        portal,
    } = useMessageInput(props, openSendConfirmation)

    if (!showFullComposer) {
        return (
            <LemonInput
                fullWidth
                value=""
                placeholder={getReplyPlaceholder(channel)}
                disabledReason={collapsedDisabledReason}
                onChange={expandComposer}
                onFocus={expandComposer}
                data-attr="message-input-collapsed"
            />
        )
    }

    const composer = (
        <div
            className={
                expand.isExpanded
                    ? 'fixed inset-0 z-[var(--z-modal)] flex items-center justify-center p-4 bg-[var(--modal-backdrop-color)] backdrop-blur-[var(--modal-backdrop-blur)]'
                    : undefined
            }
            {...overlay.backdropProps}
        >
            <div
                {...overlay.composerProps}
                className={
                    expand.isExpanded
                        ? 'flex flex-col w-full max-w-4xl h-[80vh] p-4 bg-surface-primary border border-primary rounded shadow-lg'
                        : undefined
                }
            >
                <SupportEditor
                    {...editorProps}
                    toolbarEnd={
                        <LemonButton
                            size="small"
                            icon={expand.isExpanded ? <IconCollapse45 /> : <IconExpand45 />}
                            onClick={expand.toggle}
                            tooltip={expand.tooltip}
                            aria-label={expand.label}
                            data-attr={expand.isExpanded ? 'message-input-collapse' : 'message-input-expand'}
                        />
                    }
                    className={cn(
                        expand.isExpanded && 'flex-1 min-h-0 mt-0',
                        tone === 'warning'
                            ? 'bg-warning-highlight border-warning'
                            : tone === 'success'
                              ? 'bg-success-highlight border-success'
                              : undefined
                    )}
                    header={replyHeader ? <ComposerHeader {...replyHeader} /> : undefined}
                />
                <div className="flex flex-wrap justify-between items-center gap-2 mt-2">
                    <div className="flex flex-wrap items-center gap-2">
                        {macroPicker}
                        {privateNote ? (
                            <Tooltip title={privateNote.hint}>
                                <span>
                                    <LemonCheckbox
                                        checked={privateNote.checked}
                                        onChange={privateNote.onChange}
                                        disabledReason={privateNote.disabledReason}
                                        label={
                                            <span className="inline-flex items-center gap-1">
                                                <IconLock className="text-sm" />
                                                {privateNote.label}
                                            </span>
                                        }
                                    />
                                </span>
                            </Tooltip>
                        ) : null}
                    </div>
                    <div className="flex items-center gap-2">
                        {draftModeSwitch ? (
                            <Tooltip title={draftModeSwitch.hint}>
                                <span>
                                    <LemonSwitch
                                        checked={draftModeSwitch.checked}
                                        onChange={draftModeSwitch.onChange}
                                        label="Draft mode"
                                        disabledReason={draftModeSwitch.disabledReason}
                                    />
                                </span>
                            </Tooltip>
                        ) : null}
                        {cancelEdit && (
                            <LemonButton type="secondary" onClick={cancelEdit} disabled={messageSending}>
                                Cancel
                            </LemonButton>
                        )}
                        {sendsThroughMenu ? (
                            <SendMenu {...sendMenuProps}>{sendLabel}</SendMenu>
                        ) : (
                            <LemonButton
                                type="primary"
                                onClick={() => handleSubmit()}
                                loading={messageSending}
                                disabledReason={sendBlockedReason}
                                sideAction={
                                    sendWithStatusOptions.length
                                        ? {
                                              'aria-label': `${sendVerb} and set ticket status`,
                                              disabled: messageSending,
                                              disabledReason: sendBlockedReason,
                                              dropdown: {
                                                  placement: 'bottom-end',
                                                  overlay: sendWithStatusOptions.map((option) => (
                                                      <LemonButton
                                                          key={option.value}
                                                          fullWidth
                                                          size="small"
                                                          onClick={() => handleSubmit(option.value)}
                                                      >
                                                          {`${sendVerb} and set ${option.statusLabel}`}
                                                      </LemonButton>
                                                  )),
                                              },
                                          }
                                        : undefined
                                }
                            >
                                {sendLabel}
                            </LemonButton>
                        )}
                    </div>
                </div>
            </div>
        </div>
    )

    return <div ref={portal.inlineSlotRef}>{createPortal(composer, portal.portalHost)}</div>
}
