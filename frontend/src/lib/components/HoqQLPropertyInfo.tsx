import { midEllipsis } from 'lib/utils/strings'

type HoqQLPropertyInfoProps = {
    value: string
}

export const HoqQLPropertyInfo = ({ value }: HoqQLPropertyInfoProps): JSX.Element => {
    return (
        <span title={value} className="font-mono text-accent text-xs min-w-0 truncate">
            {midEllipsis(value, 60)}
        </span>
    )
}
