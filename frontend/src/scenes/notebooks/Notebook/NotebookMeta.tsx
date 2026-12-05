import { useActions, useValues } from 'kea'
import { useCallback, useEffect, useState } from 'react'

import { IconBrackets, IconNotebook, IconSparkles, IconTerminal } from '@posthog/icons'
import { LemonButton, LemonButtonProps, LemonTag } from '@posthog/lemon-ui'

import { IconDocumentExpand } from 'lib/lemon-ui/icons'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { ButtonPrimitive } from 'lib/ui/Button/ButtonPrimitives'

import { NotebookSyncStatus } from '../types'
import { isMarkdownNotebookContent } from './markdownNotebookV2'
import { NotebookLogicProps, notebookLogic } from './notebookLogic'
import { MAX_NOTEBOOK_PRESENCE_BUBBLES, NOTEBOOK_AI_PRESENCE_COLOR, notebookPresenceTooltip } from './notebookPresence'
import { notebookSettingsLogic } from './notebookSettingsLogic'
import { NOTEBOOK_SYNC_STATUS_COPY } from './notebookSyncStatusCopy'

export const NotebookSyncInfo = (props: NotebookLogicProps): JSX.Element | null => {
    const { syncStatus } = useValues(notebookLogic(props))
    const [shown, setShown] = useState(false)
    const [debounceTimeout, setDebounceTimeout] = useState<NodeJS.Timeout | null>(null)
    const [debouncedSyncStatus, setDebouncedSyncStatus] = useState<NotebookSyncStatus | null>(null)

    const clearDebounceTimeout = useCallback(() => {
        if (debounceTimeout) {
            clearTimeout(debounceTimeout)
        }
    }, [debounceTimeout])

    useEffect(() => {
        clearDebounceTimeout()

        const debounceDelay = syncStatus === 'saving' ? 100 : 0
        const timeout = setTimeout(() => setDebouncedSyncStatus(syncStatus), debounceDelay)
        setDebounceTimeout(timeout)

        if (syncStatus !== 'synced') {
            return setShown(true)
        }

        if (shown === false) {
            return
        }

        const t = setTimeout(() => setShown(false), 3000)

        return () => {
            clearTimeout(t)
            clearDebounceTimeout()
        }
        // oxlint-disable-next-line exhaustive-deps
    }, [syncStatus])

    if (!debouncedSyncStatus) {
        return null
    }

    const copy = NOTEBOOK_SYNC_STATUS_COPY[debouncedSyncStatus]

    return shown ? (
        <Tooltip title={copy.tooltip} placement="left">
            <LemonTag className="uppercase select-none">
                {copy.label}
                {debouncedSyncStatus === 'saving' && <Spinner textColored />}
            </LemonTag>
        </Tooltip>
    ) : null
}

export const NotebookPresence = (props: NotebookLogicProps): JSX.Element | null => {
    const { notebookPresenceParticipants: participants } = useValues(notebookLogic(props))

    if (!participants.length) {
        return null
    }

    const shownParticipants = participants.slice(0, MAX_NOTEBOOK_PRESENCE_BUBBLES)
    const overflowCount = participants.length - shownParticipants.length
    const overflowTitle =
        overflowCount > 0
            ? participants
                  .slice(MAX_NOTEBOOK_PRESENCE_BUBBLES)
                  .map((participant) => participant.userName)
                  .join(', ')
            : undefined
    const tooltip = notebookPresenceTooltip(participants)
    return (
        <Tooltip title={tooltip} placement="left">
            <div className="ProfileBubbles" aria-label={tooltip}>
                {shownParticipants.map((participant) =>
                    participant.isAI ? (
                        <div
                            key={`${participant.userId}-${participant.clientId}`}
                            className="NotebookPresence__ai-bubble"
                            title={participant.userName}
                            aria-label={participant.userName}
                            style={
                                {
                                    '--notebook-ai-presence-color': NOTEBOOK_AI_PRESENCE_COLOR,
                                } as React.CSSProperties
                            }
                        >
                            <IconSparkles className="size-3" />
                        </div>
                    ) : (
                        <ProfilePicture
                            key={`${participant.userId}-${participant.clientId}`}
                            user={participant.profileUser}
                            name={participant.userName}
                            title={participant.userName}
                            size="md"
                            index={participant.userId}
                        />
                    )
                )}
                {overflowCount > 0 ? (
                    <div className="ProfileBubbles__more" title={overflowTitle}>
                        +{overflowCount}
                    </div>
                ) : null}
            </div>
        </Tooltip>
    )
}

interface NotebookExpandButtonProps extends Pick<LemonButtonProps, 'size' | 'type'> {
    inPanel: boolean
}

export const NotebookExpandButton = ({ inPanel, ...buttonProps }: NotebookExpandButtonProps): JSX.Element => {
    const { isMarkdownExpanded: isContentWidthExpanded } = useValues(notebookSettingsLogic)
    const { setIsMarkdownExpanded } = useActions(notebookSettingsLogic)
    const toggleContentWidth = (): void => {
        setIsMarkdownExpanded(!isContentWidthExpanded)
    }

    if (inPanel) {
        return (
            <ButtonPrimitive
                onClick={toggleContentWidth}
                iconOnly
                tooltip={isContentWidthExpanded ? 'Fix content width' : 'Fill content width'}
                tooltipPlacement="left"
            >
                <IconDocumentExpand
                    className="text-tertiary size-4 group-hover:text-primary z-10"
                    mode={isContentWidthExpanded ? 'expand' : 'collapse'}
                />
            </ButtonPrimitive>
        )
    }
    return (
        <LemonButton
            {...buttonProps}
            onClick={toggleContentWidth}
            icon={<IconDocumentExpand mode={isContentWidthExpanded ? 'expand' : 'collapse'} />}
            tooltip={isContentWidthExpanded ? 'Fix content width' : 'Fill content width'}
            tooltipPlacement="left"
        />
    )
}

export const NotebookVariablesButton = (
    props: Pick<LemonButtonProps, 'children' | 'size' | 'type'>
): JSX.Element | null => {
    const { content, variables, showVariables } = useValues(notebookLogic)
    const { setShowVariables } = useActions(notebookSettingsLogic)

    // Only the revamped cells read variables, so the toggle stays out of other notebooks.
    if (!isMarkdownNotebookContent(content)) {
        return null
    }

    return (
        <LemonButton
            {...props}
            onClick={() => setShowVariables(!showVariables)}
            active={showVariables}
            icon={<IconBrackets />}
            tooltip={showVariables ? 'Hide variables' : 'Show variables'}
            data-attr="notebook-variables-toggle"
        >
            {variables.length ? `Variables (${variables.length})` : 'Variables'}
        </LemonButton>
    )
}

type NotebookKernelInfoButtonProps = Pick<LemonButtonProps, 'children' | 'size' | 'type'> & {
    onBeforeShowKernelInfo?: () => void
}

export const NotebookKernelInfoButton = ({
    onBeforeShowKernelInfo,
    ...props
}: NotebookKernelInfoButtonProps): JSX.Element | null => {
    const { content } = useValues(notebookLogic)
    const { showKernelInfo } = useValues(notebookSettingsLogic)
    const { setShowKernelInfo } = useActions(notebookSettingsLogic)

    // The kernel info panel only renders for markdown (V2) notebooks, so hide the toggle elsewhere
    if (!isMarkdownNotebookContent(content)) {
        return null
    }

    return (
        <LemonButton
            {...props}
            onClick={() => {
                const nextShowKernelInfo = !showKernelInfo
                if (nextShowKernelInfo) {
                    onBeforeShowKernelInfo?.()
                }
                setShowKernelInfo(nextShowKernelInfo)
            }}
            active={showKernelInfo}
            icon={<IconTerminal />}
            tooltip={showKernelInfo ? 'Hide kernel info' : 'Show kernel info'}
            tooltipPlacement="left"
        />
    )
}

export const NotebookJupyterModeButton = (
    props: Pick<LemonButtonProps, 'children' | 'size' | 'type'>
): JSX.Element | null => {
    const { content } = useValues(notebookLogic)
    const { isJupyterMode } = useValues(notebookSettingsLogic)
    const { setIsJupyterMode } = useActions(notebookSettingsLogic)

    if (!isMarkdownNotebookContent(content)) {
        return null
    }

    return (
        <LemonButton
            {...props}
            onClick={() => setIsJupyterMode(!isJupyterMode)}
            active={isJupyterMode}
            icon={<IconNotebook />}
            tooltip={isJupyterMode ? 'Turn off Jupyter mode' : 'Lay out and edit this notebook like Jupyter'}
            tooltipPlacement="left"
            data-attr="notebook-jupyter-mode-toggle"
        />
    )
}
