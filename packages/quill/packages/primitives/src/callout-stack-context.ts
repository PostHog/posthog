import * as React from 'react'

// A separate module so Callout does not import the stack's buttons and icons into every page that renders a Callout.
export const CalloutStackNavContext = React.createContext<React.ReactNode>(null)
