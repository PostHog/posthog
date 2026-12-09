// A copy of snippetFunctions, DEFAULT_SNIPPET_METHODS and SDK_DEFAULTS_DATE from docs/onboarding/product-analytics/_snippets,
// because the MCP image does not include docs/. tests/unit/js-snippet.test.ts fails when the copies differ.
const SNIPPET_METHODS =
    'init capture register register_once register_for_session unregister opt_out_capturing has_opted_out_capturing opt_in_capturing reset isFeatureEnabled getFeatureFlag getFeatureFlagPayload reloadFeatureFlags group identify setPersonProperties setPersonPropertiesForFlags resetPersonPropertiesForFlags setGroupPropertiesForFlags resetGroupPropertiesForFlags resetGroups onFeatureFlags addFeatureFlagsHandler onSessionId getSurveys getActiveMatchingSurveys renderSurvey canRenderSurvey getNextSurveyStep markUserActivity'

const SNIPPET_LOADER = `!function(t,e){var o,n,p,r;e.__SV||(window.posthog && window.posthog.__loaded)||(window.posthog=e,e._i=[],e.init=function(i,s,a){function g(t,e){var o=e.split(".");2==o.length&&(t=t[o[0]],e=o[1]),t[e]=function(){t.push([e].concat(Array.prototype.slice.call(arguments,0)))}}p||((p=t.createElement("script")).type="text/javascript",p.crossOrigin="anonymous",p.async=!0,p.src=s.api_host.replace(".i.posthog.com","-assets.i.posthog.com")+"/static/array.js",p.onerror=function(){p=null},(r=t.getElementsByTagName("script")[0]).parentNode.insertBefore(p,r));var u=e;for(void 0!==a?u=e[a]=[]:a="posthog",u.people=u.people||[],Object.defineProperty(u,"toString",{configurable:!0,enumerable:!0,writable:!0,value:function(t){var e="posthog";return"posthog"!==a&&(e+="."+a),t||(e+=" (stub)"),e}}),Object.defineProperty(u.people,"toString",{configurable:!0,enumerable:!0,writable:!0,value:function(){return u.toString(1)+".people (stub)"}}),o="${SNIPPET_METHODS}".split(" "),n=0;n<o.length;n++)g(u,o[n]);e._i.push([i,s,a])},e.__SV=1)}(document,window.posthog||[]);`

const SNIPPET_DEFAULTS_DATE = '2026-08-30'

// A single-quoted JS string with `<` escaped, so no value can close the <script> element, and an ordinary token
// still reads exactly as the docs builder writes it.
function scriptString(value: string): string {
    return `'${JSON.stringify(value).slice(1, -1).replace(/'/g, "\\'").replace(/</g, '\\u003c')}'`
}

export function buildJsSnippet({ projectToken, apiHost }: { projectToken: string; apiHost: string }): string {
    return [
        '<script>',
        `    ${SNIPPET_LOADER}`,
        `    posthog.init(${scriptString(projectToken)}, {`,
        `        api_host: ${scriptString(apiHost)},`,
        `        defaults: '${SNIPPET_DEFAULTS_DATE}',`,
        `        person_profiles: 'identified_only', // or 'always' to create profiles for anonymous users as well`,
        `    })`,
        '</script>',
    ].join('\n')
}
