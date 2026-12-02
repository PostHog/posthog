export function installNotebookCharts(port, stateSet) {
    const listeners = new Set()
    let settings = [],
        editable = false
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
        const fieldStyle = {
            border: `1px solid ${theme.border}`,
            borderRadius: '.25rem',
            padding: '.25rem .4rem',
            minWidth: 0,
            maxWidth: '100%',
            background: theme.background,
            color: theme.color,
        }
        function Appearance({
            id,
            title,
            children,
            color = 'blue',
            numberFormat = 'number',
            showLegend = true,
            isChart = false,
        }) {
            const [, rerender] = React.useReducer((value) => value + 1, 0)
            const [error, setError] = React.useState('')
            const [saving, setSaving] = React.useState(false)
            React.useEffect(() => {
                listeners.add(rerender)
                return () => listeners.delete(rerender)
            }, [])
            const current = {
                id,
                title: title ?? '',
                color,
                number_format: numberFormat,
                show_legend: showLegend,
                ...settings.find((item) => item.id === id),
            }
            async function change(patch) {
                setSaving(true)
                setError('')
                try {
                    await stateSet('__posthog_notebook_chart__:' + id, { ...current, ...patch }, { scope: 'user' })
                } catch {
                    setError("Couldn't change this chart. Try again.")
                } finally {
                    setSaving(false)
                }
            }
            const select = (label, key, options) =>
                h(
                    'label',
                    { style: { display: 'flex', flexDirection: 'column', gap: '.25rem' } },
                    label,
                    h(
                        'select',
                        {
                            'aria-label': label,
                            style: fieldStyle,
                            value: current[key],
                            onChange: (event) => change({ [key]: event.target.value }),
                        },
                        options.map(([value, name]) => h('option', { key: value, value }, name))
                    )
                )
            return h(
                'section',
                {
                    'aria-label': current.title || title,
                    style: {
                        color: theme.color,
                        background: theme.background,
                        border: `1px solid ${theme.border}`,
                        borderRadius: '.5rem',
                        padding: '1rem',
                        minWidth: 0,
                    },
                },
                h('h3', { style: { margin: '0 0 .75rem', fontSize: '1rem', overflowWrap: 'anywhere' } }, current.title),
                children({
                    ...current,
                    accent: palette[current.color] ?? palette.blue,
                    format: (value) => format(value, current.number_format),
                }),
                editable &&
                    h(
                        'details',
                        { style: { marginTop: '.75rem' } },
                        h('summary', { style: { cursor: 'pointer' } }, 'Edit appearance'),
                        h(
                            'fieldset',
                            {
                                disabled: saving,
                                style: {
                                    display: 'flex',
                                    flexWrap: 'wrap',
                                    gap: '.75rem',
                                    border: 0,
                                    minWidth: 0,
                                    padding: '.75rem 0',
                                },
                            },
                            h(
                                'label',
                                { style: { display: 'flex', flexDirection: 'column', gap: '.25rem' } },
                                'Title',
                                h('input', {
                                    key: current.title,
                                    style: { ...fieldStyle, width: '13rem' },
                                    defaultValue: current.title,
                                    maxLength: 256,
                                    onBlur: (event) => {
                                        if (event.target.value !== current.title) {
                                            change({ title: event.target.value })
                                        }
                                    },
                                })
                            ),
                            select(
                                'Color',
                                'color',
                                Object.keys(palette).map((value) => [value, value[0].toUpperCase() + value.slice(1)])
                            ),
                            select('Number format', 'number_format', [
                                ['number', 'Number'],
                                ['integer', 'Whole number'],
                                ['compact', 'Compact'],
                                ['percent', 'Percent (0–1)'],
                            ]),
                            isChart &&
                                h(
                                    'label',
                                    null,
                                    h('input', {
                                        type: 'checkbox',
                                        checked: current.show_legend,
                                        onChange: (event) => change({ show_legend: event.target.checked }),
                                    }),
                                    ' Show legend'
                                )
                        ),
                        error && h('p', { role: 'alert' }, error)
                    )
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
