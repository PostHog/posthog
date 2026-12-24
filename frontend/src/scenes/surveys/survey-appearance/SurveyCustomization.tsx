import { useValues } from 'kea'
import type { ReactNode } from 'react'

import { LemonCheckbox, LemonDivider, LemonInput } from '@posthog/lemon-ui'

import { PayGateMini } from 'lib/components/PayGateMini/PayGateMini'
import { upgradeModalLogic } from 'lib/components/UpgradeModal/upgradeModalLogic'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { SurveyTheme, defaultSurveyAppearance, getMatchingSurveyThemeId } from 'scenes/surveys/constants'
import { useSiteThemeCard } from 'scenes/surveys/survey-appearance/SiteThemeCard'
import { SurveyAppearanceModal } from 'scenes/surveys/survey-appearance/SurveyAppearanceModal'
import {
    SurveyColorsAppearance,
    SurveyContainerAppearance,
} from 'scenes/surveys/survey-appearance/SurveyAppearanceSections'
import { SurveyBehaviorOptions } from 'scenes/surveys/survey-appearance/SurveyBehaviorOptions'
import { CustomizationProps } from 'scenes/surveys/survey-appearance/types'
import { SurveyThemeSelector } from 'scenes/surveys/wizard/SurveyThemeSelector'

import { AvailableFeature, SurveyType } from '~/types'

import { reportSurveyThemeSelected } from 'products/surveys/frontend/surveyUsage'

import { surveysLogic } from '../surveysLogic'
import { QuillCustomization } from './QuillCustomization'

function CustomizationSection({
    title,
    description,
    children,
}: {
    title: string
    description?: string
    children: ReactNode
}): JSX.Element {
    return (
        <section className="space-y-3">
            <div className="space-y-0.5">
                <h3 className="m-0 text-sm font-semibold">{title}</h3>
                {description ? <p className="m-0 text-xs text-secondary">{description}</p> : null}
            </div>
            {children}
        </section>
    )
}

export function Customization({
    survey,
    hasRatingButtons,
    hasPlaceholderText,
    hasBranchingLogic,
    onAppearanceChange,
    deleteBranchingLogic,
    validationErrors,
    disabledReason,
}: CustomizationProps): JSX.Element {
    const { surveysStylingAvailable } = useValues(surveysLogic)
    const { guardAvailableFeature } = useValues(upgradeModalLogic)

    const surveyAppearance = { ...defaultSurveyAppearance, ...survey.appearance }
    const selectedThemeId = getMatchingSurveyThemeId(survey.appearance)
    const selectTheme = (theme: SurveyTheme): void => {
        reportSurveyThemeSelected(survey, theme.id)
        onAppearanceChange(theme.appearance)
    }
    const siteThemeCard = useSiteThemeCard({
        survey,
        appearance: surveyAppearance,
        onSelectTheme: selectTheme,
        disabled: !surveysStylingAvailable || !!disabledReason,
    })
    const quillSurface = useQuillSurface()

    const onWhiteLabelChange = (checked: boolean): void => {
        if (checked) {
            guardAvailableFeature(AvailableFeature.WHITE_LABELLING, () => onAppearanceChange({ whiteLabel: checked }))
        } else {
            onAppearanceChange({ whiteLabel: checked })
        }
    }

    const onPopupDelayToggle = (checked: boolean): void => {
        const surveyPopupDelaySeconds = checked ? 5 : undefined
        onAppearanceChange({ surveyPopupDelaySeconds })
    }

    const onPopupDelayChange = (newValue: number | undefined): void => {
        if (newValue && newValue > 0) {
            onAppearanceChange({ surveyPopupDelaySeconds: newValue })
        } else {
            onAppearanceChange({
                surveyPopupDelaySeconds: undefined,
            })
        }
    }

    if (quillSurface) {
        return (
            <QuillCustomization
                survey={survey}
                surveyAppearance={surveyAppearance}
                selectedThemeId={selectedThemeId}
                onSelectTheme={selectTheme}
                siteThemeCard={siteThemeCard}
                surveysStylingAvailable={surveysStylingAvailable}
                hasRatingButtons={hasRatingButtons}
                hasPlaceholderText={hasPlaceholderText}
                hasBranchingLogic={hasBranchingLogic}
                deleteBranchingLogic={deleteBranchingLogic}
                onAppearanceChange={onAppearanceChange}
                validationErrors={validationErrors}
                disabledReason={disabledReason}
                onWhiteLabelChange={onWhiteLabelChange}
                onPopupDelayToggle={onPopupDelayToggle}
                onPopupDelayChange={onPopupDelayChange}
            />
        )
    }

    return (
        <div className="flex flex-col divide-y divide-border [&>*]:py-5 [&>*:first-child]:pt-0 [&>*:last-child]:pb-0">
            {!surveysStylingAvailable && (
                <PayGateMini feature={AvailableFeature.SURVEYS_STYLING} featureDetail="survey-customization">
                    <></>
                </PayGateMini>
            )}

            <CustomizationSection
                title="Theme"
                description="Start with a preset, then fine-tune individual colors below."
            >
                <SurveyThemeSelector
                    selectedThemeId={selectedThemeId}
                    onSelectTheme={selectTheme}
                    disabled={!surveysStylingAvailable || !!disabledReason}
                    showHeader={false}
                    leadingCard={siteThemeCard}
                />
            </CustomizationSection>

            <CustomizationSection title="Colors">
                <SurveyColorsAppearance
                    appearance={surveyAppearance}
                    onAppearanceChange={onAppearanceChange}
                    validationErrors={validationErrors}
                    customizeRatingButtons={hasRatingButtons}
                    customizePlaceholderText={hasPlaceholderText}
                    disabledReason={disabledReason}
                />
            </CustomizationSection>

            {survey.type !== SurveyType.ExternalSurvey && (
                <CustomizationSection
                    title="Layout"
                    description="Container, placement, and typography. Container settings only apply to web surveys. Position also applies on iOS and React Native, and font family on iOS, Android, Flutter, and React Native."
                >
                    <SurveyContainerAppearance
                        appearance={surveyAppearance}
                        onAppearanceChange={onAppearanceChange}
                        validationErrors={validationErrors}
                        surveyType={survey.type}
                        disabledReason={disabledReason}
                    />
                    <SurveyAppearanceModal
                        survey={survey}
                        onAppearanceChange={onAppearanceChange}
                        hasPlaceholderText={hasPlaceholderText}
                        hasRatingButtons={hasRatingButtons}
                        validationErrors={validationErrors}
                        disabledReason={disabledReason}
                    />
                </CustomizationSection>
            )}

            <CustomizationSection title="Behavior">
                <div className="flex flex-col gap-3">
                    <LemonCheckbox
                        label="Hide PostHog branding"
                        onChange={onWhiteLabelChange}
                        checked={survey.appearance?.whiteLabel}
                        disabledReason={disabledReason}
                    />
                    <LemonDivider className="my-0" />
                    <SurveyBehaviorOptions
                        survey={survey}
                        onAppearanceChange={onAppearanceChange}
                        disabledReason={disabledReason}
                        hasBranchingLogic={hasBranchingLogic}
                        deleteBranchingLogic={deleteBranchingLogic}
                    />
                </div>
                {survey.type !== SurveyType.ExternalSurvey && (
                    <>
                        <LemonDivider className="my-3" />
                        <LemonField.Pure>
                            <div className="flex flex-row items-center gap-2 font-medium">
                                <LemonCheckbox
                                    checked={!!survey.appearance?.surveyPopupDelaySeconds}
                                    onChange={onPopupDelayToggle}
                                    disabledReason={disabledReason}
                                />
                                Delay survey popup by at least{' '}
                                <LemonInput
                                    type="number"
                                    data-attr="survey-popup-delay-input"
                                    size="small"
                                    min={1}
                                    max={3600}
                                    value={survey.appearance?.surveyPopupDelaySeconds || NaN}
                                    onChange={onPopupDelayChange}
                                    className="w-12 ignore-error-border"
                                    disabledReason={disabledReason}
                                />{' '}
                                seconds once the display conditions are met.
                            </div>
                        </LemonField.Pure>
                    </>
                )}
            </CustomizationSection>
        </div>
    )
}
