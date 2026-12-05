import './hogsWorkspace.scss'

import { useValues } from 'kea'

import { hogsLogic } from './hogsLogic'

export function HogConnectionNotice({ project }: { project: number }): JSX.Element | null {
    const { hogs, error } = useValues(hogsLogic({ project }))
    const reconnecting = Boolean(hogs && error)
    if (!reconnecting) {
        return null
    }
    return (
        <span className="HogsReconnecting" role="status">
            Reconnecting
        </span>
    )
}
