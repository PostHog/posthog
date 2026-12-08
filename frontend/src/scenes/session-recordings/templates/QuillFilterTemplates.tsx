import { Heading } from '@posthog/quill'

import { RecordingUniversalFilters, ReplayTemplateCategory } from '~/types'

import { replayTemplates } from './availableTemplates'
import { QuillFilterTemplateCard } from './QuillFilterTemplateCard'
import { ReplayTemplateUsedSource } from './sessionRecordingTemplatesLogic'

const allCategories: ReplayTemplateCategory[] = replayTemplates
    .flatMap((template) => template.categories)
    .filter((category, index, self) => self.indexOf(category) === index)

export function QuillFilterTemplates({
    source,
    onApply,
}: {
    source: ReplayTemplateUsedSource
    onApply: (filters: Partial<RecordingUniversalFilters>) => void
}): JSX.Element {
    return (
        <div className="flex flex-col gap-6">
            {allCategories.map((category) => (
                <section key={category} className="flex flex-col gap-2">
                    <Heading size="sm" render={<h3 className="m-0" />}>
                        {category}
                    </Heading>
                    <div className="grid grid-cols-[repeat(auto-fill,minmax(18rem,1fr))] items-start gap-2">
                        {replayTemplates
                            .filter((template) => template.categories.includes(category))
                            .map((template) => (
                                <QuillFilterTemplateCard
                                    key={template.key}
                                    template={template}
                                    category={category}
                                    source={source}
                                    onApply={onApply}
                                />
                            ))}
                    </div>
                </section>
            ))}
        </div>
    )
}
