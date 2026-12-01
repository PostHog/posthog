import { createContext } from 'react'

import { EmailPreviewPerson } from 'scenes/hog-functions/email-templater/preview/emailPreview'

export const CanvasPreviewPersonContext = createContext<EmailPreviewPerson | null | undefined>(undefined)
