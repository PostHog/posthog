import { BlurTargetView } from 'expo-blur'
import { createContext, type ReactElement, type ReactNode, type RefObject, useContext, useMemo, useRef } from 'react'
import { StyleSheet, type ViewInstance } from 'react-native'

type BlurTarget = RefObject<ViewInstance | null> | undefined

const BlurTargetContext = createContext<BlurTarget>(undefined)
const EnclosingBlurTargetsContext = createContext<readonly NonNullable<BlurTarget>[]>([])

export function useScreenBlurTarget(): BlurTarget {
    return useContext(BlurTargetContext)
}

export function useGlassBlurTarget(explicit: BlurTarget): BlurTarget {
    const screenTarget = useScreenBlurTarget()
    const enclosingTargets = useContext(EnclosingBlurTargetsContext)
    const target = explicit ?? screenTarget
    // A view inside a blur target cannot sample that target without recursing on Android.
    return target && !enclosingTargets.includes(target) ? target : undefined
}

export function ScreenBlur({ children, chrome }: { children: ReactNode; chrome: ReactNode }): ReactElement {
    const blurTarget = useRef<ViewInstance>(null)
    const ancestors = useContext(EnclosingBlurTargetsContext)
    const enclosingTargets = useMemo(() => [...ancestors, blurTarget], [ancestors])
    // The header stays outside its target so it cannot blur itself.
    return (
        <BlurTargetContext.Provider value={blurTarget}>
            <BlurTargetView ref={blurTarget} style={styles.content}>
                <EnclosingBlurTargetsContext.Provider value={enclosingTargets}>
                    {children}
                </EnclosingBlurTargetsContext.Provider>
            </BlurTargetView>
            {chrome}
        </BlurTargetContext.Provider>
    )
}

const styles = StyleSheet.create({ content: { flex: 1, minWidth: 0, minHeight: 0 } })
