import type { ReactNode } from 'react'

import { Heading } from '@posthog/quill'

export function SetupSection({ title, children }: { title: string; children: ReactNode }): JSX.Element {
    return (
        <div className="flex flex-col gap-3">
            <Heading size="sm" render={<h3 />}>
                {title}
            </Heading>
            {children}
        </div>
    )
}
