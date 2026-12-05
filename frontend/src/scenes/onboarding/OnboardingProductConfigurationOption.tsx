import { LemonSelect, LemonSelectOptions, LemonSwitch } from '@posthog/lemon-ui'

export interface OnboardingProductConfigurationOptionProps {
    teamProperty: string
    title: string
    description?: string
    type: 'toggle' | 'select'
    selectOptions?: LemonSelectOptions<any>
    value: boolean | string | number | null
    disabledReason?: string
    onChange: (newValue: boolean | string | number) => void
}

export function OnboardingProductConfigurationOption({
    teamProperty,
    title,
    description,
    type,
    selectOptions,
    value,
    disabledReason,
    onChange,
}: OnboardingProductConfigurationOptionProps): JSX.Element {
    const controlId = `onboarding-config-${teamProperty}`

    return (
        <div className={type === 'select' ? 'flex flex-wrap justify-end gap-4' : 'grid grid-cols-3 gap-4'}>
            <div className={type === 'select' ? 'min-w-0 flex-1 basis-64' : 'col-span-2'}>
                <label htmlFor={controlId} className="text-base font-semibold cursor-pointer">
                    {title}
                </label>
                <p className="mt-2 mb-0 prompt-text">{description}</p>
            </div>
            <div className="flex max-w-full justify-end">
                {type === 'toggle' ? (
                    <LemonSwitch
                        id={controlId}
                        data-attr={controlId}
                        onChange={onChange}
                        className="justify-end"
                        fullWidth={true}
                        checked={(value as boolean) || false}
                        disabledReason={disabledReason}
                    />
                ) : (
                    <LemonSelect
                        id={controlId}
                        className="max-w-full self-center mb-1"
                        data-attr={controlId}
                        dropdownMatchSelectWidth={false}
                        onChange={onChange}
                        options={selectOptions || []}
                        value={value as string | number}
                        disabledReason={disabledReason}
                    />
                )}
            </div>
        </div>
    )
}
