import { useValues } from 'kea'

import { LemonBanner } from '@posthog/lemon-ui'
import { Text } from '@posthog/quill'

import { CopyToClipboardInline } from 'lib/components/CopyToClipboard'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'

export function ServiceAccountKeyReady(props: ServiceAccountLogicProps): JSX.Element {
    const { createdKeyValue } = useValues(serviceAccountLogic(props))
    const todayRailNav = useQuillSurface()
    const key = (
        <div className="ph-no-capture ph-sensitive break-all rounded border p-3">
            <CopyToClipboardInline
                isValueSensitive
                selectable
                description="API key"
                className="font-mono break-all whitespace-normal"
            >
                {createdKeyValue ?? ''}
            </CopyToClipboardInline>
        </div>
    )

    return todayRailNav ? (
        <div className="flex flex-col gap-4">
            <Text size="xs">Copy this key now and store it securely. You won't be able to see it again.</Text>
            {key}
        </div>
    ) : (
        <div className="space-y-4">
            <LemonBanner type="warning">
                Copy this key now and store it securely. You won't be able to see it again.
            </LemonBanner>
            {key}
        </div>
    )
}
