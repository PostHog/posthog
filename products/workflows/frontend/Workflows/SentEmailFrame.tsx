import clsx from 'clsx'
import { useValues } from 'kea'
import { useMemo } from 'react'

import { LemonBanner, Spinner } from '@posthog/lemon-ui'

import { emailPreviewDocument } from 'lib/components/EmailPreview/emailPreviewDocument'

import { SentEmailContentLogicProps, sentEmailContentLogic } from './sentEmailContentLogic'

/** A sent email in a sandboxed frame. */
export function SentEmailFrame({
    className,
    ...logicProps
}: SentEmailContentLogicProps & { className?: string }): JSX.Element {
    const { html, htmlLoading, htmlFailed } = useValues(sentEmailContentLogic(logicProps))
    const srcDoc = useMemo(() => (html === null ? null : emailPreviewDocument(html)), [html])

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
        <iframe
            title="Rendered email"
            sandbox=""
            srcDoc={srcDoc}
            // The recorder serializes `srcdoc`, and a sent email holds the recipient's values.
            className={clsx('ph-no-capture w-full h-full bg-white', className)}
        />
    )
}
