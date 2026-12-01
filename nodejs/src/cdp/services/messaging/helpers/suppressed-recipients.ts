import addressparser from 'nodemailer/lib/addressparser'

export type EmailRecipients = {
    to?: { email?: string }
    cc?: string
    bcc?: string
}

export type SuppressedRecipientsResult = {
    skip: boolean
    promotedTo?: { email: string; name?: string }
    cc?: string
    bcc?: string
    removed: string[]
}

type ParsedAddress = { email: string; name?: string }

export const unquoteMailbox = (address: string): string => {
    const at = address.lastIndexOf('@')
    const local = address.slice(0, at).trim()
    if (at < 0 || !/^".*"$/.test(local)) {
        return address.trim()
    }
    return `${local.slice(1, -1).replace(/\\(.)/g, '$1')}@${address.slice(at + 1).trim()}`
}

export const quoteMailbox = (email: string): string => {
    const at = email.lastIndexOf('@')
    const local = email.slice(0, at)
    if (at < 0 || /^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+$/.test(local)) {
        return email
    }
    return `"${local.replace(/(["\\])/g, '\\$1')}"${email.slice(at)}`
}

export const parseAddressList = (value: string | undefined): ParsedAddress[] =>
    typeof value === 'string'
        ? addressparser(value, { flatten: true })
              .filter((entry) => entry.address.trim().length > 0)
              .map((entry) => {
                  const name = entry.name.replace(/[\x00-\x1F\x7F"\\<>,;]/g, '').trim()
                  return { email: unquoteMailbox(entry.address), ...(name ? { name } : {}) }
              })
        : []

const formatAddress = ({ email, name }: ParsedAddress): string =>
    name ? `"${name}" <${quoteMailbox(email)}>` : quoteMailbox(email)

export const removeSuppressedRecipients = async (
    recipients: EmailRecipients,
    isSuppressed: (email: string) => Promise<boolean>
): Promise<SuppressedRecipientsResult> => {
    const removed: string[] = []
    const keepDeliverable = async (entries: ParsedAddress[]): Promise<ParsedAddress[]> => {
        const suppressed = await Promise.all(entries.map((entry) => isSuppressed(entry.email)))
        return entries.filter((entry, i) => {
            if (suppressed[i]) {
                removed.push(entry.email)
            }
            return !suppressed[i]
        })
    }
    const formatList = (original: string | undefined, entries: ParsedAddress[]): string | undefined =>
        original === undefined ? undefined : entries.map(formatAddress).join(', ')

    const toEmail = recipients.to?.email ? unquoteMailbox(recipients.to.email) : undefined
    const toSuppressed = !!toEmail && (await isSuppressed(toEmail))
    if (toEmail && toSuppressed) {
        removed.push(toEmail)
    }
    const ccEntries = await keepDeliverable(parseAddressList(recipients.cc))
    const bccEntries = await keepDeliverable(parseAddressList(recipients.bcc))

    if (removed.length === 0) {
        return {
            skip: false,
            cc: formatList(recipients.cc, ccEntries),
            bcc: formatList(recipients.bcc, bccEntries),
            removed,
        }
    }
    if (toSuppressed && ccEntries.length === 0) {
        return { skip: true, removed }
    }
    const promoted = toSuppressed ? ccEntries.shift() : undefined
    const promotedTo = promoted ? { ...promoted, email: quoteMailbox(promoted.email) } : undefined
    return {
        skip: false,
        promotedTo,
        cc: ccEntries.map(formatAddress).join(', '),
        bcc: bccEntries.map(formatAddress).join(', '),
        removed,
    }
}
