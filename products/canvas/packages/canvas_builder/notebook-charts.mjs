export function installNotebookCharts(port, stateSet) {
    const listeners = new Set()
    let settings = [],
        editable = false,
        revision = 0
    const snapshot = () => revision
    const subscribe = (listener) => {
        listeners.add(listener)
        return () => listeners.delete(listener)
    }
    const palette = Object.freeze({
        blue: 'light-dark(#2563eb, #60a5fa)',
        purple: 'light-dark(#9333ea, #c084fc)',
        green: 'light-dark(#15803d, #4ade80)',
        orange: 'light-dark(#c2410c, #fb923c)',
        red: 'light-dark(#dc2626, #f87171)',
    })
    const theme = Object.freeze({
        color: 'var(--foreground, CanvasText)',
        background: 'var(--card, Canvas)',
        border: 'var(--border, GrayText)',
        palette,
    })
    port.addEventListener('message', ({ data }) => {
        if (data?.channel !== 'posthog-canvas' || data.type !== 'notebook-update' || !data.chartAppearance) {
            return
        }
        settings = data.chartAppearance.settings ?? []
        editable = data.chartAppearance.editable === true
        revision++
        listeners.forEach((listener) => listener())
    })
    function format(value, kind) {
        if (typeof value !== 'number' || !Number.isFinite(value)) {
            return value == null ? '—' : String(value)
        }
        return new Intl.NumberFormat(undefined, {
            maximumFractionDigits: kind === 'integer' ? 0 : 2,
            ...(kind === 'compact' ? { notation: 'compact' } : {}),
            ...(kind === 'percent' ? { style: 'percent' } : {}),
        }).format(value)
    }
    function components(React, charts) {
        const h = React.createElement
        function Appearance({ id, title, children, color = 'blue', numberFormat = 'number', showLegend = true }) {
            React.useSyncExternalStore(subscribe, snapshot, snapshot)
            const [error, setError] = React.useState('')
            const [saving, setSaving] = React.useState(false)
            const current = {
                id,
                title: title ?? '',
                color,
                number_format: numberFormat,
                show_legend: showLegend,
                ...settings.find((item) => item.id === id),
            }
            async function edit() {
                setSaving(true)
                setError('')
                try {
                    await stateSet('__posthog_notebook_chart__:' + id, current, { scope: 'user' })
                } catch {
                    setError("Couldn't open the appearance editor. Try again.")
                } finally {
                    setSaving(false)
                }
            }
            return h(
                'section',
                {
                    'aria-label': current.title || title,
                    style: {
                        position: 'relative',
                        color: theme.color,
                        background: theme.background,
                        border: `1px solid ${theme.border}`,
                        borderRadius: '.5rem',
                        padding: '1rem',
                        minWidth: 0,
                    },
                },
                h(
                    'h3',
                    {
                        style: {
                            margin: '0 0 .75rem',
                            paddingRight: editable ? '2rem' : 0,
                            fontSize: '1rem',
                            overflowWrap: 'anywhere',
                        },
                    },
                    current.title
                ),
                children({
                    ...current,
                    accent: palette[current.color] ?? palette.blue,
                    format: (value) => format(value, current.number_format),
                }),
                editable &&
                    h(
                        'button',
                        {
                            type: 'button',
                            'aria-label': 'Edit appearance',
                            title: 'Edit appearance',
                            disabled: saving,
                            onClick: edit,
                            style: {
                                position: 'absolute',
                                top: '.75rem',
                                right: '.75rem',
                                width: '1.75rem',
                                height: '1.75rem',
                                display: 'flex',
                                alignItems: 'center',
                                justifyContent: 'center',
                                border: 0,
                                borderRadius: '.25rem',
                                padding: 0,
                                color: theme.color,
                                background: 'transparent',
                                cursor: 'pointer',
                            },
                        },
                        h(
                            'svg',
                            {
                                width: 16,
                                height: 16,
                                viewBox: '0 0 24 24',
                                fill: 'none',
                                stroke: 'currentColor',
                                strokeWidth: 1.5,
                                'aria-hidden': true,
                            },
                            h('path', {
                                d: 'm16 3 5 5M3 21l5-1L21 7a2.1 2.1 0 0 0-5-5L3 15v6Z',
                                strokeLinecap: 'round',
                                strokeLinejoin: 'round',
                            })
                        )
                    ),
                error && h('p', { role: 'alert' }, error)
            )
        }
        function Metric({ id, title, value, ...appearance }) {
            return h(Appearance, { id, title, ...appearance }, ({ format, accent }) =>
                h(
                    'div',
                    { style: { fontSize: '2rem', fontWeight: 600, color: accent, overflowWrap: 'anywhere' } },
                    format(value)
                )
            )
        }
        function Chart({ id, title, data, xKey, yKey, kind = 'line', seriesLabel = yKey, ...appearance }) {
            return h(
                Appearance,
                { id, title, ...appearance, isChart: true },
                ({ title: currentTitle, format, accent, show_legend }) => {
                    if (!data?.length) {
                        return h('p', null, 'No results for the current inputs.')
                    }
                    const {
                        ResponsiveContainer,
                        LineChart,
                        BarChart,
                        CartesianGrid,
                        XAxis,
                        YAxis,
                        Tooltip,
                        Legend,
                        Line,
                        Bar,
                    } = charts
                    return h(
                        'div',
                        { style: { width: '100%', height: 280 }, role: 'img', 'aria-label': currentTitle },
                        h(
                            ResponsiveContainer,
                            { width: '100%', height: '100%' },
                            h(
                                kind === 'bar' ? BarChart : LineChart,
                                { data, margin: { top: 8, right: 12, bottom: 8, left: 8 } },
                                h(CartesianGrid, { strokeDasharray: '3 3', stroke: theme.border }),
                                h(XAxis, { dataKey: xKey, stroke: theme.color }),
                                h(YAxis, { tickFormatter: format, stroke: theme.color }),
                                h(Tooltip, { formatter: format }),
                                show_legend && h(Legend),
                                h(kind === 'bar' ? Bar : Line, {
                                    dataKey: yKey,
                                    name: seriesLabel,
                                    fill: accent,
                                    stroke: accent,
                                    isAnimationActive: false,
                                    ...(kind === 'line' ? { dot: false, strokeWidth: 2 } : {}),
                                })
                            )
                        )
                    )
                }
            )
        }
        return { Chart, Metric }
    }
    Object.defineProperties(ph, { notebookComponents: { value: components }, notebookTheme: { value: theme } })
}
