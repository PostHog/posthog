import { logger } from '~/common/utils/logger'

import { PluginsServerConfig } from '../../../types'
import { HogFlow } from '../../schema/hogflow'
import { CyclotronJobInvocationHogFlow, CyclotronJobInvocationHogFunction, CyclotronPerson } from '../../types'
import { deadlineAlsoAbortedBy, throwIfDeadlinePassed } from '../../utils/deadline'
import { isHogLimitError, isHogVMError } from '../../utils/hog-error-classification'
import { EMAIL_BODY_TAG_LIMIT, countLiquidTags } from '../../utils/liquid'
import { GroupsManagerService, GroupsMap } from '../managers/groups-manager.service'
import { PersonsManagerService } from '../managers/persons-manager.service'
import { MessageBodies, MessageBodySizing, SendRefusal } from '../messaging/attachment-uploads'
import { utmTagsFor } from '../messaging/helpers/email-html'
import { sesHtmlMaxBytes } from '../messaging/helpers/ses-html-max-bytes'
import { UTM_VALUE_LIMIT_CHARS, utmValueOverLimit } from '../messaging/helpers/utm'
import { AdmissionStage, OrganizationAdmission } from '../organization-admission'
import { EmailStep } from './files-workflow-shape'
import { HogFlowFunctionsService } from './hogflow-functions.service'
import { hogFlowPersonLookup, loadHogFlowPerson } from './hogflow-person'
import { acceptedSendEmailFields } from './transactional-email'

const emailRenderLimitExceeded = (emailStep: EmailStep): SendRefusal => ({
    status: 400,
    body: {
        error: 'email_render_limit_exceeded',
        reason: `Rendering the "${emailStep.name}" email step went over a template limit on time or length, so the size of this email with its files could not be checked.`,
        fix: 'Simplify the template of this email step, or send this email without files.',
    },
})

const utmValueTooLong = (emailStep: EmailStep, key: string): SendRefusal => ({
    status: 400,
    body: {
        error: 'utm_value_too_long',
        reason: `The ${key} value of the "${emailStep.name}" email step is longer than ${UTM_VALUE_LIMIT_CHARS} characters, so the size of this email with its files could not be checked.`,
        fix: `Shorten the ${key} value of this email step to ${UTM_VALUE_LIMIT_CHARS} characters or fewer, or send this email without files.`,
    },
})

const emailBodyTooManyTags = (emailStep: EmailStep): SendRefusal => ({
    status: 400,
    body: {
        error: 'email_body_too_many_tags',
        reason: `The "${emailStep.name}" email step has more than ${EMAIL_BODY_TAG_LIMIT} Liquid tags, so the size of this email with its files could not be checked.`,
        fix: `Use ${EMAIL_BODY_TAG_LIMIT} Liquid tags or fewer in this email step, or send this email without files.`,
    },
})

const liquidTagsIn = (value: unknown): number => {
    if (typeof value === 'string') {
        return countLiquidTags(value)
    }
    if (value && typeof value === 'object') {
        return Object.values(value).reduce((total: number, item) => total + liquidTagsIn(item), 0)
    }
    return 0
}

const liquidTagsInStep = (emailStep: EmailStep): number =>
    Object.entries(emailStep.config.inputs).reduce((total: number, [key, input]) => {
        if (input?.templating !== 'liquid') {
            return total
        }
        const rendered =
            key === 'email' && input.value && typeof input.value === 'object'
                ? { ...input.value, design: undefined }
                : input.value
        return total + liquidTagsIn(rendered)
    }, 0)

const ADMISSION_STAGE: AdmissionStage = 'hog_flow_trigger'

type WorkerRenderContext = { person: CyclotronPerson | undefined; groups: GroupsMap }

const sendBodies = (invocation: CyclotronJobInvocationHogFlow): MessageBodies => {
    const sendFields = acceptedSendEmailFields(invocation.state.send)
    return {
        bodyBytes: [sendFields.html ?? '', sendFields.text ?? ''].map((body) => Buffer.byteLength(body)),
        subject: sendFields.subject ?? '',
    }
}

export class TransactionalEmailBodySizing {
    constructor(
        private siteUrl: PluginsServerConfig['SITE_URL'],
        private hogFlowFunctionsService: HogFlowFunctionsService,
        private groupsManager: GroupsManagerService,
        private personsManager: PersonsManagerService,
        private organizationAdmission: OrganizationAdmission
    ) {}

    // Nothing of a deactivated organization's step renders here. The send goes on to the queue, where the run is
    // canceled before it dispatches, like a send without files.
    async messageBodyBytes(
        invocation: CyclotronJobInvocationHogFlow,
        emailStep: EmailStep,
        deadline: AbortSignal
    ): Promise<MessageBodySizing> {
        if (!this.organizationAdmission.admitted([invocation.teamId], (teamId) => teamId, ADMISSION_STAGE).length) {
            return sendBodies(invocation)
        }
        // The lookups and the VM can wait, so every render start checks the admission again through the deadline.
        const admission = this.organizationAdmission.watch(invocation.teamId, ADMISSION_STAGE)
        try {
            return await this.sizeEmailStep(invocation, emailStep, deadlineAlsoAbortedBy(deadline, admission.signal))
        } catch (error) {
            if (admission.signal.aborted) {
                return sendBodies(invocation)
            }
            throw error
        } finally {
            admission.release()
        }
    }

    private async sizeEmailStep(
        invocation: CyclotronJobInvocationHogFlow,
        emailStep: EmailStep,
        deadline: AbortSignal
    ): Promise<MessageBodySizing> {
        const { hogFlow } = invocation
        const longUtmValue = emailStep.config.utm_tags_enabled
            ? utmValueOverLimit(emailStep.config.utm_params)
            : undefined
        if (longUtmValue) {
            return { refused: utmValueTooLong(emailStep, longUtmValue) }
        }
        if (liquidTagsInStep(emailStep) > EMAIL_BODY_TAG_LIMIT) {
            return { refused: emailBodyTooManyTags(emailStep) }
        }
        const renderContext = await this.workerRenderContext(hogFlow, invocation)
        deadline.throwIfAborted()
        try {
            return await this.emailStepBodies(hogFlow, invocation, emailStep, renderContext, deadline)
        } catch (error) {
            if (isHogLimitError(error)) {
                return { refused: emailRenderLimitExceeded(emailStep) }
            }
            if (!isHogVMError(error)) {
                throw error
            }
            logger.warn('⚠️', 'Could not render the email step of a send with files', {
                team_id: hogFlow.team_id,
                hog_flow_id: hogFlow.id,
                error: error instanceof Error ? error.name : 'UnknownError',
            })
            return sendBodies(invocation)
        }
    }

    private async workerRenderContext(
        hogFlow: HogFlow,
        invocation: CyclotronJobInvocationHogFlow
    ): Promise<WorkerRenderContext> {
        const [person, groups] = await Promise.all([
            this.recipientPerson(hogFlow, invocation),
            this.groupsManager.getGroupsForEvent(
                hogFlow.team_id,
                invocation.state.event.properties ?? {},
                `${this.siteUrl}/project/${hogFlow.team_id}`
            ),
        ])
        return { person, groups }
    }

    private async recipientPerson(
        hogFlow: HogFlow,
        invocation: CyclotronJobInvocationHogFlow
    ): Promise<CyclotronPerson | undefined> {
        const lookup = hogFlowPersonLookup(hogFlow, invocation.state)
        return lookup ? await loadHogFlowPerson(this.personsManager, hogFlow, lookup) : undefined
    }

    private async emailStepBodies(
        hogFlow: HogFlow,
        invocation: CyclotronJobInvocationHogFlow,
        step: EmailStep,
        { person, groups }: WorkerRenderContext,
        deadline: AbortSignal
    ): Promise<MessageBodies> {
        const hogFunction = await this.hogFlowFunctionsService.buildHogFunction(hogFlow, step.config, step.name)
        deadline.throwIfAborted()
        const atEmailStep = {
            ...invocation,
            state: { ...invocation.state, currentAction: { id: step.id, startedAtTimestamp: Date.now() } },
        }
        const rendered = await this.hogFlowFunctionsService.buildHogFunctionInvocation(
            atEmailStep,
            hogFunction,
            { event: invocation.state.event, person, groups, variables: invocation.state.variables },
            deadline
        )
        deadline.throwIfAborted()
        const email = { ...rendered.state.globals.inputs?.email, ...acceptedSendEmailFields(invocation.state.send) }
        return {
            bodyBytes: [
                typeof email.html === 'string' && email.html
                    ? this.sesHtmlMaxBytes(rendered, email.html, email.preheader, deadline)
                    : 0,
                typeof email.text === 'string' ? Buffer.byteLength(email.text) : 0,
            ],
            subject: typeof email.subject === 'string' ? email.subject : '',
        }
    }

    private sesHtmlMaxBytes(
        rendered: CyclotronJobInvocationHogFunction,
        html: string,
        preheader: unknown,
        deadline: AbortSignal
    ): number {
        const utmTags = utmTagsFor(rendered, () => undefined, deadline)
        throwIfDeadlinePassed(deadline)
        return sesHtmlMaxBytes(html, {
            utmTags,
            invocation: rendered,
            preheader: typeof preheader === 'string' ? preheader : undefined,
        })
    }
}
