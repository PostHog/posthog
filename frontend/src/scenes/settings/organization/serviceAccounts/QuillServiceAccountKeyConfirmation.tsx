import { useActions, useValues } from 'kea'

import { Text, Label, Select, SelectTrigger, SelectValue, SelectContent, SelectItem } from '@posthog/quill'

import { EXPIRATION_PRESETS } from 'scenes/settings/user/personalAPIKeysUtils'

import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'
export function QuillServiceAccountKeyConfirmation(props: ServiceAccountLogicProps): JSX.Element {
    const { keyView, rollExpiration, keyWriteError, isKeySubmitting } = useValues(serviceAccountLogic(props))
    const { setRollExpiration } = useActions(serviceAccountLogic(props))
    const rolling = keyView === 'roll'
    const description = rolling
        ? 'This will generate a new key. The old key will immediately stop working.'
        : 'This key will immediately stop working. This action cannot be undone.'
    return (
        <div className="flex flex-col gap-4">
            <Text size="xs">{description}</Text>
            {rolling && (
                <div className="flex flex-col gap-2">
                    <Label htmlFor="service-account-roll-expiration">New key expires</Label>
                    <Select value={rollExpiration} onValueChange={(value) => value && setRollExpiration(value)}>
                        <SelectTrigger
                            id="service-account-roll-expiration"
                            disabledReason={isKeySubmitting ? 'Rolling API key' : undefined}
                        >
                            <SelectValue>
                                {() =>
                                    EXPIRATION_PRESETS.find(
                                        (option) => 'value' in option && option.value === rollExpiration
                                    )?.label
                                }
                            </SelectValue>
                        </SelectTrigger>
                        <SelectContent>
                            {EXPIRATION_PRESETS.filter((option) => 'value' in option).map((option) => (
                                <SelectItem key={option.value} value={option.value}>
                                    {option.label}
                                </SelectItem>
                            ))}
                        </SelectContent>
                    </Select>
                </div>
            )}
            {keyWriteError && (
                <Text size="xs" role="alert">
                    {keyWriteError}
                </Text>
            )}
        </div>
    )
}
