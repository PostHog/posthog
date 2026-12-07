import { createContext, useContext } from 'react'
import { create } from 'zustand'

export const OverlayDismissContext = createContext<{
    set: (key: string, close: (() => void) | null) => void
    close: (() => void) | null
} | null>(null)

export function useOverlayDismiss(): (() => void) | null {
    return useContext(OverlayDismissContext)?.close ?? null
}

export const useNavigationOverlayStore = create<{
    keys: string[]
    hiddenTabBarKeys: string[]
    set: (key: string, visible: boolean) => void
    setTabBarHidden: (key: string, hidden: boolean) => void
}>()((set) => ({
    keys: [],
    hiddenTabBarKeys: [],
    set: (key, visible) =>
        set((state) => ({
            keys: visible
                ? [...state.keys.filter((item) => item !== key), key]
                : state.keys.filter((item) => item !== key),
        })),
    setTabBarHidden: (key, hidden) =>
        set((state) => ({
            hiddenTabBarKeys: hidden
                ? [...state.hiddenTabBarKeys, key]
                : state.hiddenTabBarKeys.filter((item) => item !== key),
        })),
}))
