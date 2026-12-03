import { FEATURE_FLAGS } from 'lib/constants'

import base, { JupyterMode, JupyterModeOff } from './NotebookJupyterMode.stories'

export default {
    ...base,
    title: 'Scratch/Quill notebooks jupyter',
    parameters: { ...base.parameters, featureFlags: [FEATURE_FLAGS.TODAY_RAIL_NAV] },
}
export { JupyterModeOff, JupyterMode }
