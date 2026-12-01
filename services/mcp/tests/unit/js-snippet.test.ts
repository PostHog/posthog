import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

import { buildJsSnippet } from '@/lib/js-snippet'

// Imported at run time, because this package's compiler options reject the docs files.
const DOCS_SNIPPETS = new URL('../../../../docs/onboarding/product-analytics/_snippets/', import.meta.url)

describe('buildJsSnippet', () => {
    it('builds the same snippet as the docs onboarding builder', async () => {
        const { buildJsHtmlSnippet, DEFAULT_SNIPPET_METHODS } = await import(
            /* @vite-ignore */ fileURLToPath(new URL('js-snippet-builder.ts', DOCS_SNIPPETS))
        )
        const { SDK_DEFAULTS_DATE } = await import(
            /* @vite-ignore */ fileURLToPath(new URL('sdkDefaults.ts', DOCS_SNIPPETS))
        )

        expect(
            buildJsSnippet({ projectToken: 'phc_example', apiHost: 'https://us.i.posthog.com' }),
            'src/lib/js-snippet.ts no longer matches the docs onboarding builder, so copy the change across'
        ).toBe(
            buildJsHtmlSnippet({
                projectToken: 'phc_example',
                methods: DEFAULT_SNIPPET_METHODS,
                options: {
                    api_host: { content: 'https://us.i.posthog.com', enabled: true },
                    defaults: { content: SDK_DEFAULTS_DATE, enabled: true },
                    person_profiles: {
                        content: 'identified_only',
                        comment: "or 'always' to create profiles for anonymous users as well",
                        enabled: true,
                    },
                },
            })
        )
    })
})
