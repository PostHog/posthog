import { lazy } from 'react'

import { retryImport } from 'lib/utils/retryImport'

// ProfilePicture ships on every logged-in page, and quill must load only where a page turns it on.
export const LazyQuillProfilePicture = lazy(() =>
    retryImport(() => import('./QuillProfilePicture')).then((m) => ({ default: m.QuillProfilePicture }))
)
