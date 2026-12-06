import { LemonSelect, LemonSwitch } from '@posthog/lemon-ui'

import type { AnonymityEnumApi, SurveyMembersOnlyApi } from '../../generated/api.schemas'

const ANONYMITY_OPTIONS: { value: AnonymityEnumApi; label: string }[] = [
    { value: 'respondent_choice', label: 'Each person chooses to be named or anonymous' },
    { value: 'anonymous', label: 'Responses are always anonymous' },
    { value: 'named', label: 'Responses are always named' },
]

const DEFAULT_SETTINGS: SurveyMembersOnlyApi = {
    anonymity: 'respondent_choice',
    allow_multiple_responses: false,
    show_results_to_respondents: true,
}

export interface SurveyMembersOnlySettingProps {
    value: SurveyMembersOnlyApi | null | undefined
    onChange: (value: SurveyMembersOnlyApi | null) => void
}

export function SurveyMembersOnlySetting({ value, onChange }: SurveyMembersOnlySettingProps): JSX.Element {
    return (
        <div className="flex flex-col gap-2">
            <LemonSwitch
                checked={!!value}
                onChange={(checked) => onChange(checked ? DEFAULT_SETTINGS : null)}
                label="Only project members can respond"
                tooltip="People sign in to PostHog before they see the survey, and each person responds once. The questions are not shown on the public page."
                bordered
                data-attr="survey-members-only-toggle"
            />
            {value ? (
                <>
                    <LemonSelect
                        value={value.anonymity}
                        onChange={(anonymity) => onChange({ ...value, anonymity })}
                        options={ANONYMITY_OPTIONS}
                        fullWidth
                        data-attr="survey-members-only-anonymity"
                    />
                    <LemonSwitch
                        checked={value.show_results_to_respondents ?? true}
                        onChange={(checked) => onChange({ ...value, show_results_to_respondents: checked })}
                        label="Show results to people after they respond"
                        bordered
                    />
                </>
            ) : null}
        </div>
    )
}
