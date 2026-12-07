import { Tabs, TabsList, TabsTrigger } from '@posthog/quill'

import { LemonTabs } from 'lib/lemon-ui/LemonTabs'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { OutputTab } from 'scenes/data-warehouse/editor/outputPaneLogic'

const TABS = [
    { key: OutputTab.Results, label: 'Results' },
    { key: OutputTab.Visualization, label: 'Visualization' },
]

/** Switches a SQL cell's output between its result table and its chart. */
export function NotebookSQLOutputTabs({
    activeTab,
    onChange,
}: {
    activeTab: OutputTab
    onChange: (tab: OutputTab) => void
}): JSX.Element {
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return (
            <Tabs value={activeTab} onValueChange={(tab) => onChange(tab as OutputTab)}>
                <TabsList aria-label="Output">
                    {TABS.map((tab) => (
                        <TabsTrigger key={tab.key} value={tab.key}>
                            {tab.label}
                        </TabsTrigger>
                    ))}
                </TabsList>
            </Tabs>
        )
    }

    return (
        <LemonTabs
            size="small"
            activeKey={activeTab}
            onChange={onChange}
            // The strip already carries the bottom border, and the bar draws
            // its own as a ::before, so two 1px lines stack without this.
            barClassName="mb-0 before:hidden"
            tabs={TABS}
        />
    )
}
