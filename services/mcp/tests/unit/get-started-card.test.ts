import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

import { buildJsSnippet } from '@/lib/js-snippet'
import { cardActions } from '@/ui-apps/apps/get-started-card'

// Imported at run time, because this package's compiler options reject the docs files.
const DOCS_SNIPPETS = new URL('../../../../docs/onboarding/product-analytics/_snippets/', import.meta.url)

describe('get-started card', () => {
    it.each([
        { shellAccess: 'yes', github: true, expected: ['copy_hog_prompt', 'connect_github', 'copy_snippet'] },
        { shellAccess: 'maybe', github: true, expected: ['copy_hog_prompt', 'connect_github', 'copy_snippet'] },
        { shellAccess: 'no', github: true, expected: ['connect_github', 'copy_snippet', 'copy_hog_prompt'] },
        { shellAccess: 'no', github: false, expected: ['copy_snippet', 'copy_hog_prompt'] },
    ] as const)(
        'orders the actions for shell access $shellAccess with a GitHub link: $github',
        ({ shellAccess, github, expected }) => {
            expect(
                cardActions({
                    shell_access: shellAccess,
                    github_connect_url: github ? 'https://us.posthog.com/integrations/connect/github/' : null,
                })
            ).toEqual(expected)
        }
    )

    it('builds the same snippet as the docs onboarding builder', async () => {
        const { buildJsHtmlSnippet, DEFAULT_SNIPPET_METHODS } = await import(
            /* @vite-ignore */ fileURLToPath(new URL('js-snippet-builder.ts', DOCS_SNIPPETS))
        )
        const { SDK_DEFAULTS_DATE } = await import(
            /* @vite-ignore */ fileURLToPath(new URL('sdkDefaults.ts', DOCS_SNIPPETS))
        )

        expect(buildJsSnippet({ projectToken: 'phc_example', apiHost: 'https://us.i.posthog.com' })).toBe(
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
