import './hogDotsSpinner.scss'

import { cn } from 'lib/utils/css-classes'

const FRAMES = ['⠋', '⠙', '⠹', '⠸', '⠼', '⠴', '⠦', '⠧', '⠇', '⠏']
const FRAME_INTERVAL_MS = 80

export function HogDotsSpinner({ size = 12, className }: { size?: number; className?: string }): JSX.Element {
    return (
        <span
            aria-hidden
            className={cn('HogsDotsSpinner', className)}
            style={{ width: size, height: size, fontSize: size }}
        >
            {FRAMES.map((frame, index) => (
                <span
                    key={frame}
                    className="HogsDotsSpinner__frame"
                    style={{ animationDelay: `${index * FRAME_INTERVAL_MS}ms` }}
                >
                    {frame}
                </span>
            ))}
        </span>
    )
}
