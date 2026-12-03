import { ReactNode } from 'react'

import { IconWarning } from '@posthog/icons'
import {
    Callout,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Heading,
    Tabs,
    TabsList,
    TabsTrigger,
    Text,
} from '@posthog/quill'

import type { NotebookAppLayoutApi } from '../generated/api.schemas'

/** The published app's title, controls, notices and tabs, above its canvas. */
export function QuillPublishedNotebookAppIntro({
    title,
    layout,
    controls,
    showInputsNotice,
    showError,
    activeTab,
    setActiveTab,
}: {
    title: string
    layout: NotebookAppLayoutApi
    controls: ReactNode
    showInputsNotice: boolean
    showError: boolean
    activeTab: string
    setActiveTab: (tabId: string) => void
}): JSX.Element {
    return (
        <div data-quill className="flex flex-col gap-4">
            <div className="flex flex-col gap-1">
                <Heading size="2xl" render={<h1 className="m-0" />}>
                    {title}
                </Heading>
                {layout.description && (
                    <Text size="xs" render={<p className="m-0" />}>
                        {layout.description}
                    </Text>
                )}
            </div>
            {controls}
            {showInputsNotice && (
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    Filters update native SQL and its connected widgets. Run Python and connected queries to apply your
                    current inputs.
                </Text>
            )}
            {showError && (
                <Callout tone="destructive">
                    <CalloutIcon>
                        <IconWarning />
                    </CalloutIcon>
                    <CalloutContent>
                        <CalloutDescription>
                            Could not update results. The last available results are still shown. Try again or reload
                            the app for the latest version.
                        </CalloutDescription>
                    </CalloutContent>
                </Callout>
            )}
            <div className="border-b border-border">
                <Tabs value={activeTab} onValueChange={(tabId: string) => setActiveTab(tabId)}>
                    <TabsList variant="line" aria-label="App tabs">
                        {layout.tabs.map((tab) => (
                            <TabsTrigger key={tab.id} value={tab.id}>
                                {tab.title}
                            </TabsTrigger>
                        ))}
                    </TabsList>
                </Tabs>
            </div>
        </div>
    )
}
