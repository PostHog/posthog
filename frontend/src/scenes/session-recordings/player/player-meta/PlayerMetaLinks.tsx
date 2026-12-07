import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import {
    IconCheck,
    IconDownload,
    IconEllipsis,
    IconGraph,
    IconMinusSmall,
    IconNotebook,
    IconPlusSmall,
    IconTrash,
} from '@posthog/icons'
import { LemonButton, LemonButtonProps, LemonDialog, LemonMenu, LemonMenuItems } from '@posthog/lemon-ui'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { getVideoExportDisabledReason } from 'lib/components/ExportButton/exportStatus'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { IconBlank } from 'lib/lemon-ui/icons'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { useNotebookNode } from 'scenes/notebooks/Nodes/NotebookNodeContext'
import { NotebookSelectButton } from 'scenes/notebooks/NotebookSelectButton/NotebookSelectButton'
import { NotebookNodeType } from 'scenes/notebooks/types'
import { sessionPlayerModalLogic } from 'scenes/session-recordings/player/modal/sessionPlayerModalLogic'
import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'
import { PlaylistPopoverButton } from 'scenes/session-recordings/player/playlist-popover/PlaylistPopover'
import {
    SessionRecordingPlayerMode,
    sessionRecordingPlayerLogic,
} from 'scenes/session-recordings/player/sessionRecordingPlayerLogic'
import { personsModalLogic } from 'scenes/trends/persons-modal/personsModalLogic'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { tracingUrlForSession } from 'products/tracing/frontend/traceLinks'

import { PlayerMetaBreakpoints } from './PlayerMeta'

export function PinToPlaylistButton({
    size = 'xsmall',
    type,
    labelled = false,
    iconOnly = false,
}: Pick<LemonButtonProps, 'size' | 'type'> & { labelled?: boolean; iconOnly?: boolean } = {}): JSX.Element {
    const { logicProps } = useValues(sessionRecordingPlayerLogic)

    const tooltip = logicProps.pinned ? 'Remove from collection' : 'Add to collection'
    const description = logicProps.pinned ? 'Remove from collection' : 'Add to collection'

    return logicProps.setPinned && !logicProps.pinned ? (
        <LemonButton
            size={size}
            type={type}
            onClick={() => {
                logicProps.setPinned?.(true)
            }}
            tooltip={tooltip}
            data-attr="pin-to-this-list"
            icon={<IconPlusSmall />}
        >
            {labelled ? description : null}
        </LemonButton>
    ) : (
        <AccessControlAction
            resourceType={AccessControlResourceType.SessionRecording}
            minAccessLevel={AccessControlLevel.Editor}
        >
            <PlaylistPopoverButton
                tooltip={tooltip}
                setPinnedInCurrentPlaylist={logicProps.setPinned}
                icon={logicProps.pinned ? <IconMinusSmall /> : <IconPlusSmall />}
                size={size}
                type={type}
            >
                {iconOnly ? null : description}
            </PlaylistPopoverButton>
        </AccessControlAction>
    )
}

export function InsertInNotebookPlaylistButton({ size }: { size: PlayerMetaBreakpoints }): JSX.Element | null {
    const { sessionRecordingId } = useValues(sessionRecordingPlayerLogic)
    const nodeLogic = useNotebookNode()

    if (size !== 'normal' || nodeLogic?.props.nodeType !== NotebookNodeType.RecordingPlaylist) {
        return null
    }

    return (
        <LemonButton
            size="xsmall"
            icon={<IconNotebook />}
            onClick={() => {
                nodeLogic.actions.insertAfter({
                    type: NotebookNodeType.Recording,
                    attrs: { id: sessionRecordingId },
                })
            }}
            tooltip="Comment in a notebook"
            data-attr="player-meta-add-replay-to-notebook"
        />
    )
}

const AddToNotebookButton = ({ fullWidth = false }: Pick<LemonButtonProps, 'fullWidth'>): JSX.Element => {
    const { sessionRecordingId } = useValues(sessionRecordingPlayerLogic)
    const { setPause } = useActions(sessionRecordingPlayerLogic)

    const { closeSessionPlayer } = useActions(sessionPlayerModalLogic())

    return (
        <NotebookSelectButton
            fullWidth={fullWidth}
            size="xsmall"
            icon={<IconNotebook />}
            resource={{
                type: NotebookNodeType.Recording,
                attrs: { id: sessionRecordingId, __init: { expanded: true } },
            }}
            onClick={() => setPause()}
            onNotebookOpened={() => {
                closeSessionPlayer()
                personsModalLogic.findMounted()?.actions.closeModal()
            }}
        >
            Add to notebook
        </NotebookSelectButton>
    )
}

export const MenuActions = ({
    size,
    extraItems = [],
}: {
    size: PlayerMetaBreakpoints
    extraItems?: LemonMenuItems
}): JSX.Element => {
    const { logicProps, isMuted, hasReachedExportFullVideoLimit, sessionPlayerData } =
        useValues(sessionRecordingPlayerLogic)
    const { deleteRecording, setIsFullScreen, exportRecordingToFile, exportRecordingToVideoFile, setMuted } =
        useActions(sessionRecordingPlayerLogic)
    const { skipInactivitySetting } = useValues(playerSettingsLogic)
    const { setSkipInactivitySetting } = useActions(playerSettingsLogic)
    const tracesLinkEnabled = useFeatureFlag('SESSION_REPLAY_APM_TRACES_LINK')

    // Creating an export requires editor access to the export resource.
    const exportAccessControlDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.Export,
        AccessControlLevel.Editor
    )

    const isStandardMode =
        (logicProps.mode ?? SessionRecordingPlayerMode.Standard) === SessionRecordingPlayerMode.Standard

    const tooLongToExportReason = getVideoExportDisabledReason(sessionPlayerData?.durationMs)

    // Hidden rather than disabled without tracing access, the same as ViewTraceButton.
    const showTracesLink =
        tracesLinkEnabled &&
        !getAccessControlDisabledReason(AccessControlResourceType.Tracing, AccessControlLevel.Viewer)
    const { sessionRecordingId, start: recordingStart, end: recordingEnd } = sessionPlayerData ?? {}
    // Requests that start just before the first snapshot or finish after the last one still belong to the session.
    const tracesUrl =
        showTracesLink && sessionRecordingId && recordingStart && recordingEnd
            ? tracingUrlForSession(sessionRecordingId, {
                  dateRange: {
                      date_from: recordingStart.subtract(5, 'minute').toISOString(),
                      date_to: recordingEnd.add(5, 'minute').toISOString(),
                  },
              })
            : null

    const onDelete = useMemo(
        () => () => {
            setIsFullScreen(false)
            LemonDialog.open({
                title: 'Delete recording',
                description: 'Are you sure you want to delete this recording? This cannot be undone.',
                secondaryButton: {
                    children: 'Cancel',
                },
                primaryButton: {
                    children: 'Delete',
                    status: 'danger',
                    onClick: deleteRecording,
                },
            })
        },
        [deleteRecording, setIsFullScreen]
    )

    const items: LemonMenuItems = useMemo(() => {
        const itemsArray: LemonMenuItems = [
            {
                label: () => <AddToNotebookButton fullWidth={true} />,
            },
            ...extraItems,
            showTracesLink && {
                label: 'View traces',
                icon: <IconGraph />,
                'data-attr': 'replay-view-traces',
                ...(tracesUrl
                    ? { to: tracesUrl, targetBlank: true }
                    : { disabledReason: 'The recording is still loading' }),
            },
            {
                label: 'Skip inactivity',
                'data-attr': 'skip-inactivity-menu-item',
                title: 'Skip inactive parts of the recording',
                onClick: () => {
                    return setSkipInactivitySetting(!skipInactivitySetting)
                },
                status: skipInactivitySetting ? 'danger' : 'default',
                icon: skipInactivitySetting ? <IconCheck /> : <IconBlank />,
            },
            {
                label: isMuted ? 'Unmute audio' : 'Mute audio',
                'data-attr': 'mute-audio-menu-item',
                title: isMuted ? 'Unmute audio' : 'Mute audio',
                onClick: () => {
                    setMuted(!isMuted)
                },
                icon: <IconBlank />,
            },
            isStandardMode && {
                label: 'PostHog .json',
                status: 'default',
                icon: <IconDownload />,
                onClick: () => exportRecordingToFile(),
                tooltip:
                    'Export PostHog recording data to a JSON file. This can be loaded later into PostHog for playback.',
                disabledReason: exportAccessControlDisabledReason ?? undefined,
                'data-attr': 'replay-export-posthog-json',
            },
            isStandardMode && {
                label: 'Export to MP4',
                status: hasReachedExportFullVideoLimit ? 'danger' : 'default',
                icon: <IconDownload />,
                onClick: () => exportRecordingToVideoFile(),
                tooltip: hasReachedExportFullVideoLimit
                    ? 'You have reached your export limit.'
                    : 'Export PostHog recording data to MP4 video file.',
                disabledReason:
                    (hasReachedExportFullVideoLimit ? 'You have reached your export limit.' : undefined) ??
                    tooLongToExportReason ??
                    exportAccessControlDisabledReason ??
                    undefined,
                'data-attr': 'replay-export-mp4',
                className: hasReachedExportFullVideoLimit ? 'replay-export-limit-reached-button' : '',
            },
        ]

        if (logicProps.playerKey !== 'modal') {
            isStandardMode &&
                itemsArray.push({
                    label: 'Delete recording',
                    status: 'danger',
                    onClick: onDelete,
                    icon: <IconTrash />,
                    disabledReason: getAccessControlDisabledReason(
                        AccessControlResourceType.SessionRecording,
                        AccessControlLevel.Editor
                    ),
                    tooltip: 'Delete recording',
                    'data-attr': 'replay-delete-recording',
                })
        }
        return itemsArray
        // oxlint-disable-next-line exhaustive-deps
    }, [
        extraItems,
        logicProps.playerKey,
        onDelete,
        exportRecordingToFile,
        size,
        skipInactivitySetting,
        isMuted,
        setMuted,
        hasReachedExportFullVideoLimit,
        tooLongToExportReason,
        exportAccessControlDisabledReason,
        showTracesLink,
        tracesUrl,
    ])

    return (
        <LemonMenu items={items} buttonSize="xsmall">
            <LemonButton data-attr="player-meta-more-menu" size="xsmall" icon={<IconEllipsis />} />
        </LemonMenu>
    )
}
