import { HogFunctionTemplateType } from '~/types'

export function destinationPickerFilter(
    templateIdsAtTopLevel: string[]
): (template: HogFunctionTemplateType) => boolean {
    return (template: HogFunctionTemplateType): boolean => {
        if (template.type !== 'destination' || templateIdsAtTopLevel.includes(template.id)) {
            return false
        }

        if (template.mapping_templates?.length && template.inputs_schema?.some((input) => input.secret)) {
            return false
        }

        return !['hidden', 'coming_soon'].includes(template.status)
    }
}
