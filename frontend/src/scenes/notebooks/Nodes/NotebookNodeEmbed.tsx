import { useActions } from 'kea'
import { useEffect, useMemo, useState } from 'react'

import { LemonButton, LemonInput, SpinnerOverlay } from '@posthog/lemon-ui'
import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, Input, Spinner } from '@posthog/quill'

import { sanitizeNotebookLinkHref } from 'lib/components/MarkdownNotebook/markdown'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { createPostHogWidgetNode } from 'scenes/notebooks/Nodes/NodeWrapper'

import { NotebookNodeAttributeProperties, NotebookNodeProps, NotebookNodeType } from '../types'
import { notebookNodeLogic } from './notebookNodeLogic'

type NotebookNodeEmbedAttributes = {
    src?: string
    width?: string | number
    height?: string | number
}

const parseIframeString = (input: string): NotebookNodeEmbedAttributes | null => {
    const parser = new DOMParser()
    const doc = parser.parseFromString(input, 'text/html')
    const firstIframe = doc.getElementsByTagName('iframe')

    if (firstIframe[0]) {
        return {
            src: firstIframe[0].src,
            height: firstIframe[0].height,
        }
    }

    return null
}

const Component = ({ attributes }: NotebookNodeProps<NotebookNodeEmbedAttributes>): JSX.Element => {
    const { src } = attributes
    const { setTitlePlaceholder, toggleEditing } = useActions(notebookNodeLogic)
    const [loaded, setLoaded] = useState(false)
    const quillSurface = useQuillSurface()

    const validUrl = useMemo(() => {
        const sanitizedSrc = typeof src === 'string' ? sanitizeNotebookLinkHref(src) : null
        return sanitizedSrc ? new URL(sanitizedSrc) : null
    }, [src])

    useEffect(() => {
        if (validUrl) {
            setTitlePlaceholder(validUrl?.hostname)
        } else {
            setTitlePlaceholder('Embedded iframe')
        }
        // oxlint-disable-next-line exhaustive-deps
    }, [validUrl])

    return (
        <>
            {validUrl ? (
                <>
                    <iframe
                        className="w-full h-full"
                        src={validUrl.toString()}
                        title="Embedded content"
                        allowFullScreen
                        onLoad={() => {
                            setLoaded(true)
                        }}
                        sandbox="allow-scripts allow-popups allow-forms"
                    />
                    {!loaded && quillSurface ? (
                        <div data-quill className="absolute inset-0 flex items-center justify-center">
                            <Spinner className="size-6" />
                        </div>
                    ) : !loaded ? (
                        <SpinnerOverlay />
                    ) : null}
                </>
            ) : quillSurface ? (
                <Empty>
                    <EmptyHeader>
                        <EmptyDescription>{src ? 'The given URL is not valid.' : 'No URL configured'}</EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <Button variant="primary" onClick={() => toggleEditing(true)}>
                            Configure
                        </Button>
                    </EmptyContent>
                </Empty>
            ) : (
                <div className="flex-1 flex flex-col justify-center items-center">
                    {src ? <p>The given URL is not valid.</p> : <p>No URL configured</p>}
                    <LemonButton type="primary" onClick={() => toggleEditing(true)}>
                        Configure
                    </LemonButton>
                </div>
            )}
        </>
    )
}

const Settings = ({
    attributes,
    updateAttributes,
}: NotebookNodeAttributeProperties<NotebookNodeEmbedAttributes>): JSX.Element => {
    const [localUrl, setLocalUrl] = useState(attributes.src)
    const { toggleEditing } = useActions(notebookNodeLogic)
    const quillSurface = useQuillSurface()

    const save = (): void => {
        if (!localUrl) {
            return
        }
        const params = parseIframeString(localUrl) ?? {
            src: localUrl,
        }
        setLocalUrl(params.src)
        updateAttributes(params)
        toggleEditing(false)
    }

    useEffect(() => setLocalUrl(attributes.src), [attributes.src])

    const hasChanges = localUrl !== attributes.src
    const saveDisabledReason = !hasChanges ? 'Not changed' : null

    if (quillSurface) {
        return (
            <div data-quill className="p-3 flex items-center flex-wrap gap-2">
                <Input
                    size="sm"
                    value={localUrl ?? ''}
                    onChange={(event) => setLocalUrl(event.target.value)}
                    onKeyDown={(event) => {
                        if (event.key === 'Enter') {
                            save()
                        }
                    }}
                    placeholder="Enter URL or <iframe> code"
                    aria-label="URL or iframe code"
                    className="flex-1"
                    autoFocus
                />
                <Button variant="primary" onClick={save} disabledReason={saveDisabledReason}>
                    Save
                </Button>
            </div>
        )
    }

    return (
        <div className="p-3 flex items-center flex-wrap gap-2">
            <LemonInput
                value={localUrl}
                onChange={setLocalUrl}
                onPressEnter={save}
                placeholder="Enter URL or <iframe> code"
                className="flex-1"
                autoFocus
            />
            <LemonButton type="primary" onClick={save} disabledReason={saveDisabledReason}>
                Save
            </LemonButton>
        </div>
    )
}

export const NotebookNodeEmbed = createPostHogWidgetNode<NotebookNodeEmbedAttributes>({
    nodeType: NotebookNodeType.Embed,
    titlePlaceholder: 'Embed',
    Component,
    Settings,
    serializedText: (attrs) => `(embedded iframe:${attrs.src})`,
    heightEstimate: 400,
    minHeight: 100,
    resizeable: true,
    expandable: false,
    autoHideMetadata: false,
    attributes: {
        src: {},
        width: {},
        height: {},
    },
})
