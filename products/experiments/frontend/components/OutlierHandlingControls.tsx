import { LemonCheckbox, Tooltip } from '@posthog/lemon-ui'

import { LemonInput } from 'lib/lemon-ui/LemonInput'

import { ExperimentMetricOutlierHandling as ExperimentMetricOutlierHandlingConfig } from '~/queries/schema/schema-general'

export const DESCRIPTION = 'Set winsorization lower and upper bounds to cap metric values at the specified percentiles.'

export function OutlierHandlingControls({
    value,
    onChange,
    disabled = false,
}: {
    value: ExperimentMetricOutlierHandlingConfig
    onChange: (next: ExperimentMetricOutlierHandlingConfig) => void
    disabled?: boolean
}): JSX.Element {
    return (
        <div className="flex flex-col gap-2">
            <div className="flex items-center gap-2">
                <LemonCheckbox
                    label="Lower bound percentile"
                    disabled={disabled}
                    checked={value.lower_bound_percentile !== undefined}
                    onChange={(checked) => onChange({ ...value, lower_bound_percentile: checked ? 0.05 : undefined })}
                />
                <LemonInput
                    value={value.lower_bound_percentile !== undefined ? value.lower_bound_percentile * 100 : 0}
                    onChange={(newValue) =>
                        value.lower_bound_percentile !== undefined &&
                        onChange({ ...value, lower_bound_percentile: (newValue ?? 0) / 100 })
                    }
                    type="number"
                    step={1}
                    suffix={<span className="text-sm">%</span>}
                    size="small"
                    className={`w-20 transition-opacity ${
                        value.lower_bound_percentile === undefined ? 'opacity-0 invisible' : 'opacity-100 visible'
                    }`}
                />
            </div>
            <div className="flex items-center gap-2">
                <LemonCheckbox
                    label="Upper bound percentile"
                    disabled={disabled}
                    checked={value.upper_bound_percentile !== undefined}
                    onChange={(checked) => onChange({ ...value, upper_bound_percentile: checked ? 0.95 : undefined })}
                />
                <LemonInput
                    value={value.upper_bound_percentile !== undefined ? value.upper_bound_percentile * 100 : 0}
                    onChange={(newValue) =>
                        value.upper_bound_percentile !== undefined &&
                        onChange({ ...value, upper_bound_percentile: (newValue ?? 0) / 100 })
                    }
                    type="number"
                    step={1}
                    suffix={<span className="text-sm">%</span>}
                    size="small"
                    className={`w-20 transition-opacity ${
                        value.upper_bound_percentile === undefined ? 'opacity-0 invisible' : 'opacity-100 visible'
                    }`}
                />
                <div
                    className={`text-xs transition-opacity ${
                        value.upper_bound_percentile === undefined ? 'opacity-0 invisible' : 'opacity-100 visible'
                    }`}
                >
                    <Tooltip
                        title="Useful if a large number of participants in the experiment does not have the event resulting in a 0 value."
                        docLink="https://posthog.com/docs/experiments/metrics#outlier-handling"
                    >
                        <span>
                            <LemonCheckbox
                                label="Ignore zeros when calculating upper bound"
                                disabled={disabled}
                                checked={value.ignore_zeros ?? false}
                                onChange={(checked) => onChange({ ...value, ignore_zeros: checked })}
                            />
                        </span>
                    </Tooltip>
                </div>
            </div>
        </div>
    )
}
