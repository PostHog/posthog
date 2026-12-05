import '../tabs/QuillInboxList.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'

import { Button, Heading, Tabs, TabsList, TabsTrigger, Text } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import 'scenes/project-homepage/today/Today.scss'
import { urls } from 'scenes/urls'

import { todayShellLogic } from '~/layout/today/todayShellLogic'

import { SPACES_LABEL, useSelfDrivingSpacesEnabled } from '../../../spaces/selfDrivingSpaces'
import { SpacesHeaderActions } from '../../../spaces/SpacesHeaderActions'
import { inboxSpacesUrl } from '../../../spaces/spaceUrls'
import { inboxSceneLogic } from '../../inboxSceneLogic'
import { forYouCountLogic } from '../../logics/forYouCountLogic'
import { reportListLogic, sectionListLogicProps } from '../../logics/reportListLogic'
import { INBOX_TAB_DESCRIPTION, INBOX_TAB_KEYS, INBOX_TAB_LABEL, InboxTabKey } from '../../types'
import { ScoutsRosterActions } from '../config/scouts/ScoutsRosterActions'
import { InboxSettingsButton } from './InboxSettingsButton'
import { InboxTriageButton } from './InboxTriageButton'
import { QuillInboxFilterMenu } from './QuillInboxFilterMenu'

export function QuillInboxHeader(): JSX.Element {
    const { activeTab, scoutsInAutomate, homePaneHidesTabs } = useValues(inboxSceneLogic)
    const { phoneLayout } = useValues(todayShellLogic)
    const { count: needsDecision } = useValues(reportListLogic(sectionListLogicProps('needs-decision')))
    const { count: monitoring } = useValues(reportListLogic(sectionListLogicProps('monitoring')))
    const openCount = needsDecision === null || monitoring === null ? null : needsDecision + monitoring
    const { forYouCount } = useValues(forYouCountLogic)
    const monitoringEnabled = useFeatureFlag('SIGNALS_REPORT_MONITORING')
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const tabKeys: InboxTabKey[] = [
        ...INBOX_TAB_KEYS.filter((key) => key !== 'monitoring' || monitoringEnabled),
        ...(spacesEnabled ? (['spaces'] as const) : []),
    ]
    const subtitle =
        activeTab !== 'reports' || openCount === null
            ? INBOX_TAB_DESCRIPTION[activeTab]
            : [
                  `${openCount} open ${openCount === 1 ? 'report' : 'reports'}`,
                  ...(forYouCount ? [`${forYouCount} for you`] : []),
              ].join(' · ')

    return (
        <div className="Today shrink-0">
            <header className="QuillInbox QuillInbox--header Today__page flex flex-col gap-5" data-quill>
                <div className="flex flex-col gap-0.5">
                    <Heading size="xl" render={<h1 className="m-0" />}>
                        {scoutsInAutomate ? 'Scouts' : 'Inbox'}
                    </Heading>
                    <Text size="sm" variant="muted" render={<p className="m-0" />}>
                        {subtitle}
                    </Text>
                </div>
                <div className="flex items-center justify-between gap-3 border-b border-border">
                    {/* The Home pane and the Automate pane link each inbox page themselves. */}
                    {!scoutsInAutomate && !homePaneHidesTabs && (
                        <Tabs
                            value={activeTab}
                            onValueChange={(key: InboxTabKey) => router.actions.push(urls.inbox(key))}
                            className="min-w-0 overflow-x-auto"
                            data-attr="inbox-tabs"
                        >
                            <TabsList variant="line" aria-label="Inbox pages">
                                {tabKeys.map((key) => (
                                    <TabsTrigger key={key} value={key} data-attr={`inbox-tab-${key}`}>
                                        {INBOX_TAB_LABEL[key]}
                                    </TabsTrigger>
                                ))}
                            </TabsList>
                        </Tabs>
                    )}
                    <div className="ml-auto flex shrink-0 items-center gap-1.5 pb-1.5">
                        {activeTab === 'spaces' && spacesEnabled && <SpacesHeaderActions />}
                        {(scoutsInAutomate || homePaneHidesTabs) && spacesEnabled && activeTab !== 'spaces' && (
                            <Button
                                variant="outline"
                                nativeButton={false}
                                render={<LinkPrimitive to={inboxSpacesUrl()} />}
                                data-attr="inbox-header-spaces-link"
                            >
                                {SPACES_LABEL}
                            </Button>
                        )}
                        {activeTab === 'scouts' && <ScoutsRosterActions />}
                        {activeTab === 'reports' && (
                            <>
                                <QuillInboxFilterMenu />
                                <InboxTriageButton compact={phoneLayout} />
                            </>
                        )}
                        {/* The Scouts page of the Automate pane is not part of the inbox, so it gets no link to inbox settings. */}
                        {!scoutsInAutomate && <InboxSettingsButton />}
                    </div>
                </div>
            </header>
        </div>
    )
}
