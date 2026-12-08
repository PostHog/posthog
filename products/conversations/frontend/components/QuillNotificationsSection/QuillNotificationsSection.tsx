import { combineUrl } from 'kea-router'

import {
    Button,
    Card,
    CardContent,
    CardDescription,
    CardFooter,
    CardHeader,
    CardTitle,
    Field,
    FieldContent,
    FieldDescription,
    FieldTitle,
    Separator,
    Text,
} from '@posthog/quill'

import { MemberSelectMultiple } from 'lib/components/MemberSelectMultiple'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { UserBasicType } from '~/types'

import { BrowserNotificationsSection } from '../../scenes/settings/BrowserNotificationsSection'
import type { WorkflowTemplateGroup } from '../../scenes/settings/supportWorkflowTemplates'
import { QuillSettingsSubsection } from '../QuillSettingsSubsection/QuillSettingsSubsection'
import { QuillSettingsSwitchRow } from '../QuillSettingsSwitchRow/QuillSettingsSwitchRow'

export function QuillNotificationsSection({
    workflowTemplateGroups,
    notificationRecipients,
    onNotificationRecipientsChange,
    soundEnabled,
    onSoundEnabledChange,
}: {
    workflowTemplateGroups: WorkflowTemplateGroup[]
    notificationRecipients: number[]
    onNotificationRecipientsChange: (recipients: UserBasicType[]) => void
    soundEnabled: boolean
    onSoundEnabledChange: (soundEnabled: boolean) => void
}): JSX.Element {
    return (
        <div className="flex flex-col gap-6">
            <Card size="sm" className="max-w-200">
                <CardContent className="flex flex-col gap-3">
                    <Field>
                        <FieldContent>
                            <FieldTitle>Email notifications</FieldTitle>
                            <FieldDescription>
                                Team members who will receive email notifications when new tickets are created.
                            </FieldDescription>
                        </FieldContent>
                        <MemberSelectMultiple
                            excludeServiceAccounts
                            idKey="id"
                            value={notificationRecipients}
                            onChange={onNotificationRecipientsChange}
                        />
                    </Field>
                    <Separator />
                    <BrowserNotificationsSection />
                    <Separator />
                    <QuillSettingsSwitchRow
                        label="Notification sound"
                        description="Play a sound in this browser when new support messages arrive. This setting applies only to you."
                        checked={soundEnabled}
                        onCheckedChange={onSoundEnabledChange}
                        dataAttr="support-settings-notification-sound"
                    />
                </CardContent>
            </Card>

            <QuillSettingsSubsection
                title="Workflow templates"
                description={
                    <>
                        Build custom automations on top of support events.{' '}
                        <Button
                            variant="link"
                            size="inline"
                            nativeButton={false}
                            render={
                                <LinkPrimitive
                                    to={combineUrl(urls.workflows('templates'), { tagFilter: 'support' }).url}
                                />
                            }
                        >
                            See all support templates
                        </Button>{' '}
                        ·{' '}
                        <Button
                            variant="link"
                            size="inline"
                            nativeButton={false}
                            render={<LinkPrimitive to="https://posthog.com/docs/support/workflows" target="_blank" />}
                        >
                            Workflow docs
                        </Button>
                    </>
                }
            >
                <div className="@container flex max-w-200 flex-col gap-6">
                    {workflowTemplateGroups.map((group) => (
                        <section key={group.title} className="flex flex-col gap-2">
                            <Text size="sm" weight="semibold" render={<h4 className="m-0" />}>
                                {group.title}
                            </Text>
                            <div className="grid grid-cols-1 gap-3 @xl:grid-cols-2">
                                {group.templates.map((template) => (
                                    <Card key={template.templateId} size="sm">
                                        <CardHeader>
                                            <CardTitle>{template.title}</CardTitle>
                                            <CardDescription>{template.description}</CardDescription>
                                        </CardHeader>
                                        <CardFooter className="mt-auto flex flex-wrap items-center justify-between gap-2">
                                            <div
                                                className="flex min-w-0 items-center gap-1 text-xs text-muted-foreground"
                                                title={template.triggers.join(', ')}
                                            >
                                                <code className="truncate">{template.triggers[0]}</code>
                                                {template.triggers.length > 1 && (
                                                    <span className="shrink-0">{`+${template.triggers.length - 1} more`}</span>
                                                )}
                                            </div>
                                            <Button
                                                variant="outline"
                                                nativeButton={false}
                                                data-attr="support-settings-use-workflow-template"
                                                render={
                                                    <LinkPrimitive
                                                        to={
                                                            combineUrl(urls.workflowNew(), {
                                                                templateId: template.templateId,
                                                            }).url
                                                        }
                                                    />
                                                }
                                            >
                                                Use template
                                            </Button>
                                        </CardFooter>
                                    </Card>
                                ))}
                            </div>
                        </section>
                    ))}
                </div>
            </QuillSettingsSubsection>
        </div>
    )
}
