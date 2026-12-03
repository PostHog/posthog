import { FEATURE_FLAGS } from 'lib/constants'

import base, { NotebooksList, TextOnlyNotebook } from './Notebook.stories'

export default {
    ...base,
    title: 'Scratch/Quill notebooks',
    parameters: { ...base.parameters, featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] },
}
export { NotebooksList, TextOnlyNotebook }
