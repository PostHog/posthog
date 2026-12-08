import { useValues } from 'kea'

import { LemonBanner, LemonInputSelect, LemonLabel } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonRadio } from 'lib/lemon-ui/LemonRadio'

import type { HogFunctionAllowedHiddenPropertyApi } from 'products/cdp/frontend/generated/api.schemas'

import {
    HIDDEN_PROPERTY_STRIPPED_TYPES,
    effectiveAllowedHiddenProperties,
    hiddenPropertyKey,
    hiddenPropertyLabel,
    receivesPropertiesHiddenFromYou,
} from '../hiddenPropertiesUtils'
import { hogFunctionConfigurationLogic } from '../hogFunctionConfigurationLogic'
import { hogFunctionHiddenPropertiesLogic } from '../hogFunctionHiddenPropertiesLogic'

type AllowedHiddenProperties = HogFunctionAllowedHiddenPropertyApi[] | null | undefined

export function HogFunctionHiddenProperties(): JSX.Element | null {
    const { type, hogFunction } = useValues(hogFunctionConfigurationLogic)
    const { hiddenProperties, hiddenFromYou } = useValues(hogFunctionHiddenPropertiesLogic)

    if (!hiddenProperties || hiddenProperties.hidden_properties.length === 0) {
        return null
    }
    if (!HIDDEN_PROPERTY_STRIPPED_TYPES.includes(type)) {
        return null
    }
    if (!hiddenProperties.can_use_destinations) {
        return (
            <LemonBanner type="warning">
                Some properties are hidden from you, so you can't create or change destinations. Ask an admin for help.
            </LemonBanner>
        )
    }

    const hiddenFromYouKeys = new Set(hiddenFromYou.map(hiddenPropertyKey))
    const choosable = hiddenProperties.hidden_properties.filter(
        (property) => !hiddenFromYouKeys.has(hiddenPropertyKey(property))
    )
    const options = choosable.map((property) => ({
        key: hiddenPropertyKey(property),
        label: hiddenPropertyLabel(property),
    }))
    const byKey = new Map(choosable.map((property) => [hiddenPropertyKey(property), property]))

    return (
        <div className="p-3 rounded border deprecated-space-y-2 bg-surface-primary">
            <LemonLabel info="Property access rules hide these properties from some members. Choose which of them this destination receives.">
                Hidden properties
            </LemonLabel>
            <LemonField name="allowed_hidden_properties">
                {({ value, onChange }: { value: AllowedHiddenProperties; onChange: (value: unknown) => void }) => {
                    const allowed = effectiveAllowedHiddenProperties(value, !hogFunction, hiddenProperties)

                    if (receivesPropertiesHiddenFromYou(allowed, hiddenFromYou)) {
                        return (
                            <LemonBanner type="warning">
                                This destination receives properties you don't have access to, so you can't edit it,
                                test it, or see its logs. Ask an admin for help.
                            </LemonBanner>
                        )
                    }

                    const select = (
                        <LemonInputSelect
                            mode="multiple"
                            options={options}
                            value={(allowed ?? []).map(hiddenPropertyKey)}
                            onChange={(keys) =>
                                onChange(keys.map((key) => byKey.get(key)).filter((property) => !!property))
                            }
                            placeholder="None"
                            data-attr="hog-function-allowed-hidden-properties"
                        />
                    )

                    if (hiddenFromYou.length > 0) {
                        return (
                            <div className="deprecated-space-y-2">
                                <p className="m-0 text-secondary">
                                    Properties hidden from you are never sent:{' '}
                                    {hiddenFromYou.map(hiddenPropertyLabel).join(', ')}.
                                </p>
                                {choosable.length > 0 ? select : null}
                            </div>
                        )
                    }

                    return (
                        <div className="deprecated-space-y-2">
                            <LemonRadio<'all' | 'chosen'>
                                value={allowed === null ? 'all' : 'chosen'}
                                onChange={(choice) => onChange(choice === 'all' ? null : [])}
                                options={[
                                    { value: 'all', label: 'Send all hidden properties' },
                                    { value: 'chosen', label: 'Send only the ones I choose' },
                                ]}
                            />
                            {allowed !== null ? select : null}
                        </div>
                    )
                }}
            </LemonField>
        </div>
    )
}
