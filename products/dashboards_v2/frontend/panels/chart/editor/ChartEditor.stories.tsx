import type { Meta, StoryObj } from '@storybook/react'
import { useState } from 'react'

import { userEvent } from 'storybook/test'

import type { ChartConfig } from '../chartSpec'
import { DEFAULT_VIZ_TYPES } from '../createChartPanel'
import { ChartEditor } from './ChartEditor'

function Editable({ viz }: { viz: ChartConfig['viz'] }): JSX.Element {
    const [config, setConfig] = useState<ChartConfig>({
        query: { language: 'hogql', query: 'select count() from events' },
        viz,
    })
    return (
        <div data-quill className="w-[21rem]">
            <ChartEditor panel={{ type: 'chart', config }} setConfig={setConfig} vizTypes={DEFAULT_VIZ_TYPES} />
        </div>
    )
}

const meta: Meta<typeof Editable> = {
    title: 'Products/Dashboards v2/ChartEditor',
    component: Editable,
    parameters: { testOptions: { snapshotBrowsers: [] } },
}
export default meta

type Story = StoryObj<typeof Editable>

/** Each section closed, showing what is set now. */
export const Closed: Story = { args: { viz: { type: 'bar', options: { stack: true } } } }

/** Each section open. The previews draw sample data, since no chart has drawn this panel's own. */
export const Opened: Story = {
    ...Closed,
    play: async ({ canvasElement }) => {
        for (const trigger of canvasElement.querySelectorAll('[data-attr^="dashboard-v2-editor-section-"]')) {
            await userEvent.click(trigger)
        }
    },
}
