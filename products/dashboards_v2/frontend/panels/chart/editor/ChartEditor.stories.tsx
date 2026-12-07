import type { Meta, StoryObj } from '@storybook/react'
import { useState } from 'react'
import { z } from 'zod'

import { userEvent } from 'storybook/test'

import type { ChartConfig } from '../chartSpec'
import { DEFAULT_VIZ_TYPES } from '../createChartPanel'
import type { DisplayOptions } from '../options/displayOptions'
import { lineSpec } from '../viz/line/lineSpec'
import { thresholdsSchema } from '../viz/metric/metricSpec'
import { ThresholdsEditor } from '../viz/metric/ThresholdsEditor'
import { type VizDefinition, defineViz } from '../vizTypes'
import { ChartEditor } from './ChartEditor'

const everyControlOptionsSchema = z.strictObject({
    stack: z.boolean().optional().describe('Stack series'),
    curve: z.enum(['linear', 'monotone']).optional().describe('Curve'),
    thresholds: thresholdsSchema.optional(),
    yAxis: z
        .strictObject({
            label: z.string().optional().describe('Label'),
            min: z.number().optional().describe('Minimum'),
            max: z.number().optional().describe('Maximum'),
        })
        .optional()
        .meta({ group: 'Y-axis' }),
})

const EVERY_CONTROL = defineViz<z.infer<typeof everyControlOptionsSchema>>({
    type: 'every-control',
    label: 'Every control',
    section: 'Time series',
    size: lineSpec.size,
    optionsSchema: everyControlOptionsSchema,
    optionEditors: { thresholds: ThresholdsEditor },
    Component: () => null,
})

function Editable({
    viz,
    vizTypes = DEFAULT_VIZ_TYPES,
    displayOptions,
}: {
    viz: ChartConfig['viz']
    vizTypes?: VizDefinition[]
    displayOptions?: DisplayOptions
}): JSX.Element {
    const [config, setConfig] = useState<ChartConfig>({
        query: { language: 'hogql', query: 'select count() from events' },
        viz,
    })
    return (
        <div data-quill className="w-[21rem]">
            <ChartEditor
                panel={{ type: 'chart', config }}
                setConfig={setConfig}
                vizTypes={vizTypes}
                displayOptions={displayOptions}
            />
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

export const Closed: Story = { args: { viz: { type: 'bar', options: { stack: true } } } }

/** The previews draw sample data, since no chart has drawn this panel's own. */
export const Opened: Story = {
    ...Closed,
    play: async ({ canvasElement }) => {
        // A section's groups are only there to open once the section is open.
        const closed = '[data-attr^="dashboard-v2-editor-section-"]:not([aria-expanded="true"])'
        for (
            let trigger = canvasElement.querySelector(closed);
            trigger;
            trigger = canvasElement.querySelector(closed)
        ) {
            await userEvent.click(trigger)
        }
    },
}

/** A switch, a dropdown, a chart kind's own form, and a section of text and number fields. */
export const EveryControl: Story = {
    ...Opened,
    args: {
        viz: {
            type: 'every-control',
            options: { thresholds: [{ above: 100, color: 'red' }], yAxis: { label: 'Requests', max: 500 } },
        },
        vizTypes: [EVERY_CONTROL],
        displayOptions: { shown: 'all' },
    },
}

export const EveryOption: Story = { ...Opened, args: { ...Closed.args, displayOptions: { shown: 'all' } } }
