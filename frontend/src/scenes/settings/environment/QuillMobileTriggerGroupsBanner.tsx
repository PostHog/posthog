import { Button, Item, ItemContent, ItemDescription } from '@posthog/quill'

import {
    REACT_NATIVE_PLUGIN_MIGRATION_GUIDE_URL,
    TRIGGER_GROUPS_MIN_MOBILE_SDK_VERSIONS,
} from 'lib/components/IngestionControls/triggers/triggerGroups/triggerGroupSdkVersions'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

export function QuillMobileTriggerGroupsBanner(): JSX.Element {
    const { ios, android, reactNative, flutter, reactNativePlugin } = TRIGGER_GROUPS_MIN_MOBILE_SDK_VERSIONS
    return (
        <Item tone="info" size="sm">
            <ItemContent>
                <ItemDescription>
                    Trigger groups apply to every platform, including web. Mobile SDKs use them from iOS {ios}, Android{' '}
                    {android}, React Native {reactNative}, and Flutter {flutter}. Older mobile SDKs keep using the
                    legacy settings below. Groups are shared across platforms, so editing one here also changes it on
                    web.
                </ItemDescription>
                <ItemDescription>
                    On React Native, a group's minimum duration also needs @posthog/react-native-plugin{' '}
                    {reactNativePlugin} or later and a native rebuild. Older plugins ignore it.{' '}
                    <Button
                        variant="link"
                        size="inline"
                        nativeButton={false}
                        render={<LinkPrimitive to={REACT_NATIVE_PLUGIN_MIGRATION_GUIDE_URL} target="_blank" />}
                    >
                        Plugin migration guide
                    </Button>
                </ItemDescription>
            </ItemContent>
        </Item>
    )
}
