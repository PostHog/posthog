import './hogWork.scss'

import { useActions } from 'kea'

import { Button } from '@posthog/quill'

import { hogsLogic } from './hogsLogic'

export function HogLoadError({ project }: { project: number }): JSX.Element {
    const { refresh } = useActions(hogsLogic({ project }))
    return (
        <section className="HogsWorkZero" role="alert">
            <h3>Could not load your Hogs.</h3>
            <p>Check your connection, then try again.</p>
            <Button variant="outline" onClick={refresh}>
                Retry
            </Button>
        </section>
    )
}
