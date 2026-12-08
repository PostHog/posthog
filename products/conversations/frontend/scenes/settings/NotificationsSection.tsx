import { useActions, useValues } from 'kea'
import { combineUrl } from 'kea-router'

import { LemonButton, LemonCard, LemonDivider, LemonSwitch, Link } from '@posthog/lemon-ui'

import { MemberSelectMultiple } from 'lib/components/MemberSelectMultiple'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { SceneSection } from '~/layout/scenes/components/SceneSection'

import { browserNotificationLogic } from '../../browserNotificationLogic'
import { QuillNotificationsSection } from '../../components/QuillNotificationsSection/QuillNotificationsSection'
import { BrowserNotificationsSection } from './BrowserNotificationsSection'
import { supportSettingsLogic } from './supportSettingsLogic'
import { visibleSupportWorkflowTemplateGroups } from './supportWorkflowTemplates'

export function NotificationsSection(): JSX.Element {
    const { setNotificationRecipients } = useActions(supportSettingsLogic)
    const { notificationRecipients } = useValues(supportSettingsLogic)
    const { soundEnabled } = useValues(browserNotificationLogic)
    const { setSoundEnabled } = useActions(browserNotificationLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const workflowTemplateGroups = visibleSupportWorkflowTemplateGroups(featureFlags)

    if (todayRailNav) {
        return (
            <QuillNotificationsSection
                workflowTemplateGroups={workflowTemplateGroups}
                notificationRecipients={notificationRecipients}
                onNotificationRecipientsChange={setNotificationRecipients}
                soundEnabled={soundEnabled}
                onSoundEnabledChange={setSoundEnabled}
            />
        )
    }

    return (
        <>
            <LemonCard hoverEffect={false} className="flex flex-col gap-y-2 max-w-[800px] px-4 py-3">
                <div className="flex items-center gap-4 justify-between">
                    <div>
                        <label className="w-40 shrink-0 font-medium">Email notifications</label>
                        <p className="text-xs text-muted-alt">
                            Team members who will receive email notifications when new tickets are created.
                        </p>
                    </div>
                    <MemberSelectMultiple
                        excludeServiceAccounts
                        idKey="id"
                        value={notificationRecipients}
                        onChange={setNotificationRecipients}
                    />
                </div>
                <LemonDivider />
                <BrowserNotificationsSection />
                <LemonDivider />
                <div className="flex items-center gap-4 justify-between">
                    <div>
                        <label className="w-40 shrink-0 font-medium">Notification sound</label>
                        <p className="text-xs text-muted-alt">
                            Play a sound in this browser when new support messages arrive. This setting applies only to
                            you.
                        </p>
                    </div>
                    <LemonSwitch
                        checked={soundEnabled}
                        onChange={setSoundEnabled}
                        aria-label="Notification sound"
                        data-attr="support-settings-notification-sound"
                    />
                </div>
            </LemonCard>

            <SceneSection
                title="Workflow templates"
                titleSize="sm"
                className="my-8"
                description={
                    <>
                        Build custom automations on top of support events.{' '}
                        <Link to={combineUrl(urls.workflows('templates'), { tagFilter: 'support' }).url}>
                            See all support templates
                        </Link>{' '}
                        ·{' '}
                        <Link to="https://posthog.com/docs/support/workflows" target="_blank">
                            Workflow docs
                        </Link>
                    </>
                }
            >
                <div className="@container flex flex-col gap-6 max-w-[800px]">
                    {workflowTemplateGroups.map((group) => (
                        <section key={group.title} className="flex flex-col gap-2">
                            <h4 className="font-semibold mb-0">{group.title}</h4>
                            <div className="grid grid-cols-1 @xl:grid-cols-2 gap-3">
                                {group.templates.map((template) => (
                                    <LemonCard
                                        key={template.templateId}
                                        hoverEffect={false}
                                        className="flex flex-col gap-2 px-4 py-3"
                                    >
                                        <p className="font-semibold mb-0">{template.title}</p>
                                        <p className="text-xs text-muted-alt mb-1 flex-1">{template.description}</p>
                                        <div className="flex items-center justify-between gap-2 mt-1">
                                            <div
                                                className="flex items-center gap-1 min-w-0 text-xs text-muted-alt"
                                                title={template.triggers.join(', ')}
                                            >
                                                <code className="truncate">{template.triggers[0]}</code>
                                                {template.triggers.length > 1 && (
                                                    <span className="shrink-0">{`+${template.triggers.length - 1} more`}</span>
                                                )}
                                            </div>
                                            <LemonButton
                                                type="secondary"
                                                size="small"
                                                to={
                                                    combineUrl(urls.workflowNew(), { templateId: template.templateId })
                                                        .url
                                                }
                                                data-attr="support-settings-use-workflow-template"
                                            >
                                                Use template
                                            </LemonButton>
                                        </div>
                                    </LemonCard>
                                ))}
                            </div>
                        </section>
                    ))}
                </div>
            </SceneSection>
        </>
    )
}
