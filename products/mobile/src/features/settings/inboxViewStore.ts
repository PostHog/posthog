import AsyncStorage from '@react-native-async-storage/async-storage'
import { create } from 'zustand'
import { createJSONStorage, persist } from 'zustand/middleware'

export type InboxView = 'compact' | 'detailed'

interface InboxViewState {
    view: InboxView
    setView: (view: InboxView) => void
}

export const useInboxViewStore = create<InboxViewState>()(
    persist((set) => ({ view: 'compact', setView: (view) => set({ view }) }), {
        name: 'posthog-mobile-inbox-view',
        storage: createJSONStorage(() => AsyncStorage),
        partialize: (state) => ({ view: state.view }),
    })
)
