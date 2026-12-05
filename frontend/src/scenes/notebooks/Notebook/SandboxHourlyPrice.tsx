export const formatHourlyPrice = (value: number): string => `$${value.toFixed(2)} / h`

export type SandboxHourlyPriceProps = {
    /** USD per hour. */
    value: number
    isFree: boolean
    /** Inside a quill surface, where the muted text token is `text-muted-foreground`. */
    quill?: boolean
}

export const SandboxHourlyPrice = ({ value, isFree, quill }: SandboxHourlyPriceProps): JSX.Element => {
    if (!isFree) {
        return <span translate="no">{formatHourlyPrice(value)}</span>
    }
    return (
        <span translate="no">
            <s className={quill ? 'text-muted-foreground font-normal' : 'text-muted font-normal'}>
                {formatHourlyPrice(value)}
            </s>{' '}
            <span>{formatHourlyPrice(0)}</span>
        </span>
    )
}
