import escapeStringRegexp from 'escape-string-regexp'
import { deepEqual as equal } from 'fast-equals'
import { Summary } from 'prom-client'

import { stringToBoolean } from '~/common/utils/env-utils'
import { mutatePostIngestionEventWithElementsList } from '~/common/utils/event'
import { captureException } from '~/common/utils/posthog'
import { createTrackedRE2 } from '~/common/utils/tracked-re2'
import { stringify } from '~/common/utils/utils'
import { Properties } from '~/plugin-scaffold'

import {
    Action,
    ActionStep,
    CohortPropertyFilter,
    Element,
    ElementPropertyFilter,
    EventPropertyFilter,
    PersonPropertyFilter,
    PostIngestionEvent,
    PropertyFilter,
    PropertyFilterWithOperator,
    PropertyOperator,
    StringMatching,
} from '../../types'
import { ActionManager } from './action-manager'

const propertyOperatorToRequiredValueType: Partial<Record<PropertyOperator, string[]>> = {
    [PropertyOperator.IContains]: ['string'],
    [PropertyOperator.NotIContains]: ['string'],
    [PropertyOperator.Regex]: ['string'],
    [PropertyOperator.NotRegex]: ['string'],
    [PropertyOperator.GreaterThan]: ['number', 'boolean'],
    [PropertyOperator.LessThan]: ['number', 'boolean'],
}

const emptyMatchingOperator: Partial<Record<PropertyOperator, boolean>> = {
    [PropertyOperator.IsNotSet]: true,
    [PropertyOperator.IsNot]: true,
    [PropertyOperator.NotIContains]: true,
    [PropertyOperator.NotRegex]: true,
}

const actionMatchMsSummary = new Summary({
    name: 'action_match_ms',
    help: 'Time taken to match actions',
    percentiles: [0.5, 0.9, 0.95, 0.99],
})

export function castingCompare(
    a: any,
    b: any,
    operator: PropertyOperator.Exact | PropertyOperator.IsNot | PropertyOperator.LessThan | PropertyOperator.GreaterThan
): boolean {
    if (a === null) {
        a = 'null'
    }
    if (b === null) {
        b = 'null'
    }

    switch (operator) {
        case PropertyOperator.Exact:
            if (a == b) {
                return true
            }
            break
        case PropertyOperator.IsNot:
            if (a != b) {
                return true
            }
            break
        case PropertyOperator.LessThan:
            if (typeof a !== 'string' && typeof b !== 'string' && a < b) {
                return true
            }
            break
        case PropertyOperator.GreaterThan:
            if (typeof a !== 'string' && typeof b !== 'string' && a > b) {
                return true
            }
            break
        default:
            throw new Error(`Operator ${operator} is not supported in castingCompare!`)
    }
    if (typeof a !== typeof b) {
        const aCast = Number(stringToBoolean(a, true) ?? a)
        const bCast = Number(stringToBoolean(b, true) ?? b)
        switch (operator) {
            case PropertyOperator.Exact:
                return aCast == bCast
            case PropertyOperator.IsNot:
                return aCast != bCast
            case PropertyOperator.LessThan:
                return aCast < bCast
            case PropertyOperator.GreaterThan:
                return aCast > bCast
        }
    }
    return false
}

export function matchString(actual: string, expected: string, matching: StringMatching): boolean {
    switch (matching) {
        case StringMatching.Regex:
            try {
                return createTrackedRE2(expected, undefined, 'action-matcher:matchString').test(actual)
            } catch {
                return false
            }
        case StringMatching.Exact:
            return expected === actual
        case StringMatching.Contains:
            const adjustedRegExpString = escapeStringRegexp(expected).replace(/_/g, '.').replace(/%/g, '.*')
            return new RegExp(adjustedRegExpString).test(actual)
    }
}

export class ActionMatcher {
    constructor(private actionManager: ActionManager) {}

    public hasWebhooks(teamId: number): boolean {
        return Object.keys(this.actionManager.getTeamActions(teamId)).length > 0
    }

    public match(event: PostIngestionEvent): Action[] {
        const matchingStart = new Date()
        const teamActions: Action[] = Object.values(this.actionManager.getTeamActions(event.teamId))
        const teamActionsMatching: boolean[] = teamActions.map((action) => this.checkAction(event, action))
        const matches: Action[] = []
        for (let i = 0; i < teamActionsMatching.length; i++) {
            if (teamActionsMatching[i]) {
                matches.push(teamActions[i])
            }
        }
        actionMatchMsSummary.observe(new Date().getTime() - matchingStart.getTime())
        return matches
    }

    public getActionById(teamId: number, actionId: number): Action | undefined {
        return this.actionManager.getTeamActions(teamId)[actionId]
    }

    public checkAction(event: PostIngestionEvent, action: Action): boolean {
        for (const step of action.steps) {
            try {
                if (this.checkStep(event, step)) {
                    return true
                }
            } catch (error) {
                captureException(error, {
                    tags: { team_id: action.team_id },
                    extra: { event, action, step },
                })
            }
        }
        return false
    }

    private getElementsList(event: PostIngestionEvent): Element[] {
        mutatePostIngestionEventWithElementsList(event)

        return event.elementsList ?? []
    }

    private checkStep(event: PostIngestionEvent, step: ActionStep): boolean {
        return (
            this.checkStepUrl(event, step) &&
            this.checkStepEvent(event, step) &&
            this.checkStepElement(event, step) &&
            this.checkStepFilters(event, step)
        )
    }

    private checkStepUrl(event: PostIngestionEvent, step: ActionStep): boolean {
        if (step.url) {
            const eventUrl = event.properties?.$current_url
            if (!eventUrl || typeof eventUrl !== 'string') {
                return false
            }
            if (!matchString(eventUrl, step.url, step.url_matching || StringMatching.Contains)) {
                return false
            }
        }
        return true
    }

    private checkStepElement(event: PostIngestionEvent, step: ActionStep): boolean {
        if (step.href || step.tag_name || step.text) {
            const elements = this.getElementsList(event)
            if (
                !elements.some((element) => {
                    if (
                        step.href &&
                        !matchString(element.href || '', step.href, step.href_matching || StringMatching.Exact)
                    ) {
                        return false
                    }
                    if (step.tag_name && element.tag_name !== step.tag_name) {
                        return false
                    }
                    if (
                        step.text &&
                        !matchString(element.text || '', step.text, step.text_matching || StringMatching.Exact)
                    ) {
                        return false
                    }
                    return true
                })
            ) {
                return false
            }
        }
        if (step.selector && !this.checkElementsAgainstSelector(event, step.selector)) {
            return false
        }
        return true
    }

    private checkStepEvent(event: PostIngestionEvent, step: ActionStep): boolean {
        if (step.event && event.event !== step.event) {
            return false
        }
        return true
    }

    private checkStepFilters(event: PostIngestionEvent, step: ActionStep): boolean {
        if (step.properties && step.properties.length) {
            for (const filter of step.properties) {
                if (!this.checkEventAgainstFilterAsync(event, filter)) {
                    return false
                }
            }
        }
        return true
    }

    private checkEventAgainstFilterSync(event: PostIngestionEvent, filter: PropertyFilter): boolean {
        switch (filter.type) {
            case 'event':
                return this.checkEventAgainstEventFilter(event, filter)
            case 'person':
                return this.checkEventAgainstPersonFilter(event, filter)
            case 'element':
                return this.checkEventAgainstElementFilter(event, filter)
            default:
                return false
        }
    }

    private checkEventAgainstFilterAsync(event: PostIngestionEvent, filter: PropertyFilter): boolean {
        const match = this.checkEventAgainstFilterSync(event, filter)

        if (match) {
            return match
        }

        switch (filter.type) {
            case 'cohort':
                return this.checkEventAgainstCohortFilter(event, filter)
            default:
                return false
        }
    }

    private checkEventAgainstEventFilter(event: PostIngestionEvent, filter: EventPropertyFilter): boolean {
        return this.checkPropertiesAgainstFilter(event.properties, filter)
    }

    private checkEventAgainstPersonFilter(event: PostIngestionEvent, filter: PersonPropertyFilter): boolean {
        if (!event.person_properties) {
            return !!(filter.operator && emptyMatchingOperator[filter.operator])
        }
        return this.checkPropertiesAgainstFilter(event.person_properties, filter)
    }

    private checkEventAgainstElementFilter(event: PostIngestionEvent, filter: ElementPropertyFilter): boolean {
        if (filter.key === 'selector') {
            const okValues = Array.isArray(filter.value) ? filter.value : [filter.value]
            return okValues.some((okValue) =>
                okValue ? this.checkElementsAgainstSelector(event, okValue.toString()) : false
            )
        } else {
            return this.getElementsList(event).some((element) => this.checkPropertiesAgainstFilter(element, filter))
        }
    }

    private checkEventAgainstCohortFilter(event: PostIngestionEvent, filter: CohortPropertyFilter): boolean {
        let cohortId = filter.value
        if (cohortId === 'all') {
            return true
        }
        if (!event.person_id) {
            return false
        }
        if (typeof cohortId !== 'number') {
            cohortId = parseInt(cohortId)
        }
        if (isNaN(cohortId)) {
            throw new Error(`Can't match against invalid cohort ID value "${filter.value}!"`)
        }
        return false
    }

    private checkPropertiesAgainstFilter(
        properties: Properties | null | undefined,
        filter: PropertyFilterWithOperator
    ): boolean {
        const foundValue = properties?.[filter.key]
        if (foundValue === undefined) {
            return !!(filter.operator && emptyMatchingOperator[filter.operator])
        }

        const okValues = Array.isArray(filter.value) ? filter.value : [filter.value]
        let foundValueLowerCase: string

        const requiredValueType = filter.operator && propertyOperatorToRequiredValueType[filter.operator]
        if (requiredValueType && !requiredValueType.includes(typeof foundValue)) {
            return !!(filter.operator && emptyMatchingOperator[filter.operator])
        }

        let test: (okValue: any) => boolean
        switch (filter.operator) {
            case PropertyOperator.IsNot:
                test = (okValue) => castingCompare(foundValue, okValue, PropertyOperator.IsNot)
                break
            case PropertyOperator.IContains:
                foundValueLowerCase = foundValue.toLowerCase()
                test = (okValue) => foundValueLowerCase.includes(stringify(okValue).toLowerCase())
                break
            case PropertyOperator.NotIContains:
                foundValueLowerCase = foundValue.toLowerCase()
                test = (okValue) => !foundValueLowerCase.includes(stringify(okValue).toLowerCase())
                break
            case PropertyOperator.Regex:
                test = (okValue) =>
                    createTrackedRE2(stringify(okValue), undefined, 'action-matcher:propertyFilter').test(foundValue)
                break
            case PropertyOperator.NotRegex:
                test = (okValue) =>
                    !createTrackedRE2(stringify(okValue), undefined, 'action-matcher:propertyFilter').test(foundValue)
                break
            case PropertyOperator.GreaterThan:
                test = (okValue) => castingCompare(foundValue, okValue, PropertyOperator.GreaterThan)
                break
            case PropertyOperator.LessThan:
                test = (okValue) => castingCompare(foundValue, okValue, PropertyOperator.LessThan)
                break
            case PropertyOperator.IsSet:
                test = () => foundValue !== undefined
                break
            case PropertyOperator.IsNotSet:
                test = () => foundValue === undefined
                break
            case PropertyOperator.Exact:
            default:
                test = (okValue) => castingCompare(foundValue, okValue, PropertyOperator.Exact)
        }

        return okValues.some(test)
    }

    public checkElementsAgainstSelector(event: PostIngestionEvent, selector: string, escapeSlashes = true): boolean {
        const elements = this.getElementsList(event)
        const parts: SelectorPart[] = []
        selector = selector
            .replace(/> \* > /g, '')
            .replace(/> \*/g, '')
            .trim()
        const tags = selector.split(' ')
        for (let partIndex = 0; partIndex < tags.length; partIndex++) {
            const tag = tags[partIndex]
            if (tag === '>' || tag === '') {
                continue
            }
            const directDescendant = partIndex > 0 && tags[partIndex - 1] === '>'
            const part = new SelectorPart(tag, directDescendant, escapeSlashes)
            part.uniqueOrder = parts.filter((p) => equal(p.requirements, part.requirements)).length
            parts.push(part)
        }
        if (parts.some((part) => part.unsatisfiable)) {
            return false
        }
        let baseElementIndex = elements.length
        let wasPartMatched = true
        let partIndex = 0
        while (partIndex < parts.length) {
            if (baseElementIndex <= 0) {
                return false
            }
            const part = parts[partIndex]
            wasPartMatched = false
            for (let depthDiff = 1; baseElementIndex - depthDiff >= 0; depthDiff++) {
                const currentElementIndex = baseElementIndex - depthDiff
                if (
                    this.checkElementAgainstSelectorPartRequirements(elements[currentElementIndex], part.requirements)
                ) {
                    baseElementIndex = currentElementIndex
                    wasPartMatched = true
                    break
                } else if (part.directDescendant) {
                    break
                }
            }
            if (wasPartMatched) {
                partIndex++
            } else {
                if (part.directDescendant) {
                    partIndex--
                } else {
                    baseElementIndex--
                }
            }
        }
        return wasPartMatched
    }

    private checkElementAgainstSelectorPartRequirements(element: Element, requirements: Partial<Element>): boolean {
        if (requirements.text && element.text !== requirements.text) {
            return false
        }
        if (requirements.tag_name && element.tag_name !== requirements.tag_name) {
            return false
        }
        if (requirements.href && element.href !== requirements.href) {
            return false
        }
        if (requirements.attr_id && element.attr_id !== requirements.attr_id) {
            return false
        }
        if (requirements.attr_class) {
            if (
                !element.attr_class?.length ||
                !requirements.attr_class.every((className) => element.attr_class!.includes(className))
            ) {
                return false
            }
        }
        if (requirements.nth_child && element.nth_child !== requirements.nth_child) {
            return false
        }
        if (requirements.nth_of_type && element.nth_of_type !== requirements.nth_of_type) {
            return false
        }
        if (requirements.attributes) {
            const { attributes } = element
            if (!attributes) {
                return false
            }
            for (const [key, value] of Object.entries(requirements.attributes)) {
                if (attributes[`attr__${key}`] !== value) {
                    return false
                }
            }
        }
        return true
    }
}

class SelectorPart {
    directDescendant: boolean
    uniqueOrder: number
    requirements: Partial<Element>
    unsatisfiable: boolean

    constructor(tag: string, directDescendant: boolean, escapeSlashes: boolean) {
        const ATTRIBUTE_SELECTOR_REGEX = /\[\s*([^\]\s=]+)\s*=\s*(['"])(.*?)\2\s*\]/
        const COLON_SELECTOR_REGEX = /:([A-Za-z-]+)\((\d+)\)/
        const FINAL_TAG_REGEX = /^([A-Za-z0-9]+)/

        this.directDescendant = directDescendant
        this.uniqueOrder = 0
        this.requirements = {}
        this.unsatisfiable = false

        let attributeSelector = tag.match(ATTRIBUTE_SELECTOR_REGEX)
        while (attributeSelector) {
            tag =
                tag.slice(0, attributeSelector.index) +
                tag.slice(attributeSelector.index! + attributeSelector[0].length)
            const attribute = attributeSelector[1].toLowerCase()
            const attributeValue = attributeSelector[3]
            switch (attribute) {
                case 'id':
                    this.noteConflict(this.requirements.attr_id, attributeValue.toLowerCase())
                    this.requirements.attr_id = attributeValue.toLowerCase()
                    break
                case 'href':
                    this.noteConflict(this.requirements.href, attributeValue)
                    this.requirements.href = attributeValue
                    break
                default:
                    if (!this.requirements.attributes) {
                        this.requirements.attributes = {}
                    }
                    this.noteConflict(this.requirements.attributes[attribute], attributeValue)
                    this.requirements.attributes[attribute] = attributeValue
                    break
            }
            attributeSelector = tag.match(ATTRIBUTE_SELECTOR_REGEX)
        }
        for (
            let colonSelector = tag.match(COLON_SELECTOR_REGEX);
            colonSelector;
            colonSelector = tag.match(COLON_SELECTOR_REGEX)
        ) {
            tag = tag.slice(0, colonSelector.index) + tag.slice(colonSelector.index! + colonSelector[0].length)
            const parsedArgument = parseInt(colonSelector[2])
            if (!parsedArgument) {
                continue
            }
            switch (colonSelector[1]) {
                case 'nth-child':
                    this.noteConflict(this.requirements.nth_child, parsedArgument)
                    this.requirements.nth_child = parsedArgument
                    break
                case 'nth-of-type':
                    this.noteConflict(this.requirements.nth_of_type, parsedArgument)
                    this.requirements.nth_of_type = parsedArgument
                    break
                default:
                    continue
            }
        }
        if (tag.includes('.')) {
            const classParts = tag.split('.')
            this.requirements.attr_class = classParts.slice(1)
            if (escapeSlashes) {
                this.requirements.attr_class = this.requirements.attr_class.map(this.unescapeClassName.bind(this))
            }
            tag = classParts[0]
        }
        const finalTag = tag.match(FINAL_TAG_REGEX)
        if (finalTag) {
            this.requirements.tag_name = finalTag[1]
        }
    }

    private noteConflict(current: string | number | undefined, next: string | number): void {
        if (current !== undefined && current !== next) {
            this.unsatisfiable = true
        }
    }

    private unescapeClassName(className: string): string {
        return className
            .split('\\\\')
            .map((p) => p.replace(/\\/g, ''))
            .join('\\')
    }
}
