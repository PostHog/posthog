import { apiMutator } from '../../../../frontend/src/lib/api-orval-mutator'
/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
import type {
    AICreditCardResponseApi,
    AICreditCheckoutApi,
    AICreditCheckoutRequestApi,
    AICreditHistoryResponseApi,
    AICreditSettingsResponseApi,
    BillingActivationRequestApi,
    BillingActivationResponseApi,
    BillingAiCreditsCheckoutRetrieveParams,
    BillingAiCreditsHistoryRetrieveParams,
    BillingAlertCheckNowResponseApi,
    BillingAlertConfigurationApi,
    BillingAlertDeleteDestinationApi,
    BillingAlertDestinationCreateDataApi,
    BillingAlertDestinationResponseApi,
    BillingAlertsEventsListParams,
    BillingAlertsListParams,
    BillingAuthorizationResponseApi,
    BillingAuthorizationStatusRequestApi,
    BillingAuthorizationStatusResponseApi,
    BillingCouponClaimResponseApi,
    BillingCouponsOverviewResponseApi,
    BillingCreditsOverviewResponseApi,
    BillingCreditsPurchaseRequestApi,
    BillingDeactivateRequestApi,
    BillingFeaturesApi,
    BillingForecastApi,
    BillingGetInvoicesRetrieveParams,
    BillingInvoiceSummaryResponseApi,
    BillingInvoicesApi,
    BillingInvoicesListParams,
    BillingLimitsApi,
    BillingListParams,
    BillingOrganizationAiCreditsCheckoutRetrieveParams,
    BillingOrganizationAiCreditsHistoryRetrieveParams,
    BillingOrganizationGetInvoicesRetrieveParams,
    BillingOrganizationListParams,
    BillingOverviewResponseApi,
    BillingPaymentOrganizationApi,
    BillingPeriodResponseApi,
    BillingProductApi,
    BillingProductsApi,
    BillingProductsListParams,
    BillingProductsRetrieveParams,
    BillingProductsSummaryApi,
    BillingProjectSpendExportDownloadParams,
    BillingProjectSpendTimeseriesRetrieveParams,
    BillingProjectUsageExportDownloadParams,
    BillingProjectUsageTimeseriesRetrieveParams,
    BillingProjectsApi,
    BillingSpendExportDownloadParams,
    BillingSpendExportRetrieveParams,
    BillingSpendRetrieveParams,
    BillingSpendSummaryApi,
    BillingSpendTimeSeriesResponseApi,
    BillingSpendTimeseriesRetrieveParams,
    BillingStartupApplicationRequestApi,
    BillingSubscriptionApi,
    BillingSwitchPlanRequestApi,
    BillingTeamOptionsResponseApi,
    BillingTimeSeriesResponseApi,
    BillingTrialActivationRequestApi,
    BillingUsageExportDownloadParams,
    BillingUsageExportRetrieveParams,
    BillingUsageRetrieveParams,
    BillingUsageStatusApi,
    BillingUsageSummaryApi,
    BillingUsageTimeseriesRetrieveParams,
    ClaimCouponApi,
    PaginatedBillingAlertConfigurationListApi,
    PaginatedBillingAlertEventListApi,
    PaginatedBillingSpendTimeSeriesListApi,
    PaginatedBillingTimeSeriesPointListApi,
    PatchedAIAutomaticReloadRequestApi,
    PatchedAICreditCheckoutUpdateRequestApi,
    PatchedBillingAlertConfigurationApi,
    PatchedBillingLimitsUpdateRequestApi,
    PatchedLicenseKeyApi,
    ProjectBillingUsageStatusApi,
    ProjectUsageSummaryApi,
} from './api.schemas'

// https://stackoverflow.com/questions/49579094/typescript-conditional-types-filter-out-readonly-properties-pick-only-requir/49579497#49579497
type IfEquals<X, Y, A = X, B = never> = (<T>() => T extends X ? 1 : 2) extends <T>() => T extends Y ? 1 : 2 ? A : B

type WritableKeys<T> = {
    [P in keyof T]-?: IfEquals<{ [Q in P]: T[P] }, { -readonly [Q in P]: T[P] }, P>
}[keyof T]

type UnionToIntersection<U> = (U extends any ? (k: U) => void : never) extends (k: infer I) => void ? I : never
type DistributeReadOnlyOverUnions<T> = T extends any ? NonReadonly<T> : never

type Writable<T> = Pick<T, WritableKeys<T>>
type NonReadonly<T> = [T] extends [UnionToIntersection<T>]
    ? {
          [P in keyof Writable<T>]: T[P] extends object ? NonReadonly<NonNullable<T[P]>> : T[P]
      }
    : DistributeReadOnlyOverUnions<T>

export const getBillingListUrl = (params?: BillingListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0 ? `/api/billing/?${stringifiedParams}` : `/api/billing/`
}

export const billingList = async (
    params?: BillingListParams,
    options?: RequestInit
): Promise<BillingOverviewResponseApi> => {
    return apiMutator<BillingOverviewResponseApi>(getBillingListUrl(params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingPartialUpdateUrl = () => {
    return `/api/billing///`
}

export const billingPartialUpdate = async (
    patchedBillingLimitsUpdateRequestApi?: PatchedBillingLimitsUpdateRequestApi,
    options?: RequestInit
): Promise<BillingOverviewResponseApi> => {
    return apiMutator<BillingOverviewResponseApi>(getBillingPartialUpdateUrl(), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedBillingLimitsUpdateRequestApi),
    })
}

export const getBillingActivateCreateUrl = () => {
    return `/api/billing/activate/`
}

export const billingActivateCreate = async (
    billingActivationRequestApi: BillingActivationRequestApi,
    options?: RequestInit
): Promise<BillingActivationResponseApi> => {
    return apiMutator<BillingActivationResponseApi>(getBillingActivateCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingActivationRequestApi),
    })
}

export const getBillingActivateAuthorizeCreateUrl = () => {
    return `/api/billing/activate/authorize/`
}

export const billingActivateAuthorizeCreate = async (
    billingPaymentOrganizationApi: BillingPaymentOrganizationApi,
    options?: RequestInit
): Promise<BillingAuthorizationResponseApi> => {
    return apiMutator<BillingAuthorizationResponseApi>(getBillingActivateAuthorizeCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingPaymentOrganizationApi),
    })
}

export const getBillingActivateAuthorizeStatusCreateUrl = () => {
    return `/api/billing/activate/authorize/status/`
}

export const billingActivateAuthorizeStatusCreate = async (
    billingAuthorizationStatusRequestApi: BillingAuthorizationStatusRequestApi,
    options?: RequestInit
): Promise<BillingAuthorizationStatusResponseApi> => {
    return apiMutator<BillingAuthorizationStatusResponseApi>(getBillingActivateAuthorizeStatusCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingAuthorizationStatusRequestApi),
    })
}

export const getBillingAiCreditsCardRetrieveUrl = () => {
    return `/api/billing/ai_credits/card/`
}

export const billingAiCreditsCardRetrieve = async (options?: RequestInit): Promise<AICreditCardResponseApi> => {
    return apiMutator<AICreditCardResponseApi>(getBillingAiCreditsCardRetrieveUrl(), {
        ...options,
        method: 'GET',
    })
}

export const getBillingAiCreditsCheckoutCreateUrl = () => {
    return `/api/billing/ai_credits/checkout/`
}

/**
 * Open a checkout for AI credit. Billing creates one PaymentIntent on the card on file for the amount plus tax, and leaves it unconfirmed. Stripe charges the card only when the page confirms it with Stripe.js.
 */
export const billingAiCreditsCheckoutCreate = async (
    aICreditCheckoutRequestApi: AICreditCheckoutRequestApi,
    options?: RequestInit
): Promise<AICreditCheckoutApi> => {
    return apiMutator<AICreditCheckoutApi>(getBillingAiCreditsCheckoutCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aICreditCheckoutRequestApi),
    })
}

export const getBillingAiCreditsCheckoutRetrieveUrl = (
    paymentIntentId: string,
    params: BillingAiCreditsCheckoutRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/billing/ai_credits/checkout/${paymentIntentId}/?${stringifiedParams}`
        : `/api/billing/ai_credits/checkout/${paymentIntentId}/`
}

/**
 * Read a checkout as it stands now. Reading it changes nothing and charges nothing.
 */
export const billingAiCreditsCheckoutRetrieve = async (
    paymentIntentId: string,
    params: BillingAiCreditsCheckoutRetrieveParams,
    options?: RequestInit
): Promise<AICreditCheckoutApi> => {
    return apiMutator<AICreditCheckoutApi>(getBillingAiCreditsCheckoutRetrieveUrl(paymentIntentId, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingAiCreditsCheckoutPartialUpdateUrl = (paymentIntentId: string) => {
    return `/api/billing/ai_credits/checkout/${paymentIntentId}/`
}

/**
 * Change the amount of an open checkout, and save the automatic reload choice that billing turns on when the payment succeeds. The page calls this when the amount changes, and again with `total_usd` right before it confirms the payment.
 */
export const billingAiCreditsCheckoutPartialUpdate = async (
    paymentIntentId: string,
    patchedAICreditCheckoutUpdateRequestApi?: PatchedAICreditCheckoutUpdateRequestApi,
    options?: RequestInit
): Promise<AICreditCheckoutApi> => {
    return apiMutator<AICreditCheckoutApi>(getBillingAiCreditsCheckoutPartialUpdateUrl(paymentIntentId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedAICreditCheckoutUpdateRequestApi),
    })
}

export const getBillingAiCreditsHistoryRetrieveUrl = (params?: BillingAiCreditsHistoryRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/billing/ai_credits/history/?${stringifiedParams}`
        : `/api/billing/ai_credits/history/`
}

export const billingAiCreditsHistoryRetrieve = async (
    params?: BillingAiCreditsHistoryRetrieveParams,
    options?: RequestInit
): Promise<AICreditHistoryResponseApi> => {
    return apiMutator<AICreditHistoryResponseApi>(getBillingAiCreditsHistoryRetrieveUrl(params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingAiCreditsSettingsRetrieveUrl = () => {
    return `/api/billing/ai_credits/settings/`
}

export const billingAiCreditsSettingsRetrieve = async (options?: RequestInit): Promise<AICreditSettingsResponseApi> => {
    return apiMutator<AICreditSettingsResponseApi>(getBillingAiCreditsSettingsRetrieveUrl(), {
        ...options,
        method: 'GET',
    })
}

export const getBillingAiCreditsSettingsAutomaticReloadPartialUpdateUrl = () => {
    return `/api/billing/ai_credits/settings/automatic_reload/`
}

export const billingAiCreditsSettingsAutomaticReloadPartialUpdate = async (
    patchedAIAutomaticReloadRequestApi?: PatchedAIAutomaticReloadRequestApi,
    options?: RequestInit
): Promise<AICreditSettingsResponseApi> => {
    return apiMutator<AICreditSettingsResponseApi>(getBillingAiCreditsSettingsAutomaticReloadPartialUpdateUrl(), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedAIAutomaticReloadRequestApi),
    })
}

export const getBillingCouponsClaimCreateUrl = () => {
    return `/api/billing/coupons/claim/`
}

export const billingCouponsClaimCreate = async (
    claimCouponApi?: ClaimCouponApi,
    options?: RequestInit
): Promise<BillingCouponClaimResponseApi> => {
    return apiMutator<BillingCouponClaimResponseApi>(getBillingCouponsClaimCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(claimCouponApi),
    })
}

export const getBillingCouponsOverviewRetrieveUrl = () => {
    return `/api/billing/coupons/overview/`
}

export const billingCouponsOverviewRetrieve = async (
    options?: RequestInit
): Promise<BillingCouponsOverviewResponseApi> => {
    return apiMutator<BillingCouponsOverviewResponseApi>(getBillingCouponsOverviewRetrieveUrl(), {
        ...options,
        method: 'GET',
    })
}

export const getBillingCreditsOverviewRetrieveUrl = () => {
    return `/api/billing/credits/overview/`
}

export const billingCreditsOverviewRetrieve = async (
    options?: RequestInit
): Promise<BillingCreditsOverviewResponseApi> => {
    return apiMutator<BillingCreditsOverviewResponseApi>(getBillingCreditsOverviewRetrieveUrl(), {
        ...options,
        method: 'GET',
    })
}

export const getBillingCreditsPurchaseCreateUrl = () => {
    return `/api/billing/credits/purchase/`
}

export const billingCreditsPurchaseCreate = async (
    billingCreditsPurchaseRequestApi: BillingCreditsPurchaseRequestApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingCreditsPurchaseCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingCreditsPurchaseRequestApi),
    })
}

export const getBillingDeactivateCreateUrl = () => {
    return `/api/billing/deactivate/`
}

export const billingDeactivateCreate = async (
    billingDeactivateRequestApi: BillingDeactivateRequestApi,
    options?: RequestInit
): Promise<BillingOverviewResponseApi> => {
    return apiMutator<BillingOverviewResponseApi>(getBillingDeactivateCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingDeactivateRequestApi),
    })
}

export const getBillingGetInvoicesRetrieveUrl = (params?: BillingGetInvoicesRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/billing/get_invoices/?${stringifiedParams}`
        : `/api/billing/get_invoices/`
}

export const billingGetInvoicesRetrieve = async (
    params?: BillingGetInvoicesRetrieveParams,
    options?: RequestInit
): Promise<BillingInvoiceSummaryResponseApi> => {
    return apiMutator<BillingInvoiceSummaryResponseApi>(getBillingGetInvoicesRetrieveUrl(params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingLicensePartialUpdateUrl = () => {
    return `/api/billing/license/`
}

export const billingLicensePartialUpdate = async (
    patchedLicenseKeyApi?: PatchedLicenseKeyApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingLicensePartialUpdateUrl(), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLicenseKeyApi),
    })
}

export const getBillingPeriodRetrieveUrl = () => {
    return `/api/billing/period/`
}

/**
 * @summary Get the current organization billing period
 */
export const billingPeriodRetrieve = async (options?: RequestInit): Promise<BillingPeriodResponseApi> => {
    return apiMutator<BillingPeriodResponseApi>(getBillingPeriodRetrieveUrl(), {
        ...options,
        method: 'GET',
    })
}

export const getBillingPortalRetrieveUrl = () => {
    return `/api/billing/portal/`
}

export const billingPortalRetrieve = async (options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getBillingPortalRetrieveUrl(), {
        ...options,
        method: 'GET',
    })
}

export const getBillingSpendRetrieveUrl = (params?: BillingSpendRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0 ? `/api/billing/spend/?${stringifiedParams}` : `/api/billing/spend/`
}

/**
 * Endpoint to fetch spend data (proxy to billing service).
 */
export const billingSpendRetrieve = async (
    params?: BillingSpendRetrieveParams,
    options?: RequestInit
): Promise<BillingSpendTimeSeriesResponseApi> => {
    return apiMutator<BillingSpendTimeSeriesResponseApi>(getBillingSpendRetrieveUrl(params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingSpendExportRetrieveUrl = (params?: BillingSpendExportRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/billing/spend/export/?${stringifiedParams}`
        : `/api/billing/spend/export/`
}

/**
 * Download the spend breakdown as CSV, honouring the requested project cap.
 */
export const billingSpendExportRetrieve = async (
    params?: BillingSpendExportRetrieveParams,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingSpendExportRetrieveUrl(params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingStartupsApplyCreateUrl = () => {
    return `/api/billing/startups/apply/`
}

export const billingStartupsApplyCreate = async (
    billingStartupApplicationRequestApi: BillingStartupApplicationRequestApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingStartupsApplyCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingStartupApplicationRequestApi),
    })
}

export const getBillingSubscriptionSwitchPlanCreateUrl = () => {
    return `/api/billing/subscription/switch-plan/`
}

export const billingSubscriptionSwitchPlanCreate = async (
    billingSwitchPlanRequestApi: BillingSwitchPlanRequestApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingSubscriptionSwitchPlanCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingSwitchPlanRequestApi),
    })
}

export const getBillingTrialsActivateCreateUrl = () => {
    return `/api/billing/trials/activate/`
}

export const billingTrialsActivateCreate = async (
    billingTrialActivationRequestApi: BillingTrialActivationRequestApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingTrialsActivateCreateUrl(), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingTrialActivationRequestApi),
    })
}

export const getBillingTrialsCancelCreateUrl = () => {
    return `/api/billing/trials/cancel/`
}

export const billingTrialsCancelCreate = async (options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getBillingTrialsCancelCreateUrl(), {
        ...options,
        method: 'POST',
    })
}

export const getBillingUsageRetrieveUrl = (params?: BillingUsageRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0 ? `/api/billing/usage/?${stringifiedParams}` : `/api/billing/usage/`
}

export const billingUsageRetrieve = async (
    params?: BillingUsageRetrieveParams,
    options?: RequestInit
): Promise<BillingTimeSeriesResponseApi> => {
    return apiMutator<BillingTimeSeriesResponseApi>(getBillingUsageRetrieveUrl(params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingUsageExportRetrieveUrl = (params?: BillingUsageExportRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/billing/usage/export/?${stringifiedParams}`
        : `/api/billing/usage/export/`
}

/**
 * Download the usage breakdown as CSV, honouring the requested project cap.
 */
export const billingUsageExportRetrieve = async (
    params?: BillingUsageExportRetrieveParams,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingUsageExportRetrieveUrl(params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingUsageTeamOptionsRetrieveUrl = () => {
    return `/api/billing/usage/team_options/`
}

/**
 * The project ids the project filter offers, loaded apart from the charts.
 *
 * Scoped the way the charts are: a member without billing access sees only the projects
 * they can see.
 */
export const billingUsageTeamOptionsRetrieve = async (
    options?: RequestInit
): Promise<BillingTeamOptionsResponseApi> => {
    return apiMutator<BillingTeamOptionsResponseApi>(getBillingUsageTeamOptionsRetrieveUrl(), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationListUrl = (organizationId: string, params?: BillingOrganizationListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationList = async (
    organizationId: string,
    params?: BillingOrganizationListParams,
    options?: RequestInit
): Promise<BillingOverviewResponseApi> => {
    return apiMutator<BillingOverviewResponseApi>(getBillingOrganizationListUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationPartialUpdateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing///`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationPartialUpdate = async (
    organizationId: string,
    patchedBillingLimitsUpdateRequestApi?: PatchedBillingLimitsUpdateRequestApi,
    options?: RequestInit
): Promise<BillingOverviewResponseApi> => {
    return apiMutator<BillingOverviewResponseApi>(getBillingOrganizationPartialUpdateUrl(organizationId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedBillingLimitsUpdateRequestApi),
    })
}

export const getBillingOrganizationActivateCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/activate/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationActivateCreate = async (
    organizationId: string,
    billingActivationRequestApi: BillingActivationRequestApi,
    options?: RequestInit
): Promise<BillingActivationResponseApi> => {
    return apiMutator<BillingActivationResponseApi>(getBillingOrganizationActivateCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingActivationRequestApi),
    })
}

export const getBillingOrganizationActivateAuthorizeCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/activate/authorize/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationActivateAuthorizeCreate = async (
    organizationId: string,
    billingPaymentOrganizationApi: BillingPaymentOrganizationApi,
    options?: RequestInit
): Promise<BillingAuthorizationResponseApi> => {
    return apiMutator<BillingAuthorizationResponseApi>(
        getBillingOrganizationActivateAuthorizeCreateUrl(organizationId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(billingPaymentOrganizationApi),
        }
    )
}

export const getBillingOrganizationActivateAuthorizeStatusCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/activate/authorize/status/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationActivateAuthorizeStatusCreate = async (
    organizationId: string,
    billingAuthorizationStatusRequestApi: BillingAuthorizationStatusRequestApi,
    options?: RequestInit
): Promise<BillingAuthorizationStatusResponseApi> => {
    return apiMutator<BillingAuthorizationStatusResponseApi>(
        getBillingOrganizationActivateAuthorizeStatusCreateUrl(organizationId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(billingAuthorizationStatusRequestApi),
        }
    )
}

export const getBillingOrganizationAiCreditsCardRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/ai_credits/card/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationAiCreditsCardRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<AICreditCardResponseApi> => {
    return apiMutator<AICreditCardResponseApi>(getBillingOrganizationAiCreditsCardRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationAiCreditsCheckoutCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/ai_credits/checkout/`
}

/**
 * Open a checkout for AI credit. Billing creates one PaymentIntent on the card on file for the amount plus tax, and leaves it unconfirmed. Stripe charges the card only when the page confirms it with Stripe.js.
 */
export const billingOrganizationAiCreditsCheckoutCreate = async (
    organizationId: string,
    aICreditCheckoutRequestApi: AICreditCheckoutRequestApi,
    options?: RequestInit
): Promise<AICreditCheckoutApi> => {
    return apiMutator<AICreditCheckoutApi>(getBillingOrganizationAiCreditsCheckoutCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aICreditCheckoutRequestApi),
    })
}

export const getBillingOrganizationAiCreditsCheckoutRetrieveUrl = (
    organizationId: string,
    paymentIntentId: string,
    params: BillingOrganizationAiCreditsCheckoutRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/ai_credits/checkout/${paymentIntentId}/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/ai_credits/checkout/${paymentIntentId}/`
}

/**
 * Read a checkout as it stands now. Reading it changes nothing and charges nothing.
 */
export const billingOrganizationAiCreditsCheckoutRetrieve = async (
    organizationId: string,
    paymentIntentId: string,
    params: BillingOrganizationAiCreditsCheckoutRetrieveParams,
    options?: RequestInit
): Promise<AICreditCheckoutApi> => {
    return apiMutator<AICreditCheckoutApi>(
        getBillingOrganizationAiCreditsCheckoutRetrieveUrl(organizationId, paymentIntentId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getBillingOrganizationAiCreditsCheckoutPartialUpdateUrl = (
    organizationId: string,
    paymentIntentId: string
) => {
    return `/api/organizations/${organizationId}/billing/ai_credits/checkout/${paymentIntentId}/`
}

/**
 * Change the amount of an open checkout, and save the automatic reload choice that billing turns on when the payment succeeds. The page calls this when the amount changes, and again with `total_usd` right before it confirms the payment.
 */
export const billingOrganizationAiCreditsCheckoutPartialUpdate = async (
    organizationId: string,
    paymentIntentId: string,
    patchedAICreditCheckoutUpdateRequestApi?: PatchedAICreditCheckoutUpdateRequestApi,
    options?: RequestInit
): Promise<AICreditCheckoutApi> => {
    return apiMutator<AICreditCheckoutApi>(
        getBillingOrganizationAiCreditsCheckoutPartialUpdateUrl(organizationId, paymentIntentId),
        {
            ...options,
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(patchedAICreditCheckoutUpdateRequestApi),
        }
    )
}

export const getBillingOrganizationAiCreditsHistoryRetrieveUrl = (
    organizationId: string,
    params?: BillingOrganizationAiCreditsHistoryRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/ai_credits/history/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/ai_credits/history/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationAiCreditsHistoryRetrieve = async (
    organizationId: string,
    params?: BillingOrganizationAiCreditsHistoryRetrieveParams,
    options?: RequestInit
): Promise<AICreditHistoryResponseApi> => {
    return apiMutator<AICreditHistoryResponseApi>(
        getBillingOrganizationAiCreditsHistoryRetrieveUrl(organizationId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getBillingOrganizationAiCreditsSettingsRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/ai_credits/settings/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationAiCreditsSettingsRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<AICreditSettingsResponseApi> => {
    return apiMutator<AICreditSettingsResponseApi>(getBillingOrganizationAiCreditsSettingsRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationAiCreditsSettingsAutomaticReloadPartialUpdateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/ai_credits/settings/automatic_reload/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationAiCreditsSettingsAutomaticReloadPartialUpdate = async (
    organizationId: string,
    patchedAIAutomaticReloadRequestApi?: PatchedAIAutomaticReloadRequestApi,
    options?: RequestInit
): Promise<AICreditSettingsResponseApi> => {
    return apiMutator<AICreditSettingsResponseApi>(
        getBillingOrganizationAiCreditsSettingsAutomaticReloadPartialUpdateUrl(organizationId),
        {
            ...options,
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(patchedAIAutomaticReloadRequestApi),
        }
    )
}

export const getBillingAlertsListUrl = (organizationId: string, params?: BillingAlertsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/alerts/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/alerts/`
}

export const billingAlertsList = async (
    organizationId: string,
    params?: BillingAlertsListParams,
    options?: RequestInit
): Promise<PaginatedBillingAlertConfigurationListApi> => {
    return apiMutator<PaginatedBillingAlertConfigurationListApi>(getBillingAlertsListUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingAlertsCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/alerts/`
}

export const billingAlertsCreate = async (
    organizationId: string,
    billingAlertConfigurationApi: NonReadonly<BillingAlertConfigurationApi>,
    options?: RequestInit
): Promise<BillingAlertConfigurationApi> => {
    return apiMutator<BillingAlertConfigurationApi>(getBillingAlertsCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingAlertConfigurationApi),
    })
}

export const getBillingAlertsRetrieveUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/billing/alerts/${id}/`
}

export const billingAlertsRetrieve = async (
    organizationId: string,
    id: string,
    options?: RequestInit
): Promise<BillingAlertConfigurationApi> => {
    return apiMutator<BillingAlertConfigurationApi>(getBillingAlertsRetrieveUrl(organizationId, id), {
        ...options,
        method: 'GET',
    })
}

export const getBillingAlertsUpdateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/billing/alerts/${id}/`
}

export const billingAlertsUpdate = async (
    organizationId: string,
    id: string,
    billingAlertConfigurationApi: NonReadonly<BillingAlertConfigurationApi>,
    options?: RequestInit
): Promise<BillingAlertConfigurationApi> => {
    return apiMutator<BillingAlertConfigurationApi>(getBillingAlertsUpdateUrl(organizationId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingAlertConfigurationApi),
    })
}

export const getBillingAlertsPartialUpdateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/billing/alerts/${id}/`
}

export const billingAlertsPartialUpdate = async (
    organizationId: string,
    id: string,
    patchedBillingAlertConfigurationApi?: NonReadonly<PatchedBillingAlertConfigurationApi>,
    options?: RequestInit
): Promise<BillingAlertConfigurationApi> => {
    return apiMutator<BillingAlertConfigurationApi>(getBillingAlertsPartialUpdateUrl(organizationId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedBillingAlertConfigurationApi),
    })
}

export const getBillingAlertsDestroyUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/billing/alerts/${id}/`
}

export const billingAlertsDestroy = async (
    organizationId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingAlertsDestroyUrl(organizationId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getBillingAlertsCheckNowCreateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/billing/alerts/${id}/check_now/`
}

/**
 * Evaluate this billing alert immediately against real billing spend data. An enabled alert can send notifications when the evaluation records a dispatchable event. A paused alert is evaluated as a preview only: it reports the current spend and would-be outcome without sending notifications or recording an evaluation.
 */
export const billingAlertsCheckNowCreate = async (
    organizationId: string,
    id: string,
    options?: RequestInit
): Promise<BillingAlertCheckNowResponseApi> => {
    return apiMutator<BillingAlertCheckNowResponseApi>(getBillingAlertsCheckNowCreateUrl(organizationId, id), {
        ...options,
        method: 'POST',
    })
}

export const getBillingAlertsDestinationsCreateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/billing/alerts/${id}/destinations/`
}

/**
 * Create a notification destination for this alert. One HogFunction is created per alert event kind.
 */
export const billingAlertsDestinationsCreate = async (
    organizationId: string,
    id: string,
    billingAlertDestinationCreateDataApi: BillingAlertDestinationCreateDataApi,
    options?: RequestInit
): Promise<BillingAlertDestinationResponseApi> => {
    return apiMutator<BillingAlertDestinationResponseApi>(getBillingAlertsDestinationsCreateUrl(organizationId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingAlertDestinationCreateDataApi),
    })
}

export const getBillingAlertsDestinationsDeleteCreateUrl = (organizationId: string, id: string) => {
    return `/api/organizations/${organizationId}/billing/alerts/${id}/destinations/delete/`
}

/**
 * Delete a notification destination by deleting its HogFunction group atomically.
 */
export const billingAlertsDestinationsDeleteCreate = async (
    organizationId: string,
    id: string,
    billingAlertDeleteDestinationApi: BillingAlertDeleteDestinationApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingAlertsDestinationsDeleteCreateUrl(organizationId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingAlertDeleteDestinationApi),
    })
}

export const getBillingAlertsEventsListUrl = (
    organizationId: string,
    id: string,
    params?: BillingAlertsEventsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/alerts/${id}/events/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/alerts/${id}/events/`
}

/**
 * List evaluation and notification events for this billing alert, newest first.
 */
export const billingAlertsEventsList = async (
    organizationId: string,
    id: string,
    params?: BillingAlertsEventsListParams,
    options?: RequestInit
): Promise<PaginatedBillingAlertEventListApi> => {
    return apiMutator<PaginatedBillingAlertEventListApi>(getBillingAlertsEventsListUrl(organizationId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationCouponsClaimCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/coupons/claim/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationCouponsClaimCreate = async (
    organizationId: string,
    claimCouponApi?: ClaimCouponApi,
    options?: RequestInit
): Promise<BillingCouponClaimResponseApi> => {
    return apiMutator<BillingCouponClaimResponseApi>(getBillingOrganizationCouponsClaimCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(claimCouponApi),
    })
}

export const getBillingOrganizationCouponsOverviewRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/coupons/overview/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationCouponsOverviewRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingCouponsOverviewResponseApi> => {
    return apiMutator<BillingCouponsOverviewResponseApi>(
        getBillingOrganizationCouponsOverviewRetrieveUrl(organizationId),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getBillingOrganizationCreditsOverviewRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/credits/overview/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationCreditsOverviewRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingCreditsOverviewResponseApi> => {
    return apiMutator<BillingCreditsOverviewResponseApi>(
        getBillingOrganizationCreditsOverviewRetrieveUrl(organizationId),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getBillingOrganizationCreditsPurchaseCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/credits/purchase/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationCreditsPurchaseCreate = async (
    organizationId: string,
    billingCreditsPurchaseRequestApi: BillingCreditsPurchaseRequestApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingOrganizationCreditsPurchaseCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingCreditsPurchaseRequestApi),
    })
}

export const getBillingOrganizationDeactivateCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/deactivate/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationDeactivateCreate = async (
    organizationId: string,
    billingDeactivateRequestApi: BillingDeactivateRequestApi,
    options?: RequestInit
): Promise<BillingOverviewResponseApi> => {
    return apiMutator<BillingOverviewResponseApi>(getBillingOrganizationDeactivateCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingDeactivateRequestApi),
    })
}

export const getBillingFeaturesRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/features/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get the features the organization's plans include
 */
export const billingFeaturesRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingFeaturesApi> => {
    return apiMutator<BillingFeaturesApi>(getBillingFeaturesRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingForecastRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/forecast/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get the forecast for the rest of the billing period
 */
export const billingForecastRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingForecastApi> => {
    return apiMutator<BillingForecastApi>(getBillingForecastRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationGetInvoicesRetrieveUrl = (
    organizationId: string,
    params?: BillingOrganizationGetInvoicesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/get_invoices/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/get_invoices/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationGetInvoicesRetrieve = async (
    organizationId: string,
    params?: BillingOrganizationGetInvoicesRetrieveParams,
    options?: RequestInit
): Promise<BillingInvoiceSummaryResponseApi> => {
    return apiMutator<BillingInvoiceSummaryResponseApi>(
        getBillingOrganizationGetInvoicesRetrieveUrl(organizationId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getBillingInvoicesListUrl = (organizationId: string, params?: BillingInvoicesListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/invoices/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/invoices/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary List the organization's invoices
 */
export const billingInvoicesList = async (
    organizationId: string,
    params?: BillingInvoicesListParams,
    options?: RequestInit
): Promise<BillingInvoicesApi> => {
    return apiMutator<BillingInvoicesApi>(getBillingInvoicesListUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingInvoicesContentRetrieveUrl = (organizationId: string, invoiceId: string) => {
    return `/api/organizations/${organizationId}/billing/invoices/${invoiceId}/content/`
}

/**
 * The invoice document, streamed from the billing provider by PostHog under the same access
 * check as the list. The provider's own link never reaches the client.
 * @summary Download an invoice as PDF
 */
export const billingInvoicesContentRetrieve = async (
    organizationId: string,
    invoiceId: string,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getBillingInvoicesContentRetrieveUrl(organizationId, invoiceId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationLicensePartialUpdateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/license/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationLicensePartialUpdate = async (
    organizationId: string,
    patchedLicenseKeyApi?: PatchedLicenseKeyApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingOrganizationLicensePartialUpdateUrl(organizationId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLicenseKeyApi),
    })
}

export const getBillingLimitsRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/limits/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get the organization's spend limits
 */
export const billingLimitsRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingLimitsApi> => {
    return apiMutator<BillingLimitsApi>(getBillingLimitsRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationPeriodRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/period/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 * @summary Get the current organization billing period
 */
export const billingOrganizationPeriodRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingPeriodResponseApi> => {
    return apiMutator<BillingPeriodResponseApi>(getBillingOrganizationPeriodRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationPortalRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/portal/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationPortalRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingOrganizationPortalRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProductsListUrl = (organizationId: string, params?: BillingProductsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/products/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/products/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary List the organization's products
 */
export const billingProductsList = async (
    organizationId: string,
    params?: BillingProductsListParams,
    options?: RequestInit
): Promise<BillingProductsApi> => {
    return apiMutator<BillingProductsApi>(getBillingProductsListUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProductsRetrieveUrl = (
    organizationId: string,
    productKey: string,
    params?: BillingProductsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/products/${productKey}/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/products/${productKey}/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get one product
 */
export const billingProductsRetrieve = async (
    organizationId: string,
    productKey: string,
    params?: BillingProductsRetrieveParams,
    options?: RequestInit
): Promise<BillingProductApi> => {
    return apiMutator<BillingProductApi>(getBillingProductsRetrieveUrl(organizationId, productKey, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProductsSummaryRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/products/summary/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get every product in summary
 */
export const billingProductsSummaryRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingProductsSummaryApi> => {
    return apiMutator<BillingProductsSummaryApi>(getBillingProductsSummaryRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProjectListUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/projects/`
}

/**
 * Every project the organization has reported usage for, deleted ones included, so a caller knows which ids a project breakdown or a team_ids filter can name. Below full billing access the list is the projects the caller can see.
 * @summary List the projects with usage
 */
export const billingProjectList = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingProjectsApi> => {
    return apiMutator<BillingProjectsApi>(getBillingProjectListUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingSpendSummaryRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/spend/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get spend so far this billing period
 */
export const billingSpendSummaryRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingSpendSummaryApi> => {
    return apiMutator<BillingSpendSummaryApi>(getBillingSpendSummaryRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingSpendExportDownloadUrl = (organizationId: string, params?: BillingSpendExportDownloadParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/spend/export/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/spend/export/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Export spend as CSV
 */
export const billingSpendExportDownload = async (
    organizationId: string,
    params?: BillingSpendExportDownloadParams,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getBillingSpendExportDownloadUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingSpendTimeseriesRetrieveUrl = (
    organizationId: string,
    params?: BillingSpendTimeseriesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/spend/timeseries/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/spend/timeseries/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Spend over time
 */
export const billingSpendTimeseriesRetrieve = async (
    organizationId: string,
    params?: BillingSpendTimeseriesRetrieveParams,
    options?: RequestInit
): Promise<PaginatedBillingSpendTimeSeriesListApi> => {
    return apiMutator<PaginatedBillingSpendTimeSeriesListApi>(
        getBillingSpendTimeseriesRetrieveUrl(organizationId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getBillingOrganizationStartupsApplyCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/startups/apply/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationStartupsApplyCreate = async (
    organizationId: string,
    billingStartupApplicationRequestApi: BillingStartupApplicationRequestApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingOrganizationStartupsApplyCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingStartupApplicationRequestApi),
    })
}

export const getBillingSubscriptionRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/subscription/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get the organization's subscription
 */
export const billingSubscriptionRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingSubscriptionApi> => {
    return apiMutator<BillingSubscriptionApi>(getBillingSubscriptionRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingOrganizationSubscriptionSwitchPlanCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/subscription/switch-plan/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationSubscriptionSwitchPlanCreate = async (
    organizationId: string,
    billingSwitchPlanRequestApi: BillingSwitchPlanRequestApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingOrganizationSubscriptionSwitchPlanCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingSwitchPlanRequestApi),
    })
}

export const getBillingOrganizationTrialsActivateCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/trials/activate/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationTrialsActivateCreate = async (
    organizationId: string,
    billingTrialActivationRequestApi: BillingTrialActivationRequestApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingOrganizationTrialsActivateCreateUrl(organizationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(billingTrialActivationRequestApi),
    })
}

export const getBillingOrganizationTrialsCancelCreateUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/trials/cancel/`
}

/**
 * The billing API at /api/organizations/:organization_id/billing/, which names the organization instead of
 * following the user's current project.
 *
 * It shares that prefix with OrganizationBillingViewSet, which serves usage, spend and their exports at the same
 * paths in its own shapes, so this viewset leaves those reads to it.
 */
export const billingOrganizationTrialsCancelCreate = async (
    organizationId: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getBillingOrganizationTrialsCancelCreateUrl(organizationId), {
        ...options,
        method: 'POST',
    })
}

export const getBillingUsageSummaryRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/usage/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get usage so far this billing period
 */
export const billingUsageSummaryRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingUsageSummaryApi> => {
    return apiMutator<BillingUsageSummaryApi>(getBillingUsageSummaryRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingUsageExportDownloadUrl = (organizationId: string, params?: BillingUsageExportDownloadParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/usage/export/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/usage/export/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Export usage as CSV
 */
export const billingUsageExportDownload = async (
    organizationId: string,
    params?: BillingUsageExportDownloadParams,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getBillingUsageExportDownloadUrl(organizationId, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingUsageStatusRetrieveUrl = (organizationId: string) => {
    return `/api/organizations/${organizationId}/billing/usage/status/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Get usage against limits, without the counts
 */
export const billingUsageStatusRetrieve = async (
    organizationId: string,
    options?: RequestInit
): Promise<BillingUsageStatusApi> => {
    return apiMutator<BillingUsageStatusApi>(getBillingUsageStatusRetrieveUrl(organizationId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingUsageTimeseriesRetrieveUrl = (
    organizationId: string,
    params?: BillingUsageTimeseriesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/organizations/${organizationId}/billing/usage/timeseries/?${stringifiedParams}`
        : `/api/organizations/${organizationId}/billing/usage/timeseries/`
}

/**
 * Read billing state for an organization: subscription, products, features and usage.
 *
 * The schema attributes every operation here to the billing product. Without that the route
 * puts them under organizations, and the MCP tool scaffold, which matches by product, drops
 * the billing tools that name them.
 * @summary Usage over time
 */
export const billingUsageTimeseriesRetrieve = async (
    organizationId: string,
    params?: BillingUsageTimeseriesRetrieveParams,
    options?: RequestInit
): Promise<PaginatedBillingTimeSeriesPointListApi> => {
    return apiMutator<PaginatedBillingTimeSeriesPointListApi>(
        getBillingUsageTimeseriesRetrieveUrl(organizationId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getBillingProjectFeaturesRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/billing/features/`
}

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get the features the project's organization has
 */
export const billingProjectFeaturesRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<BillingFeaturesApi> => {
    return apiMutator<BillingFeaturesApi>(getBillingProjectFeaturesRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProjectPeriodRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/billing/period/`
}

/**
 * The billing period at /api/projects/:project_id/billing/period/, for callers that know the project but not
 * its organization.
 * @summary Get the current billing period of the project's organization
 */
export const billingProjectPeriodRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<BillingPeriodResponseApi> => {
    return apiMutator<BillingPeriodResponseApi>(getBillingProjectPeriodRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProjectProductsSummaryRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/billing/products/summary/`
}

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get every product in summary for the project's organization
 */
export const billingProjectProductsSummaryRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<BillingProductsSummaryApi> => {
    return apiMutator<BillingProductsSummaryApi>(getBillingProjectProductsSummaryRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProjectSpendExportDownloadUrl = (
    projectId: string,
    params?: BillingProjectSpendExportDownloadParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/billing/spend/export/?${stringifiedParams}`
        : `/api/projects/${projectId}/billing/spend/export/`
}

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Export a project's share of spend as CSV
 */
export const billingProjectSpendExportDownload = async (
    projectId: string,
    params?: BillingProjectSpendExportDownloadParams,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getBillingProjectSpendExportDownloadUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProjectSpendTimeseriesRetrieveUrl = (
    projectId: string,
    params?: BillingProjectSpendTimeseriesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/billing/spend/timeseries/?${stringifiedParams}`
        : `/api/projects/${projectId}/billing/spend/timeseries/`
}

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary A project's share of spend over time
 */
export const billingProjectSpendTimeseriesRetrieve = async (
    projectId: string,
    params?: BillingProjectSpendTimeseriesRetrieveParams,
    options?: RequestInit
): Promise<PaginatedBillingSpendTimeSeriesListApi> => {
    return apiMutator<PaginatedBillingSpendTimeSeriesListApi>(
        getBillingProjectSpendTimeseriesRetrieveUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getBillingProjectUsageRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/billing/usage/`
}

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get a project's usage so far this billing period
 */
export const billingProjectUsageRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<ProjectUsageSummaryApi> => {
    return apiMutator<ProjectUsageSummaryApi>(getBillingProjectUsageRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProjectUsageExportDownloadUrl = (
    projectId: string,
    params?: BillingProjectUsageExportDownloadParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/billing/usage/export/?${stringifiedParams}`
        : `/api/projects/${projectId}/billing/usage/export/`
}

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Export a project's usage as CSV
 */
export const billingProjectUsageExportDownload = async (
    projectId: string,
    params?: BillingProjectUsageExportDownloadParams,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getBillingProjectUsageExportDownloadUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProjectUsageStatusRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/billing/usage/status/`
}

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary Get whether the project's organization is over or near its limits, without the counts or limits
 */
export const billingProjectUsageStatusRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<ProjectBillingUsageStatusApi> => {
    return apiMutator<ProjectBillingUsageStatusApi>(getBillingProjectUsageStatusRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getBillingProjectUsageTimeseriesRetrieveUrl = (
    projectId: string,
    params?: BillingProjectUsageTimeseriesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/billing/usage/timeseries/?${stringifiedParams}`
        : `/api/projects/${projectId}/billing/usage/timeseries/`
}

/**
 * Read one project's usage and its share of the organization's spend, and its organization's
 * features, products and usage status.
 *
 * A credential reaches a project when it covers the project. An organization-wide session, personal
 * key or OAuth token covers every project. A project-scoped key covers its projects, and a project
 * secret key with `billing:read` covers its own project.
 * @summary A project's usage over time
 */
export const billingProjectUsageTimeseriesRetrieve = async (
    projectId: string,
    params?: BillingProjectUsageTimeseriesRetrieveParams,
    options?: RequestInit
): Promise<PaginatedBillingTimeSeriesPointListApi> => {
    return apiMutator<PaginatedBillingTimeSeriesPointListApi>(
        getBillingProjectUsageTimeseriesRetrieveUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}
