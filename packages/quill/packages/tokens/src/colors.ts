/**
 * PostHog Design System — Color Tokens (hue-based theming)
 *
 * Surface/neutral colors are derived from a shared theme hue + tint.
 * Consumers can override `--theme-hue`, `--primary-light`,
 * `--primary-dark` (and optionally `--theme-dark-hue`, `--theme-tint`)
 * on `:root` to shift the palette at runtime — no rebuild required.
 *
 * Status colors (destructive, success, warning, info) are independent
 * of the theme hue.
 */

import { cssVarsFlat } from './css'
import { generateDataVizVars } from './data-viz'
import { generateShadowCSS, shadow } from './shadow'
import { generateSpacingCSS } from './spacing'
import { generateFontSizeCSS, generateFontFamilyCSS } from './typography'

// ── Theme configuration ───────────────────────────────

export interface ThemeConfig {
    /** OKLCH hue angle (0–360) for light mode surfaces */
    hue: number
    /** OKLCH hue angle for dark mode surfaces */
    darkHue: number
    /** Base OKLCH chroma for neutral surface tinting (0 = pure grey) */
    tint: number
    /**
     * Full brand color for light mode — any valid CSS color expression.
     * Consumers typically pass `oklch(L C H)` so L, C, and H are all
     * tunable per mode (not just hue). Override at runtime by setting
     * `--primary-light` on `:root` or any subtree.
     */
    primaryLight: string
    /** Full brand color for dark mode. See `primaryLight`. */
    primaryDark: string
}

/** PostHog default — warm yellowish-grey surfaces + orange/amber brand */
export const DEFAULT_THEME: ThemeConfig = {
    hue: 90,
    darkHue: 264,
    tint: 0.006,
    primaryLight: 'oklch(0.65 0.21 37.41)',
    primaryDark: 'oklch(0.83 0.16 84.71)',
}

// ── Types ─────────────────────────────────────────────

export type SemanticColorKey = string
export type ColorTuple = readonly [light: string, dark: string, tailwindClass: string]

// ── Color recipe helpers ──────────────────────────────

/**
 * Build an oklch() value referencing CSS custom properties so the
 * theme hue/tint can be overridden at runtime.
 *
 * When chromaScale is 1, emits `var(--theme-tint)` directly.
 * Otherwise wraps in `calc(var(--theme-tint) * scale)`.
 */
function surface(lightness: number, chromaScale: number, mode: 'light' | 'dark', alpha?: number): string {
    const hueVar = mode === 'light' ? 'var(--theme-hue)' : 'var(--theme-dark-hue)'
    const chromaExpr =
        chromaScale === 1 ? 'var(--theme-tint)' : chromaScale === 0 ? '0' : `calc(var(--theme-tint) * ${chromaScale})`
    const alphaSuffix = alpha !== undefined ? ` / ${alpha * 100}%` : ''
    return `oklch(${lightness} ${chromaExpr} ${hueVar}${alphaSuffix})`
}

/** Static oklch value (not theme-derived). `alpha` is a fraction in [0, 1]. */
function oklch(l: number, c: number, h: number, alpha?: number): string {
    return alpha !== undefined ? `oklch(${l} ${c} ${h} / ${alpha * 100}%)` : `oklch(${l} ${c} ${h})`
}

// ── Semantic color definitions ────────────────────────

/**
 * Build the full semantic color map.
 *
 * Surface/neutral colors use CSS custom property expressions so they
 * respond to runtime `--theme-hue` / `--theme-tint` overrides.
 * Status and brand colors are static OKLCH values.
 */
export function buildSemanticColors(): Record<string, ColorTuple> {
    return {
        // ── Surfaces (theme-derived) ──────────────────
        // Matched to PostHog app's --color-bg-primary so quill panels blend
        // with the surrounding app: light hsl(75 14% 95%), dark hsl(240 8% 8%),
        // converted to OKLCH. Dark equals `muted` — PostHog uses one token for
        // both; surfaces separate via `card` / borders, not background tone.
        background: [surface(0.966, 0.79, 'light'), surface(0.187, 1.1, 'dark'), 'bg-background'],
        foreground: [oklch(0.13, 0.028, 262), oklch(0.967, 0.003, 265), 'text-foreground'],

        card: [surface(0.995, 0.3, 'light'), surface(0.2, 1.2, 'dark'), 'bg-card'],
        // Aliases `foreground` — kept for shadcn API compatibility. Drop once
        // primitives migrate to plain `text-foreground`.
        'card-foreground': ['var(--foreground)', 'var(--foreground)', 'text-card-foreground'],

        // Matched to PostHog app's --color-bg-surface-secondary (subdued cards,
        // list rows): light hsl(70 16% 93%), dark hsl(240 8% 10%), in OKLCH.
        muted: [surface(0.953, 1.28, 'light'), surface(0.209, 1.33, 'dark'), 'bg-muted'],
        'muted-foreground': [oklch(0.446, 0.03, 257), oklch(0.709, 0, 0), 'text-muted-foreground'],
        // One step quieter than muted-foreground — tertiary meta text (attachment
        // filenames, reply meta). Derived from muted-foreground so it tracks it.
        // Light needs 88% to keep 4.5:1 on chrome, the darkest light surface; dark clears it at 80%.
        'subtle-foreground': [
            'color-mix(in oklab, var(--muted-foreground) 88%, transparent)',
            'color-mix(in oklab, var(--muted-foreground) 80%, transparent)',
            'text-subtle-foreground',
        ],

        // Chrome — UI furniture surface (toolbars, menubars, nav). Light matches
        // PostHog app's --color-bg-surface-tertiary, hsl(77 13% 89%), in OKLCH.
        // Dark sits a step above `background` instead of on it, so the chrome
        // and the content stay apart as they do in light mode, where chrome
        // sits a step below. Hue stays theme-derived; chroma is near-zero so
        // the hue offset is imperceptible.
        chrome: [surface(0.923, 1.67, 'light'), surface(0.225, 1.1, 'dark'), 'bg-chrome'],

        // ── Brand (driven by --primary-light / --primary-dark) ─
        primary: ['var(--primary-light)', 'var(--primary-dark)', 'bg-primary'],
        // Brand text on an inverted surface, such as a tooltip on `--foreground`. It takes the other mode's brand,
        // so a dark tooltip in light mode gets the yellow, and a light tooltip in dark mode gets the orange.
        'primary-on-foreground': ['var(--primary-dark)', 'var(--primary-light)', 'text-primary-on-foreground'],
        // Dark in both modes because white on the light brand orange is 3.5:1.
        'primary-foreground': [oklch(0.13, 0.028, 262), oklch(0.13, 0.028, 262), 'text-primary-foreground'],

        // ── Status (independent of theme hue) ─────────
        destructive: [oklch(0.92, 0.03, 32.22), oklch(0.24, 0.03, 2.79), 'bg-destructive'],
        'destructive-foreground': [
            // Darkened from L=0.59 → 0.51 to clear WCAG AA (5.0:1) on the light
            // destructive surface; the prior value sat at ~3.6:1.
            oklch(0.51, 0.2, 23.61),
            oklch(0.6605, 0.1821, 23.51),
            'text-destructive-foreground',
        ],

        success: [oklch(0.94, 0.06, 154.03), oklch(0.27, 0.04, 157.6), 'bg-success'],
        'success-foreground': [oklch(0.448, 0.119, 151.328), oklch(0.925, 0.084, 155.995), 'text-success-foreground'],

        warning: [oklch(0.93, 0.04, 74.41), oklch(0.29, 0.03, 75), 'bg-warning'],
        'warning-foreground': [oklch(0.476, 0.114, 61.907), oklch(0.77, 0.14, 99.29), 'text-warning-foreground'],

        info: [oklch(0.882, 0.059, 254.128), oklch(0.4242, 0.1982, 265.5, 0.4), 'bg-info'],
        'info-foreground': [oklch(0.42, 0.03, 253.9), oklch(0.882, 0.059, 254.128), 'text-info-foreground'],

        completed: [oklch(0.93, 0.05, 303.9), oklch(0.28, 0.05, 302.7), 'bg-completed'],
        'completed-foreground': [oklch(0.46, 0.25, 287.35), oklch(0.81, 0.06, 301.45), 'text-completed-foreground'],

        // ── Borders & rings (theme-derived) ───────────
        border: [surface(0.88, 0.8, 'light'), surface(0.27, 1.2, 'dark'), 'border-border'],
        input: [surface(0.81, 0.5, 'light'), surface(0.3, 1.5, 'dark'), 'border-input'],
        ring: [oklch(0.446, 0.03, 257), oklch(0.709, 0, 0), 'border-ring'],

        // ── Interactive fills for default button / interactive elements ───────────
        // Relative overlays on `--foreground` so hover/selected/expanded keep
        // the same contrast against any surface (background, muted, card, etc.).
        // Fixed-alpha gray fills were invisible on `bg-muted` because muted is
        // itself a near-gray; mixing with foreground flips correctly per theme.
        'fill-expanded': [
            'color-mix(in oklab, var(--foreground) 6%, transparent)',
            'color-mix(in oklab, var(--foreground) 14%, transparent)',
            'bg-fill-expanded',
        ],
        'fill-selected': [
            'color-mix(in oklab, var(--foreground) 6%, transparent)',
            'color-mix(in oklab, var(--foreground) 10%, transparent)',
            'bg-fill-selected',
        ],
        'fill-hover': [
            'color-mix(in oklab, var(--foreground) 4%, transparent)',
            'color-mix(in oklab, var(--foreground) 7%, transparent)',
            'bg-fill-hover',
        ],
    } as const
}

export const semanticColors = buildSemanticColors()

// ── Style generation config ───────────────────────────

export interface StylesConfig {
    /** Include @layer base reset rules (apps only) */
    includeBaseLayer?: boolean
    /**
     * CSS selector to scope all token CSS vars to. When set, vars are only
     * defined inside elements matching this selector, preventing clashes
     * with the consumer's existing CSS custom properties.
     *
     * Example: `'[data-quill]'` — consumer adds `data-quill` to wrapper
     * elements. During migration the attribute moves up the DOM tree;
     * when it reaches `<html>` the scope is effectively global and can
     * be removed.
     */
    scope?: string
    /**
     * CSS selector(s) for dark mode. Accepts a single selector or an
     * array — when multiple are given they are combined with `:is()`
     * so any of them activates dark mode.
     *
     * Default: `['.dark', '[theme="dark"]', '[data-theme="dark"]']`. The
     * three flavours cover Tailwind's `.dark` class convention, the bare
     * `theme="dark"` attribute, and the `data-theme="dark"` attribute used
     * by libraries that follow the HTML `data-*` convention (notably
     * `@modelcontextprotocol/ext-apps` SDK's `applyDocumentTheme()`).
     */
    darkSelector?: string | string[]
}

// ── Helpers ───────────────────────────────────────────

/** Flat object for one theme */
export function resolveTheme(mode: 'light' | 'dark'): Record<string, string> {
    const i = mode === 'light' ? 0 : 1
    return Object.fromEntries(Object.entries(semanticColors).map(([k, v]) => [k, v[i]])) as Record<string, string>
}

/**
 * Names of tokens that are theme-derived and must be emitted on `*` (not
 * `:root`) so local `[--theme-hue:X]` overrides re-evaluate per-element.
 *
 * Direct references to `--theme-hue`, `--theme-dark-hue`, `--theme-tint`,
 * or `--primary-light` / `--primary-dark` are validated at module load
 * (see `assertThemeDerivedSyncedWithColors` below). The `fill-*` tokens are
 * transitive — they reference `var(--foreground)` rather than a theme var
 * directly, so they can't be auto-detected and must be listed explicitly.
 */
const THEME_DERIVED_TOKENS: ReadonlySet<string> = new Set([
    'background',
    'card',
    'muted',
    'chrome',
    'primary',
    'primary-on-foreground',
    'border',
    'input',
    // Transitive: reference var(--foreground) / var(--muted) — must also live
    // on `*` to re-evaluate on local overrides.
    'fill-hover',
    'fill-expanded',
    'fill-selected',
])

/**
 * Build-time guard: every token whose value contains a direct reference
 * to one of the theme variables MUST appear in `THEME_DERIVED_TOKENS`.
 * Otherwise it would land on `:root` and local subtree overrides
 * (`[--theme-hue:X]`) would silently fail for it.
 *
 * This runs once at module load. It only catches direct references;
 * transitive references (e.g. `fill-*` → `var(--foreground)`) must be kept
 * in the set manually.
 */
function assertThemeDerivedSyncedWithColors(colors: Record<string, ColorTuple>): void {
    const DIRECT_THEME_VARS = [
        'var(--theme-hue)',
        'var(--theme-dark-hue)',
        'var(--theme-tint)',
        'var(--primary-light)',
        'var(--primary-dark)',
    ]
    for (const [key, [light, dark]] of Object.entries(colors)) {
        const refsThemeVar = DIRECT_THEME_VARS.some((v) => light.includes(v) || dark.includes(v))
        if (refsThemeVar && !THEME_DERIVED_TOKENS.has(key)) {
            throw new Error(
                `[@posthog/quill-tokens] Token "${key}" references a theme variable ` +
                    `but is missing from THEME_DERIVED_TOKENS. Add it to the set in colors.ts ` +
                    `or local [--theme-hue:X] overrides will silently fail for this token.`
            )
        }
    }
}

assertThemeDerivedSyncedWithColors(semanticColors)

function resolveDarkSelectors(raw?: string | string[]): string[] {
    const defaults = ['.dark', '[theme="dark"]', '[data-theme="dark"]']
    return raw === undefined ? defaults : typeof raw === 'string' ? [raw] : raw
}

/** Normalize darkSelector option into a single CSS selector string. */
function resolveDarkSelector(raw?: string | string[]): string {
    const selectors = resolveDarkSelectors(raw)
    return selectors.length === 1 ? selectors[0] : `:is(${selectors.join(', ')})`
}

/**
 * Join selectors into a flat selector list for the color-system rules.
 *
 * Do not wrap these rules in `:is()`. Many of them end in `*`, so the browser
 * tests them against every element on every style recalc. Chrome cannot use
 * its rule buckets or its ancestor filter for arguments inside `:is()`, so a
 * wrapped rule does a full ancestor walk per element even when nothing
 * matches. Every selector in each list has the same specificity, so the
 * cascade is the same as with `:is()`.
 */
function selectorList(selectors: string[]): string {
    return selectors.join(',\n')
}

/**
 * Compound two selectors that must match the same element, such as a scope
 * and a dark selector. A type selector (`html.dark`) is only valid at the
 * start of a compound, so it goes first. A flat selector list drops the whole
 * rule when one entry is invalid, unlike `:is()`, which skips the bad entry.
 */
function sameElement(base: string, dark: string): string {
    return /^[a-zA-Z*]/.test(dark) ? `${dark}${base}` : `${base}${dark}`
}

/** Expand a selector pattern once for each dark selector. */
function forEachDark(darkSelectors: string[], pattern: (dark: string) => string[]): string[] {
    return darkSelectors.flatMap(pattern)
}

const INVERTED_SURFACE = '[data-quill-inverted]'

type ModeVars = { staticVars: Record<string, string>; dynamicVars: Record<string, string> }

/** Generate the rules that give an inverted surface subtree the other mode's tokens */
function generateInvertedSurfaceCSS(
    darkSelectors: string[],
    light: ModeVars,
    dark: ModeVars,
    dataViz: { light: string; dark: string }
): string {
    const inLightMode = selectorList([INVERTED_SURFACE, `${INVERTED_SURFACE} *`])
    const inDarkMode = selectorList(
        forEachDark(darkSelectors, (d) => [
            `${d} ${INVERTED_SURFACE}`,
            sameElement(INVERTED_SURFACE, d),
            `${d} ${INVERTED_SURFACE} *`,
            `${sameElement(INVERTED_SURFACE, d)} *`,
        ])
    )

    return `${inLightMode} {
  color-scheme: dark;
${cssVarsFlat(dark.staticVars)}
${cssVarsFlat(dark.dynamicVars)}
${dataViz.dark}
}

${inDarkMode} {
  color-scheme: light;
${cssVarsFlat(light.staticVars)}
${cssVarsFlat(light.dynamicVars)}
${dataViz.light}
}
`
}

/** Generate color-system.css (:root light + .dark overrides) */
export function generateColorSystemCSS(
    theme: ThemeConfig = DEFAULT_THEME,
    opts: Pick<StylesConfig, 'scope' | 'darkSelector'> = {}
): string {
    const { scope } = opts
    const darkSelectors = resolveDarkSelectors(opts.darkSelector)

    const themeKnobs = (indent = '  '): string =>
        [
            `${indent}--radius: 0.58rem;`,
            `${indent}--theme-hue: ${theme.hue};`,
            `${indent}--theme-dark-hue: ${theme.darkHue};`,
            `${indent}--theme-tint: ${theme.tint};`,
            `${indent}--primary-light: ${theme.primaryLight};`,
            `${indent}--primary-dark: ${theme.primaryDark};`,
        ].join('\n')

    // Split colors into static (safe on :root) vs theme-derived (need * for local overrides)
    const partition = (i: number): ModeVars => {
        const staticVars: Record<string, string> = {}
        const dynamicVars: Record<string, string> = {}
        for (const [k, v] of Object.entries(semanticColors)) {
            if (THEME_DERIVED_TOKENS.has(k)) {
                dynamicVars[k] = v[i]
            } else {
                staticVars[k] = v[i]
            }
        }
        return { staticVars, dynamicVars }
    }

    const light = partition(0)
    const dark = partition(1)

    // Data-viz tokens (categorical palette + graph chrome) are static like the
    // semantic static vars — they live with them on :root / the scope selector.
    const dataViz = generateDataVizVars()
    const invertedSurface = generateInvertedSurfaceCSS(darkSelectors, light, dark, dataViz)

    // ── Scoped mode ─────────────────────────────────────
    // All vars gated behind the scope selector to avoid clashing
    // with the consumer's existing CSS custom properties.
    if (scope) {
        const scopeSel = selectorList([scope, `${scope} *`, INVERTED_SURFACE, `${INVERTED_SURFACE} *`])
        // Handle both ancestor-dark (`.dark [data-quill]`) and same-element
        // dark (`[data-quill].dark`) so dark mode works regardless of where
        // the dark selector lives relative to the scope element.
        const darkScopeSel = selectorList(
            forEachDark(darkSelectors, (d) => [
                `${d} ${scope}`,
                sameElement(scope, d),
                `${d} ${scope} *`,
                `${sameElement(scope, d)} *`,
            ])
        )
        const darkScopeRootSel = selectorList(
            forEachDark(darkSelectors, (d) => [`${d} ${scope}`, sameElement(scope, d)])
        )

        return `/* Auto-generated by @posthog/quill-tokens — do not edit manually */

/*
 * Scoped output — all token vars are gated behind \`${scope}\` so they
 * do not clash with the consumer's existing CSS custom properties.
 * Add the \`${scope.replace(/[[\]]/g, '')}\` attribute to wrapper elements
 * where quill components are rendered.
 *
 * Dark mode: works when the dark selector is on an ancestor of the scope
 * element (.dark > [data-quill]) OR on the scope element itself
 * ([data-quill].dark).
 */
${scope} {
  color-scheme: light;
}

${darkScopeRootSel} {
  color-scheme: dark;
}

${scopeSel} {
${themeKnobs()}
${cssVarsFlat(light.staticVars)}
${cssVarsFlat(light.dynamicVars)}

  /* Data-visualization palette + graph chrome (see data-viz.ts) */
${dataViz.light}

  /* Override Tailwind --color-* theme tokens within scope so utilities
   * like bg-card, text-foreground, border-border resolve to quill's
   * values instead of the consumer's global theme. */
${generateColorMappingsCSS()}
}

${darkScopeSel} {
${cssVarsFlat(dark.staticVars)}
${cssVarsFlat(dark.dynamicVars)}
${dataViz.dark}
}

${invertedSurface}`
    }

    // ── Unscoped mode (default) ─────────────────────────
    return `/* Auto-generated by @posthog/quill-tokens — do not edit manually */

:root {
  color-scheme: light;
}

${selectorList(darkSelectors)} {
  color-scheme: dark;
}

/* Theme knobs — override these to shift the palette */
:root {
${themeKnobs()}
}

/* Static colors (no theme-var references, safe on :root) */
:root {
${cssVarsFlat(light.staticVars)}

  /* Data-visualization palette + graph chrome (see data-viz.ts) */
${dataViz.light}
}

${selectorList(darkSelectors)} {
${cssVarsFlat(dark.staticVars)}
${dataViz.dark}
}

/*
 * Theme-derived colors — set on * so each element resolves
 * var(--theme-hue) / var(--primary-light) from its own scope.
 * This enables local overrides like [--theme-hue:200] on a container.
 */
* {
${cssVarsFlat(light.dynamicVars)}
}

${selectorList(forEachDark(darkSelectors, (d) => [d, `${d} *`]))} {
${cssVarsFlat(dark.dynamicVars)}
}

${invertedSurface}`
}

/** Generate Tailwind v4 @theme color mappings (--color-* → var(--*)) */
function generateColorMappingsCSS(): string {
    return Object.keys(semanticColors)
        .map((k) => `  --color-${k}: var(--${k});`)
        .join('\n')
}

/**
 * Generate Tailwind v4 @theme + @custom-variant + optional @layer base.
 *
 * Does NOT include `@import "tailwindcss"` or `@import "color-system.css"` —
 * those are the consuming app's responsibility (they must resolve from the
 * app's node_modules, not from tokens/dist/).
 *
 * Two modes:
 *  - **Library** (includeBaseLayer: false): Just the @theme inline block
 *    so Tailwind can generate utility classes. Used by packages.
 *
 *  - **App** (includeBaseLayer: true): @theme + base layer resets.
 *    Used by apps/web, apps/storybook.
 */
/**
 * Radius materializations, emitted into BOTH `@theme inline` (for Tailwind
 * utility generation) AND a runtime `:root` block (so BEM CSS can resolve
 * `var(--radius-*)` at runtime — `@theme inline` alone does not emit to root).
 */
const RADIUS_VARS: ReadonlyArray<[string, string]> = [
    ['--radius-xs', 'calc(var(--radius) - 7px)'],
    ['--radius-sm', 'calc(var(--radius) - 5px)'],
    ['--radius-md', 'calc(var(--radius) - 2px)'],
    ['--radius-lg', 'var(--radius)'],
    ['--radius-xl', 'calc(var(--radius) + 4px)'],
    ['--radius-2xl', 'calc(var(--radius) + 8px)'],
    ['--radius-3xl', 'calc(var(--radius) + 12px)'],
    ['--radius-4xl', 'calc(var(--radius) + 16px)'],
]

export function generateStylesCSS(config: StylesConfig = {}): string {
    const { includeBaseLayer = false, scope } = config
    const darkSelector = resolveDarkSelector(config.darkSelector)

    const darkVariantBody = `&:is(${darkSelector}, ${darkSelector} *)`
    const lines: string[] = [
        '/* Auto-generated by @posthog/quill-tokens — do not edit manually */',
        '',
        `@custom-variant dark (${darkVariantBody});`,
    ]
    lines.push('')

    // ── @theme inline ──────────────────────────────────
    lines.push('@theme inline {')
    lines.push('  --animate-skeleton: skeleton 2s -1s infinite linear;')
    lines.push('  --animate-pulse-glow: pulse-glow 2s -1s infinite linear;')
    lines.push('  --animate-horizontal-shake: horizontal-shake 0.3s ease-out;')
    lines.push('  --animate-radar: radar 2s ease-out infinite;')
    lines.push('')
    lines.push('  /* --- Colors --- */')
    lines.push(generateColorMappingsCSS())
    lines.push('')
    lines.push('  /* --- Spacing --- */')
    lines.push(generateSpacingCSS())
    lines.push('')
    lines.push('  /* --- Font sizes --- */')
    lines.push(generateFontSizeCSS())
    lines.push('')
    lines.push('  /* --- Font families --- */')
    lines.push(generateFontFamilyCSS())
    lines.push('')
    lines.push('  /* --- Shadows --- */')
    lines.push(generateShadowCSS())
    lines.push('')
    lines.push('  /* --- Radius (derived from --radius base) --- */')
    for (const [name, value] of RADIUS_VARS) {
        lines.push(`  ${name}: ${value};`)
    }
    lines.push('')
    lines.push('  @keyframes skeleton {')
    lines.push('    to {')
    lines.push('      background-position: -200% 0;')
    lines.push('    }')
    lines.push('  }')
    lines.push('')
    lines.push('  @keyframes pulse-glow {')
    lines.push('    0%, 100% { box-shadow: 0 0 2px 1px var(--pulse-glow-color, var(--color-primary)) }')
    lines.push('    50% { box-shadow: 0 0 6px 2px var(--pulse-glow-color, var(--color-primary)) }')
    lines.push('  }')
    lines.push('')
    lines.push('  @keyframes horizontal-shake {')
    lines.push('    0% { transform: translateX(0); }')
    lines.push('    25% { transform: translateX(5px); }')
    lines.push('    50% { transform: translateX(-5px); }')
    lines.push('    75% { transform: translateX(2px); }')
    lines.push('    100% { transform: translateX(0); }')
    lines.push('  }')
    lines.push('')
    lines.push('  @keyframes radar {')
    lines.push('    0% { transform: scale(1); opacity: 0.5; }')
    lines.push('    100% { transform: scale(1.5); opacity: 0; }')
    lines.push('  }')
    lines.push('}')

    // Runtime materialization: `@theme inline` only feeds Tailwind's utility
    // generator, so BEM CSS that references `var(--radius-*)` / `var(--shadow-*)`
    // directly needs a real `:root` (or scoped) block at runtime.
    lines.push('')
    const runtimeSelector = scope ?? ':root'
    lines.push(`${runtimeSelector} {`)
    for (const [name, value] of RADIUS_VARS) {
        lines.push(`  ${name}: ${value};`)
    }
    for (const [name, value] of Object.entries(shadow)) {
        lines.push(`  --shadow-${name}: ${value};`)
    }
    lines.push('}')

    if (includeBaseLayer) {
        lines.push('')
        lines.push('@layer base {')
        if (scope) {
            lines.push(`  ${scope}, ${scope} * {`)
            lines.push('    @apply border-border outline-ring/50;')
            lines.push('  }')
        } else {
            lines.push('  * {')
            lines.push('    @apply border-border outline-ring/50;')
            lines.push('  }')
            lines.push('  body {')
            lines.push('    @apply bg-background text-foreground;')
            lines.push('  }')
        }
        lines.push('}')
    }

    lines.push('')
    return lines.join('\n')
}
