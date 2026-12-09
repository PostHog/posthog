import { useValues } from 'kea'

import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { IssueTag } from '../../../components/IssueTag/IssueTag'
import { IssueTagRuleKindEnumApi } from '../../../generated/api.schemas'
import { RuleList } from '../rules/RuleList'
import { ErrorTrackingRuleType, ErrorTrackingTagRule } from '../rules/types'
import { TagRuleModal } from './TagRuleModal'
import { tagRuleModalLogic } from './tagRuleModalLogic'

export function TagRules(): JSX.Element {
    const { mentionsDecisionModelRules } = useValues(tagRuleModalLogic)

    return (
        <RuleList
            ruleType={ErrorTrackingRuleType.Tag}
            modalLogic={tagRuleModalLogic}
            modal={<TagRuleModal />}
            taxonomicGroupTypes={[TaxonomicFilterGroupType.EventProperties]}
            pageKeyPrefix="tag-rule"
            description={
                <>
                    <p>
                        Tag issues based on their exception properties. Each rule adds its tag to every new issue whose
                        first exception matches its filters, so one issue can get several tags. Once a day, rules also
                        tag other issues that had a matching exception in the past day. Filters on the exception list
                        check only the first exception. Deleting a rule removes its tag from every issue.
                    </p>
                    {mentionsDecisionModelRules && (
                        <p>
                            A decision model rule asks an AI model a yes/no question about the first exception of each
                            new issue. It does not check existing issues.
                        </p>
                    )}
                </>
            }
            renderCardHeaderExtra={(rule: ErrorTrackingTagRule) => (
                <>
                    <span className="text-muted">·</span>
                    <IssueTag className="max-w-40" title={rule.label} label={rule.label} color={rule.color} />
                </>
            )}
            summarizeRule={(rule: ErrorTrackingTagRule) =>
                rule.kind === IssueTagRuleKindEnumApi.DecisionModel
                    ? { label: 'Decision model', text: rule.question }
                    : null
            }
        />
    )
}
