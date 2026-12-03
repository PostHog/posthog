import './hogsWorkspace.scss'

import { Spinner } from '@posthog/quill'

export function HogLoading({ label }: { label: string }): JSX.Element {
    return (
        <div className="HogsLoading" role="status">
            <Spinner />
            <span>{label}</span>
        </div>
    )
}
