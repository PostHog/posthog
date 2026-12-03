import {
    JSEventCapture,
    JSHtmlSnippet,
    JSInitSnippet,
    SDK_DEFAULTS_DATE,
} from '@posthog/shared-onboarding/product-analytics'

import { useJsSnippetConfig } from 'lib/components/JSSnippet'

// In-app wrappers that inject Kea store values into the shared docs snippet components
export const InAppJSHtmlSnippet = (): JSX.Element => {
    const config = useJsSnippetConfig()
    return <JSHtmlSnippet {...config} />
}

export const InAppJSInitSnippet = (): JSX.Element => {
    return <JSInitSnippet defaultsDate={SDK_DEFAULTS_DATE} />
}

// Shared JS web snippet map used across multiple onboarding flows
export const JS_WEB_SNIPPETS = {
    JSEventCapture,
    JSHtmlSnippet: InAppJSHtmlSnippet,
    JSInitSnippet: InAppJSInitSnippet,
}
