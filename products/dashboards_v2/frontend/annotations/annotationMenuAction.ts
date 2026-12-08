import type { MenuAction } from '../menu/menuAction'
import type { AnnotationSettings, AnnotationSettingsChange } from './annotationSettings'

type Choice<Key extends keyof AnnotationSettings> = { key: string; label: string; value: AnnotationSettings[Key] }

const SHOW_CHOICES: Choice<'show'>[] = [
    { key: 'shown', label: 'Show', value: true },
    { key: 'hidden', label: 'Hide', value: false },
]
const SCOPE_CHOICES: Choice<'scope'>[] = [
    { key: 'all', label: 'All', value: 'all' },
    { key: 'project', label: 'Project', value: 'project' },
    { key: 'organization', label: 'Organization', value: 'organization' },
]
const STYLE_CHOICES: Choice<'style'>[] = [
    { key: 'markers', label: 'Markers', value: 'markers' },
    { key: 'lines', label: 'Markers and lines', value: 'lines' },
    { key: 'hover', label: 'Lines on hover', value: 'hover' },
]

export function annotationMenuAction({
    dataAttr,
    settings,
    defaultLabel,
    inherited,
    disabledReason,
    onChange,
}: {
    dataAttr: string
    settings: AnnotationSettings | undefined
    defaultLabel?: string
    inherited?: AnnotationSettings
    disabledReason: string | null
    onChange: (change: AnnotationSettingsChange) => void
}): MenuAction {
    function section<Key extends keyof AnnotationSettings>(
        key: Key,
        heading: string,
        choices: Choice<Key>[],
        builtIn: AnnotationSettings[Key],
        sectionDisabledReason: string | null = disabledReason
    ): MenuAction[] {
        const own = settings?.[key]
        // On a chart, the unset choice is "follow the dashboard", which replaces a choice that also means unset.
        const list: Choice<Key>[] = defaultLabel
            ? [
                  {
                      key: 'board',
                      label: `${defaultLabel} (${choices.find((c) => c.value === (inherited?.[key] ?? builtIn))?.label})`,
                      value: undefined,
                  },
                  ...choices.filter((c) => c.value !== undefined),
              ]
            : choices
        const current = defaultLabel ? own : (own ?? builtIn)
        return list.map((choice) => ({
            key: `${key}-${choice.key}`,
            label: choice.label,
            section: heading,
            exclusive: true,
            keepOpen: true,
            dataAttr: `${dataAttr}-${key}-${choice.key}`,
            disabledReason: sectionDisabledReason,
            checked: current === choice.value,
            onSelect: () => onChange({ [key]: choice.value ?? null }),
        }))
    }
    const hiddenReason =
        disabledReason ?? ((settings?.show ?? inherited?.show) === false ? 'Annotations are hidden' : null)
    return {
        key: 'annotations',
        group: 'display',
        label: 'Annotations',
        dataAttr,
        disabledReason,
        submenu: [
            ...section('show', 'Visibility', SHOW_CHOICES, true),
            ...section('scope', 'Scope', SCOPE_CHOICES, 'all', hiddenReason),
            ...section('style', 'Style', STYLE_CHOICES, 'markers', hiddenReason),
        ],
    }
}
