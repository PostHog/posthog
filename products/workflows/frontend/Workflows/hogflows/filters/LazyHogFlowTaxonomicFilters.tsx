import { Suspense } from 'react'

import type { TaxonomicFilterRenderProps } from 'lib/components/TaxonomicFilter/types'
import { Spinner } from 'lib/lemon-ui/Spinner'
import { lazyWithRetry } from 'lib/utils/retryImport'

const HogFlowTaxonomicFilters = lazyWithRetry(() =>
    import('./HogFlowTaxonomicFilters').then((m) => ({ default: m.HogFlowTaxonomicFilters }))
)

export function LazyHogFlowTaxonomicFilters(props: TaxonomicFilterRenderProps): JSX.Element {
    return (
        <Suspense fallback={<Spinner />}>
            <HogFlowTaxonomicFilters {...props} />
        </Suspense>
    )
}
