import './PreviewChoices.css'

import type { MenuAction } from './menuAction'
import type { MenuParts } from './MenuActionList'

/** Exclusive choices as a grid, each drawn by its `preview` above its label. */
export function PreviewChoices({ choices, parts }: { choices: MenuAction[]; parts: MenuParts }): JSX.Element {
    const { Item } = parts
    return (
        <div className="PreviewChoices">
            {choices.map((choice) => (
                <Item
                    key={choice.key}
                    data-attr={choice.dataAttr}
                    aria-checked={!!choice.checked}
                    role="menuitemradio"
                    disabled={!!choice.disabledReason}
                    closeOnClick={!choice.keepOpen}
                    onClick={choice.onSelect}
                    title={choice.disabledReason ?? undefined}
                    // A div, not the default button, since a preview can hold buttons of its own, such as a chart's legend.
                    render={<div />}
                    // A utility, so it replaces the item's own `items-center` rather than losing to it.
                    className="PreviewChoices__item items-stretch"
                >
                    <span className="PreviewChoices__preview" aria-hidden="true">
                        {choice.preview?.()}
                    </span>
                    <span className="PreviewChoices__label">{choice.label}</span>
                </Item>
            ))}
        </div>
    )
}
