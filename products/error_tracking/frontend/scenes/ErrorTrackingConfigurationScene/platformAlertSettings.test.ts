import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { settingsLogic } from 'scenes/settings/settingsLogic'

import { initKeaTests } from '~/test/init'

jest.mock('posthog-js/dist/surveys-preview', () => ({
    renderFeedbackWidgetPreview: jest.fn(),
    renderSurveysPreview: jest.fn(),
}))

describe('error tracking platform alert settings', () => {
    it.each([true, false])('exposes the new tab only when its flag is enabled: %s', (enabled) => {
        initKeaTests()
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.PLATFORM_ALERTS_SOURCE_ERROR_TRACKING]: enabled,
        })
        const logic = settingsLogic({
            logicKey: 'error-tracking-platform-alerts-test',
            sectionId: 'environment-error-tracking-configuration',
            settingId: 'error-tracking-platform-alerts',
        })
        logic.mount()

        expect(logic.values.settings.some(({ id }) => id === 'error-tracking-platform-alerts')).toBe(enabled)
        expect(logic.values.selectedSetting?.id === 'error-tracking-platform-alerts').toBe(enabled)
        expect(
            logic.values.settingsFuse.search('Alerts').some(({ item }) => item.id === 'error-tracking-platform-alerts')
        ).toBe(enabled)
        expect(
            logic.values.globalSearchIndex
                .search('assigned')
                .some(({ item }) => item.settingId === 'error-tracking-platform-alerts')
        ).toBe(false)
        expect(logic.values.settings.some(({ id }) => id === 'error-tracking-alerting')).toBe(true)

        logic.unmount()
    })
})
