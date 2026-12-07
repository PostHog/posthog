from products.wizard.backend.facade.contracts import (
    WizardAppDiscovery,
    WizardAppDiscoverySelection,
    WizardAppOption,
    WizardAppTraitSourceAnswer,
    WizardDiscoveredApp,
)


def app_option_to_mapping(option: WizardAppOption) -> dict[str, object]:
    return {
        "path": option.path,
        "framework": option.framework,
        "framework_name": option.framework_name,
        "eligible": option.eligible,
        "exclusion_reason": option.exclusion_reason,
        "is_main_app": option.is_main_app,
    }


def discovery_to_mapping(discovery: WizardAppDiscovery) -> dict[str, object]:
    return {
        "repo_type": discovery.repo_type.value,
        "workspace_tool": discovery.workspace_tool,
        "complete": discovery.complete,
        "app_count": discovery.app_count,
        "apps": [_app_to_mapping(app) for app in discovery.apps],
        "selection": _selection_to_mapping(discovery.selection) if discovery.selection is not None else None,
    }


def _app_to_mapping(app: WizardDiscoveredApp) -> dict[str, object]:
    return {
        "path": app.path,
        "traits": dict(app.traits),
        "sources": {
            trait: [_source_answer_to_mapping(answer) for answer in answers] for trait, answers in app.sources.items()
        },
        "unsettled": list(app.unsettled),
    }


def _source_answer_to_mapping(answer: WizardAppTraitSourceAnswer) -> dict[str, object]:
    mapping: dict[str, object] = {"source": answer.source.value, "value": answer.value}
    if answer.confidence is not None:
        mapping["confidence"] = answer.confidence
    return mapping


def _selection_to_mapping(selection: WizardAppDiscoverySelection) -> dict[str, object]:
    return {
        "program_id": selection.program_id,
        "apps": [app_option_to_mapping(option) for option in selection.apps],
        "default_app": selection.default_app,
        "selected_app": selection.selected_app,
        "picked_by": selection.picked_by.value,
    }
