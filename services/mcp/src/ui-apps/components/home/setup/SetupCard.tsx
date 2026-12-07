import type { ReactNode } from 'react'

import { Card, CardContent, CardTitle } from '@posthog/quill'

import { Hoggie, type HoggieImage } from '../Hoggie'

export function SetupCard({
    title,
    image,
    children,
}: {
    title: string
    image: HoggieImage
    children: ReactNode
}): JSX.Element {
    return (
        <Card className="@container">
            <CardContent className="flex flex-1 gap-4">
                <div className="flex min-w-0 flex-1 flex-col gap-3">
                    <CardTitle>
                        <h3>{title}</h3>
                    </CardTitle>
                    {children}
                </div>
                <Hoggie image={image} className="hidden h-24 shrink-0 self-end @sm:block" />
            </CardContent>
        </Card>
    )
}
