import * as React from 'react'

/**
 * The navigation element CalloutStack hands to its front callout. It lives in its own module so
 * that Callout imports only this context: the production build loads quill one file at a time,
 * and every page that renders a Callout would otherwise load the stack's buttons and icons too.
 */
export const CalloutStackNavContext = React.createContext<React.ReactNode>(null)
