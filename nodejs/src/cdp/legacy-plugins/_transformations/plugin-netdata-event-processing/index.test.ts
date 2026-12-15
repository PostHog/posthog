import { processEvent } from './dist'

describe('Netdata event processing', () => {
    it('keeps the inner and outer click labels separate and finishes processing the path', () => {
        const { properties } = processEvent({
            event: '$autocapture',
            properties: {
                $current_url: 'https://app.netdata.cloud/spaces/example',
                $pathname: '/spaces/example',
                $elements: [
                    { 'attr__data-ga': 'settings::save::chart', 'attr__data-testid': 'button::save' },
                    { 'attr__data-ga': 'panel::settings', 'attr__data-track': 'toolbar::select' },
                ],
            },
        })

        expect(properties).toMatchObject({
            event_source: 'cloud',
            el_data_ga_inner_0: 'settings',
            el_data_ga_outer_0: 'panel',
            el_data_testid_inner_1: 'save',
            el_data_track_outer_1: 'select',
            event_action: 'save',
            event_label: 'chart',
            pathname_1: 'spaces',
        })
    })

    it('processes a dashboard date after splitting a tracking attribute', () => {
        const { properties } = processEvent({
            event: '$autocapture',
            properties: {
                $current_url: 'agent dashboard',
                $elements: [{ 'attr__data-track': 'chart::range', $el_text: '15/12/2026 10:30' }],
            },
        })

        expect(properties).toMatchObject({
            event_source: 'agent',
            el_data_track_inner_1: 'range',
            el_text_datetime: '2026-12-15 10:30',
        })
    })

    it('splits website tracking attributes without changing the event name', () => {
        const event = processEvent({
            event: '$autocapture',
            properties: {
                $current_url: 'https://www.netdata.cloud/',
                $elements: [{ 'attr__data-track': 'hero::signup' }],
            },
        })

        expect(event.event).toBe('$autocapture')
        expect(event.properties).toMatchObject({ event_source: 'website', el_data_track_1: 'signup' })
    })
})
