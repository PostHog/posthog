import AsyncStorage from '@react-native-async-storage/async-storage'

import { useInboxViewStore } from './inboxViewStore'

test('starts in Compact when the device has no saved Inbox view', async () => {
    await AsyncStorage.clear()
    expect(useInboxViewStore.getInitialState().view).toBe('compact')

    await useInboxViewStore.persist.rehydrate()
    expect(useInboxViewStore.getState().view).toBe('compact')
})
