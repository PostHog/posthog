import { AiVisibilityTag } from './AiVisibilityTag'

/** A stat as a chip with its label in front, such as "Answers 12". */
export const AiVisibilityLabelledChip = ({
    label,
    children,
}: {
    label: string
    children: React.ReactNode
}): JSX.Element => (
    <AiVisibilityTag>
        <span className="text-muted-foreground">{label}</span> {children}
    </AiVisibilityTag>
)
