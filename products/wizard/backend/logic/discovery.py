from products.wizard.backend.facade.contracts import (
    WizardDiscoveredProject,
    WizardProjectDiscovery,
    WizardProjectDiscoverySelection,
    WizardProjectOption,
    WizardProjectTraitSourceAnswer,
)


def project_option_to_mapping(option: WizardProjectOption) -> dict[str, object]:
    return {
        "path": option.path,
        "framework": option.framework,
        "framework_name": option.framework_name,
        "eligible": option.eligible,
        "exclusion_reason": option.exclusion_reason,
        "is_main_app": option.is_main_app,
    }


def discovery_to_mapping(discovery: WizardProjectDiscovery) -> dict[str, object]:
    return {
        "repo_type": discovery.repo_type.value,
        "workspace_tool": discovery.workspace_tool,
        "complete": discovery.complete,
        "project_count": discovery.project_count,
        "projects": [_project_to_mapping(project) for project in discovery.projects],
        "selection": _selection_to_mapping(discovery.selection) if discovery.selection is not None else None,
    }


def _project_to_mapping(project: WizardDiscoveredProject) -> dict[str, object]:
    return {
        "path": project.path,
        "traits": dict(project.traits),
        "sources": {
            trait: [_source_answer_to_mapping(answer) for answer in answers]
            for trait, answers in project.sources.items()
        },
        "unsettled": list(project.unsettled),
    }


def _source_answer_to_mapping(answer: WizardProjectTraitSourceAnswer) -> dict[str, object]:
    mapping: dict[str, object] = {"source": answer.source.value, "value": answer.value}
    if answer.confidence is not None:
        mapping["confidence"] = answer.confidence
    return mapping


def _selection_to_mapping(selection: WizardProjectDiscoverySelection) -> dict[str, object]:
    return {
        "program_id": selection.program_id,
        "projects": [project_option_to_mapping(option) for option in selection.projects],
        "default_project": selection.default_project,
        "selected_project": selection.selected_project,
        "picked_by": selection.picked_by.value,
    }
