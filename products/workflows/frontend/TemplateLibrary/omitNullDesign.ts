import type { EmailTemplate } from 'scenes/hog-functions/email-templater/types'

export function omitNullDesign(email: EmailTemplate): EmailTemplate {
    if (email.design != null) {
        return email
    }
    const { design: _design, ...emailWithoutDesign } = email
    return emailWithoutDesign as EmailTemplate
}
