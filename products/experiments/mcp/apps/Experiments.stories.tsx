import type { Meta, StoryObj } from '@storybook/react'

import { McpThemeDecorator } from '@posthog/mcp-ui/storybook/decorator'

import {
    archivedExperiment,
    bayesianFallbackResults,
    completeNoConclusionExperiment,
    completedExperiment,
    controlOnlyExperiment,
    draftExperiment,
    emptyList,
    exposureFrozenExperiment,
    frequentistResults,
    inconclusiveExperiment,
    loadFakeExperimentDetail,
    longContentExperiment,
    longList,
    lostExperiment,
    manyMetricsResults,
    minimalExperiment,
    missingStatsResults,
    noStatusExperiment,
    noVariantsExperiment,
    nullishExperiment,
    pausedExperiment,
    resultsGetResults,
    runningExperiment,
    sampleListData,
    stoppedEarlyExperiment,
} from './fixtures'
import { ExperimentListView, ExperimentResultsView, ExperimentView } from './index'

const meta: Meta = {
    title: 'MCP Apps/Experiments',
    decorators: [McpThemeDecorator],
    parameters: {
        testOptions: {
            // McpThemeDecorator doesn't have dark mode built-in by default so just disable this to avoid duplicated snapshots
            skipDarkMode: true,
        },
    },
}
export default meta

type Story = StoryObj<{}>

export const Running: Story = {
    render: () => <ExperimentView experiment={runningExperiment} />,
    name: 'Running experiment',
}

export const Completed: Story = {
    render: () => <ExperimentView experiment={completedExperiment} />,
    name: 'Completed with winner',
}

export const Draft: Story = {
    render: () => <ExperimentView experiment={draftExperiment} />,
    name: 'Draft experiment',
}

export const DetailLongContent: Story = {
    render: () => <ExperimentView experiment={longContentExperiment} />,
    name: 'Detail: long content',
}

export const DetailNoVariants: Story = {
    render: () => <ExperimentView experiment={noVariantsExperiment} />,
    name: 'Detail: no variants',
}

export const DetailControlOnly: Story = {
    render: () => <ExperimentView experiment={controlOnlyExperiment} />,
    name: 'Detail: control only',
}

export const DetailMinimal: Story = {
    render: () => <ExperimentView experiment={minimalExperiment} />,
    name: 'Detail: id and name only',
}

export const DetailNullishFields: Story = {
    render: () => <ExperimentView experiment={nullishExperiment} />,
    name: 'Detail: nullish fields',
}

export const DetailStoppedEarly: Story = {
    render: () => <ExperimentView experiment={stoppedEarlyExperiment} />,
    name: 'Detail: stopped early',
}

export const DetailLost: Story = {
    render: () => <ExperimentView experiment={lostExperiment} />,
    name: 'Detail: lost',
}

export const DetailInconclusive: Story = {
    render: () => <ExperimentView experiment={inconclusiveExperiment} />,
    name: 'Detail: inconclusive',
}

export const DetailCompleteNoConclusion: Story = {
    render: () => <ExperimentView experiment={completeNoConclusionExperiment} />,
    name: 'Detail: complete with no conclusion',
}

export const DetailArchived: Story = {
    render: () => <ExperimentView experiment={archivedExperiment} />,
    name: 'Detail: archived',
}

export const DetailPaused: Story = {
    render: () => <ExperimentView experiment={pausedExperiment} />,
    name: 'Detail: paused',
}

export const DetailExposureFrozen: Story = {
    render: () => <ExperimentView experiment={exposureFrozenExperiment} />,
    name: 'Detail: exposure frozen',
}

export const DetailNoStatus: Story = {
    render: () => <ExperimentView experiment={noStatusExperiment} />,
    name: 'Detail: no status field',
}

export const List: Story = {
    render: () => <ExperimentListView data={sampleListData} />,
    name: 'Experiment list',
}

export const ListLong: Story = {
    render: () => <ExperimentListView data={longList} />,
    name: 'List: 30 of 140 experiments',
}

export const ListLongClickable: Story = {
    render: () => <ExperimentListView data={longList} onExperimentClick={loadFakeExperimentDetail} />,
    name: 'List: 30 of 140 experiments, clickable',
}

export const ListEmpty: Story = {
    render: () => <ExperimentListView data={emptyList} />,
    name: 'List: empty',
}

export const Results: Story = {
    render: () => <ExperimentResultsView data={frequentistResults} />,
    name: 'Experiment results',
}

export const ResultsFallback: Story = {
    render: () => <ExperimentResultsView data={bayesianFallbackResults} />,
    name: 'Experiment results (preliminary)',
}

export const ResultsGet: Story = {
    render: () => <ExperimentResultsView data={resultsGetResults} />,
    name: 'Experiment results (experiment-results-get)',
}

export const ResultsManyMetrics: Story = {
    render: () => <ExperimentResultsView data={manyMetricsResults} />,
    name: 'Results: many metrics',
}

export const ResultsMissingStats: Story = {
    render: () => <ExperimentResultsView data={missingStatsResults} />,
    name: 'Results: missing stats',
}
