export type TransactionalEmailIdentity = {
    $email_template_id?: string
    $email_template_key?: string
}

export const SES_TEMPLATE_ID_TAG = 'ph_template_id'
export const SES_TEMPLATE_KEY_TAG = 'ph_template_key'

export const SES_TAG_VALUE = /^[A-Za-z0-9_-]{1,256}$/
// A caller's own tags ride under this prefix, so they never collide with the tags PostHog reads.
const SES_CALLER_TAG_PREFIX = 'ph_tag_'

type TemplateConfig = { template_uuid?: unknown; template_key?: unknown } | undefined

export const emailTemplate = (config: TemplateConfig): { template_uuid?: string; template_key?: string } => ({
    ...(typeof config?.template_uuid === 'string' && config.template_uuid
        ? { template_uuid: config.template_uuid }
        : {}),
    ...(typeof config?.template_key === 'string' && config.template_key ? { template_key: config.template_key } : {}),
})

export const transactionalEmailIdentity = (config: TemplateConfig): TransactionalEmailIdentity => {
    const { template_uuid, template_key } = emailTemplate(config)
    return {
        ...(template_uuid ? { $email_template_id: template_uuid } : {}),
        ...(template_key ? { $email_template_key: template_key } : {}),
    }
}

export const transactionalEmailIdentityTags = (config: TemplateConfig): { Name: string; Value: string }[] => {
    const { $email_template_id: id, $email_template_key: key } = transactionalEmailIdentity(config)
    return [
        ...(id && SES_TAG_VALUE.test(id) ? [{ Name: SES_TEMPLATE_ID_TAG, Value: id }] : []),
        ...(key && SES_TAG_VALUE.test(key) ? [{ Name: SES_TEMPLATE_KEY_TAG, Value: key }] : []),
    ]
}

export const sentTransactionalEmailIdentity = (
    tags: Record<string, string[]> | undefined
): TransactionalEmailIdentity => {
    const id = tags?.[SES_TEMPLATE_ID_TAG]?.[0]
    const key = tags?.[SES_TEMPLATE_KEY_TAG]?.[0]
    return {
        ...(id ? { $email_template_id: id } : {}),
        ...(key ? { $email_template_key: key } : {}),
    }
}

export const callerEmailTags = (tags: Record<string, string> | undefined): { Name: string; Value: string }[] =>
    Object.entries(tags ?? {}).map(([name, value]) => ({ Name: `${SES_CALLER_TAG_PREFIX}${name}`, Value: value }))

export const sentCallerEmailTags = (
    tags: Record<string, string[]> | undefined
): { $email_tags?: Record<string, string> } => {
    const callerTags = Object.entries(tags ?? {}).flatMap(([name, [value]]) =>
        name.startsWith(SES_CALLER_TAG_PREFIX) && value !== undefined
            ? [[name.slice(SES_CALLER_TAG_PREFIX.length), value]]
            : []
    )
    return callerTags.length ? { $email_tags: Object.fromEntries(callerTags) } : {}
}
