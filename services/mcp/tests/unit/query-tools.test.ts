import { describe, expect, it } from 'vitest'

import { GENERATED_TOOLS } from '@/tools/generated/query-wrappers'
import { queryToolFor } from '@/tools/query-tools'
import { createCombinedQueryWrapper } from '@/tools/query-wrapper-factory'

describe('queryToolFor', () => {
    it('picks a tool that runs only the kind over a combined tool listed first', () => {
        const combined = createCombinedQueryWrapper({
            name: 'query-analytics',
            combines: [GENERATED_TOOLS['query-trends']!, GENERATED_TOOLS['query-funnel']!],
        })

        expect(queryToolFor([combined(), GENERATED_TOOLS['query-trends']!()], 'TrendsQuery')?.name).toBe('query-trends')
    })
})
