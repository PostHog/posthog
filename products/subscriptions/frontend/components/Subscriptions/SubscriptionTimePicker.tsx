import { LemonSelect, LemonSelectOptionLeaf } from '@posthog/lemon-ui'

import { dayjs } from 'lib/dayjs'

import { deliveryTimeToday } from './nextDeliveryDate'

function formatTimeLabel(hour: number, minute: number): string {
    return `${hour % 12 || 12}:${minute.toString().padStart(2, '0')} ${hour < 12 ? 'AM' : 'PM'}`
}

const HALF_HOUR_TIME_OPTIONS: LemonSelectOptionLeaf<string>[] = Array.from({ length: 48 }, (_, index) => {
    const hour = Math.floor(index / 2)
    const minute = (index % 2) * 30

    return {
        value: `${hour.toString().padStart(2, '0')}:${minute.toString().padStart(2, '0')}`,
        label: formatTimeLabel(hour, minute),
    }
})

export function SubscriptionTimePicker({
    value,
    timezone,
    onChange,
}: {
    value: string
    timezone: string
    onChange: (value: string) => void
}): JSX.Element {
    const localValue = dayjs(value).tz(timezone)
    const selectedTime = localValue.format('HH:mm')
    const hasSupportedSelectedTime = HALF_HOUR_TIME_OPTIONS.some((option) => option.value === selectedTime)
    const options: LemonSelectOptionLeaf<string>[] = hasSupportedSelectedTime
        ? HALF_HOUR_TIME_OPTIONS
        : [
              {
                  value: selectedTime,
                  label: `${localValue.format('h:mm A')} (current)`,
                  hidden: true,
              },
              ...HALF_HOUR_TIME_OPTIONS,
          ]

    return (
        <LemonSelect
            aria-label="Delivery time"
            options={options}
            value={selectedTime}
            onChange={(time) => onChange(deliveryTimeToday(time, timezone))}
        />
    )
}
