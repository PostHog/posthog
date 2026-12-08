import { toParams } from 'lib/utils/url'
import { urls } from 'scenes/urls'

import { ExperimentMetric, ProductItemCategory, ProductKey } from '~/queries/schema/schema-general'
import { ActivityScope, ExperimentsTabs, FileSystemIconColor, ProductManifest } from '~/types'

import type { ExperimentTab } from './frontend/constants'

export const manifest: ProductManifest = {
    name: 'Experiments',
    activityDescribers: {
        [ActivityScope.EXPERIMENT]: () =>
            import('scenes/experiments/experimentActivityDescriber').then(
                (module) => module.experimentActivityDescriber
            ),
    },
    scenes: {
        Experiments: {
            import: () => import('./frontend/scenes/ExperimentsScene'),
            projectBased: true,
            name: 'Experiments',
            activityScope: ActivityScope.EXPERIMENT,
            description:
                'Experiments help you test changes to your product to see which changes will lead to optimal results. Automatic statistical calculations let you see if the results are valid or due to chance.',
            iconType: 'experiment',
            docsHref: 'https://posthog.com/docs/experiments',
        },
        ExperimentsSharedMetric: {
            import: () => import('./frontend/scenes/ExperimentsSharedMetricScene'),
            projectBased: true,
            name: '',
            activityScope: ActivityScope.EXPERIMENT,
        },
        ExperimentsStaffTools: {
            import: () => import('./frontend/scenes/ExperimentsStaffToolsScene'),
            instanceLevel: true,
            name: 'Experiments staff tools',
        },
    },
    routes: {
        '/experiments': ['Experiments', 'experiments'],
        '/experiments/staff': ['ExperimentsStaffTools', 'experimentsStaffTools'],
    },
    urls: {
        experiment: (
            id: string | number,
            formMode?: string | null,
            options?: {
                metric?: ExperimentMetric
                name?: string
                tab?: ExperimentTab
            }
        ): string => {
            const baseUrl = formMode ? `/experiments/${id}/${formMode}` : `/experiments/${id}`
            const params = options ? toParams(options) : ''
            return params ? `${baseUrl}?${params}` : baseUrl
        },
        // Tab deep links, kept as separate builders so the MCP `generate-app-url` catalog lists them.
        experimentRecordingsTab: (id: string | number): string => urls.experiment(id, null, { tab: 'recordings' }),
        experimentSettingsTab: (id: string | number): string => urls.experiment(id, null, { tab: 'settings' }),
        experimentFeedbackTab: (id: string | number): string => urls.experiment(id, null, { tab: 'feedback' }),
        experiments: (tab?: ExperimentsTabs): string => (tab ? `/experiments?tab=${tab}` : '/experiments'),
        experimentsStaffTools: (): string => '/experiments/staff',
        experimentsSharedMetrics: (): string => '/experiments/shared-metrics',
        experimentsSharedMetric: (id: string | number, action?: string): string =>
            action ? `/experiments/shared-metrics/${id}/${action}` : `/experiments/shared-metrics/${id}`,
    },
    fileSystemTypes: {
        experiment: {
            name: 'Experiment',
            iconType: 'experiment',
            href: (ref: string) => urls.experiment(ref),
            listHref: () => urls.experiments(),
            listSearchParam: 'search',
            iconColor: ['var(--color-product-experiments-light)', 'var(--color-product-experiments-dark)'],
            filterKey: 'experiment',
        },
    },
    treeItemsNew: [
        {
            path: `Experiment`,
            type: 'experiment',
            href: urls.experiment('new'),
            iconType: 'experiment',
            iconColor: [
                'var(--color-product-experiments-light)',
                'var(--color-product-experiments-dark)',
            ] as FileSystemIconColor,
            sceneKeys: ['Experiments', 'Experiment'],
        },
    ],
    treeItemsProducts: [
        {
            path: `Experiments`,
            intents: [ProductKey.EXPERIMENTS],
            category: ProductItemCategory.PRODUCT_ENGINEERING,
            type: 'experiment',
            href: urls.experiments(),
            searchKeywords: ['a/b testing', 'ab test', 'split test'],
            searchTabs: [
                { name: 'Shared metrics', href: urls.experiments(ExperimentsTabs.SharedMetrics) },
                { name: 'Holdout groups', href: urls.experiments(ExperimentsTabs.Holdouts) },
            ],
            iconType: 'experiment',
            iconColor: [
                'var(--color-product-experiments-light)',
                'var(--color-product-experiments-dark)',
            ] as FileSystemIconColor,
            sceneKey: 'Experiments',
            sceneKeys: ['Experiments', 'Experiment'],
        },
    ],
}
