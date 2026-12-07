import clsx from 'clsx'
import { useValues } from 'kea'
import { useMemo } from 'react'

import { LemonBanner, Spinner } from '@posthog/lemon-ui'

import { emailPreviewDocument } from 'lib/components/EmailPreview/emailPreviewDocument'
import { RemoteImagesButton } from 'lib/components/EmailPreview/RemoteImagesButton'
import { useRemoteImagesConsent } from 'lib/components/EmailPreview/useRemoteImagesConsent'

import { SentEmailContentLogicProps, sentEmailContentLogic } from './sentEmailContentLogic'

/** A sent email in a sandboxed frame, with images from other sites blocked until the viewer loads them. */
export function SentEmailFrame({
    className,
    dataAttr,
    ...logicProps
}: SentEmailContentLogicProps & { className?: string; dataAttr: string }): JSX.Element {
    const { html, htmlLoading, htmlFailed } = useValues(sentEmailContentLogic(logicProps))
    const [loadRemote, setLoadRemote] = useRemoteImagesConsent(html ?? '')
    const srcDoc = useMemo(
        () => (html === null ? null : emailPreviewDocument(html, { loadRemote })),
        [html, loadRemote]
    )

    if (htmlFailed) {
        return (
            <LemonBanner type="error">
                Couldn't load this email. PostHog may no longer keep a copy of it. Close it and try again.
            </LemonBanner>
        )
    }
    if (htmlLoading || srcDoc === null) {
        return (
            <div className="flex justify-center p-8">
                <Spinner className="text-2xl" />
            </div>
        )
    }
    return (
        <div className="flex flex-col gap-2 h-full">
            <div className="flex justify-end">
                <RemoteImagesButton loadRemote={loadRemote} onChange={setLoadRemote} dataAttr={dataAttr} />
            </div>
            <iframe
                title="Rendered email"
                sandbox=""
                srcDoc={srcDoc}
                // The recorder serializes `srcdoc`, and a sent email holds the recipient's values.
                className={clsx('ph-no-capture w-full flex-1 bg-white', className)}
            />
        </div>
    )
}
