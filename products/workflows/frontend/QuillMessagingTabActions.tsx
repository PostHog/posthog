import type { MessagingNavTabKey } from './messagingTabs'
import { ImportFromAnotherToolButton } from './OptOuts/ImportFromAnotherToolButton'
import { QuillNewCategoryButton } from './QuillNewCategoryButton'
import { QuillNewChannelButton } from './QuillNewChannelButton'
import { QuillNewTemplateButton } from './QuillNewTemplateButton'

export function QuillMessagingTabActions({
    tab,
    channelsUrl,
}: {
    tab: MessagingNavTabKey
    channelsUrl: string
}): JSX.Element | null {
    if (tab === 'library') {
        return (
            <>
                <ImportFromAnotherToolButton entryPoint="templates" dataAttr="templates-import-from-another-tool" />
                <QuillNewTemplateButton />
            </>
        )
    }
    if (tab === 'channels') {
        return <QuillNewChannelButton channelsUrl={channelsUrl} />
    }
    if (tab === 'opt-outs') {
        return <QuillNewCategoryButton />
    }
    return null
}
