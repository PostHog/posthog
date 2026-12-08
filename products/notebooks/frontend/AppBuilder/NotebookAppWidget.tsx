import { useActions, useValues } from 'kea'
import { useContext, useEffect, useRef } from 'react'

import { LemonBanner, LemonButton, Spinner } from '@posthog/lemon-ui'

import { userLogic } from 'scenes/userLogic'

import { aiConsentLogic } from '~/layout/ai/aiConsentLogic'

import { loadWidgetFrame } from '../NotebookNodeGeneratedWidget/notebookNodeGeneratedWidgetLogic'
import { NotebookWidgetTrustControls } from '../NotebookNodeGeneratedWidget/NotebookWidgetTrustControls'
import {
    getNotebookWidgetTrust,
    notebookWidgetTrustLogic,
} from '../NotebookNodeGeneratedWidget/notebookWidgetTrustLogic'
import { WidgetArtifactFrame } from '../NotebookNodeGeneratedWidget/WidgetArtifactFrame'
import { WidgetFrameSessionContext } from '../NotebookNodeGeneratedWidget/widgetFrameSession'
import { notebookAppWidgetLogic, type NotebookAppWidgetLogicProps } from './notebookAppWidgetLogic'
import { NotebookAppWidgetSource } from './NotebookAppWidgetSource'

export function NotebookAppWidget(props: NotebookAppWidgetLogicProps): JSX.Element {
    const { status, statusLoading, error } = useValues(notebookAppWidgetLogic(props))
    const { retryStatus, setError, setSourceOpen } = useActions(notebookAppWidgetLogic(props))
    const { user } = useValues(userLogic)
    const { dataProcessingAccepted } = useValues(aiConsentLogic)
    const { trustByUser, sessionBuildHashes } = useValues(notebookWidgetTrustLogic)
    const { trustBuild } = useActions(notebookWidgetTrustLogic)
    const versionId = status?.current_version_id ?? null
    const session = useContext(WidgetFrameSessionContext)(props.nodeId, versionId)
    const previousVersion = useRef(versionId)
    useEffect(() => {
        if (!props.versionId && versionId && previousVersion.current !== versionId) {
            session.refreshVersionBindings?.()
        }
        previousVersion.current = versionId
    }, [versionId, props.versionId, session.refreshVersionBindings])
    const inputNames = session.canvas?.inputs.map(({ name }) => name).sort() ?? []
    const frames = status?.frame_names ?? []
    const inputScope = JSON.stringify([
        props.project,
        props.shortId,
        props.nodeId,
        inputNames,
        frames,
        status?.input_bindings,
        session.canvas?.exports,
    ])
    const buildHash = status?.build_hash ?? null
    const trusted = getNotebookWidgetTrust({
        trustByUser,
        sessionBuildHashes,
        userId: user?.id ?? null,
        buildHash,
        inputScope,
    })
    const noDataAccess = status?.security_review?.severity === 'none' && !frames.length && !inputNames.length
    if (!status && statusLoading) {
        return <Spinner />
    }
    if (error) {
        return (
            <LemonBanner type="error" action={{ children: 'Retry', onClick: retryStatus }}>
                {error}
            </LemonBanner>
        )
    }
    if (!status?.artifact_url || !versionId) {
        return (
            <div
                className="NotebookAppBuilder__canvas-loading border rounded p-12 text-secondary text-center"
                role="status"
            >
                {status?.active_job || status?.lifecycle_status === 'building'
                    ? 'Building your app…'
                    : status?.error_detail ||
                      (dataProcessingAccepted
                          ? 'Describe your app above to generate its first version.'
                          : 'This canvas has no generated version. AI is turned off for this organization.')}
            </div>
        )
    }
    return (
        <div className="NotebookAppBuilder__canvas-content flex flex-col">
            <NotebookAppWidgetSource {...props} />
            {status.active_job && <LemonBanner type="info">Updating your app design…</LemonBanner>}
            {status.error_detail && <LemonBanner type="error">{status.error_detail}</LemonBanner>}
            {trusted.buildTrusted || noDataAccess ? (
                <>
                    <div className="flex justify-end p-2">
                        <LemonButton size="xsmall" onClick={() => setSourceOpen(true)}>
                            View app source
                        </LemonButton>
                    </div>
                    <WidgetArtifactFrame
                        artifactUrl={status.artifact_url}
                        title="Notebook app"
                        allowedFrames={frames}
                        canvas={session.canvas}
                        onError={(message) => setError(message || "Couldn't run the app. Retry to load it again.")}
                        onArtifactUnavailable={() => setError("Couldn't load the app build. Retry to load it again.")}
                        onReadFrame={async (name, offset, limit, _runId, signal) => {
                            if (status.input_bindings[name]?.hog?.trim()) {
                                throw new Error(
                                    'Canvas apps require untransformed dataframes. Move this transformation into the SQL source.'
                                )
                            }
                            return await session.read(name, offset, limit, (pageOffset, pageLimit, runId) =>
                                loadWidgetFrame(
                                    props.project,
                                    props.shortId,
                                    props.nodeId,
                                    versionId,
                                    name,
                                    pageOffset,
                                    pageLimit,
                                    runId,
                                    signal,
                                    !props.versionId
                                )
                            )
                        }}
                    />
                </>
            ) : (
                <NotebookWidgetTrustControls
                    variant="gate"
                    buildHash={buildHash}
                    isEditable={false}
                    securityReview={status.security_review ?? null}
                    inputNames={inputNames}
                    viewerLocal
                    onRun={() => buildHash && trustBuild(user?.id ?? null, buildHash, inputScope)}
                    onViewSource={() => setSourceOpen(true)}
                />
            )}
        </div>
    )
}
