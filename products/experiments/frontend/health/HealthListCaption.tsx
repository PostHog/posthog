import type { ReactNode } from 'react'

export function HealthListCaption({ children }: { children: ReactNode }): JSX.Element {
    return <span className="text-xs font-semibold uppercase tracking-wide text-secondary">{children}</span>
}
