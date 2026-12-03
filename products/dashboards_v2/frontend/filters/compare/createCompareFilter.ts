import { type FilterDefinition, defineFilter } from '../filterDefinition'
import { CompareFilter } from './CompareFilter'
import { COMPARE_FILTER_SPEC, type CompareFilterConfig, type CompareFilterValue } from './compareFilterSpec'

export function createCompareFilter(): FilterDefinition {
    return defineFilter<CompareFilterConfig, CompareFilterValue>({ ...COMPARE_FILTER_SPEC, Control: CompareFilter })
}
