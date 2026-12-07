import { useMountedLogic } from 'kea'

import { DrawerEditorLogicProps, drawerEditorLogic } from './drawerEditorLogic'

export function DrawerEditorWatcher(props: DrawerEditorLogicProps): null {
    useMountedLogic(drawerEditorLogic(props))
    return null
}
