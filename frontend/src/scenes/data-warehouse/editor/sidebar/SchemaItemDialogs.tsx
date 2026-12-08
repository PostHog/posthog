import { useActions, useValues } from 'kea'

import { PropertyDefinitionEditModal } from 'scenes/data-management/properties/PropertyDefinitionEditModal'

import { RenameViewModal } from 'products/data_warehouse/frontend/shared/components/RenameViewModal'

import { dataWarehouseViewsLogic } from '../../saved_queries/dataWarehouseViewsLogic'
import { queryDatabaseLogic } from './queryDatabaseLogic'

/** The dialogs that schema item actions open. Every schema tree mounts this next to itself. */
export function SchemaItemDialogs(): JSX.Element {
    const { editingPropertyDefinition, renameView } = useValues(queryDatabaseLogic)
    const {
        closePropertyDefinitionEditor,
        updatePropertyDefinition,
        closeRenameView,
        setRenameViewName,
        submitRenameView,
    } = useActions(queryDatabaseLogic)
    const { dataWarehouseSavedQueryDownstreamReferences } = useValues(dataWarehouseViewsLogic)

    return (
        <>
            {editingPropertyDefinition ? (
                <PropertyDefinitionEditModal
                    propertyDefinition={editingPropertyDefinition}
                    onClose={closePropertyDefinitionEditor}
                    onSave={updatePropertyDefinition}
                />
            ) : null}
            {renameView ? (
                <RenameViewModal
                    key={renameView.id}
                    viewName={renameView.originalName}
                    name={renameView.name}
                    nameError={renameView.nameError}
                    submitError={renameView.submitError}
                    isSaving={renameView.isSaving}
                    references={dataWarehouseSavedQueryDownstreamReferences[renameView.id]?.references ?? []}
                    referencesLoading={dataWarehouseSavedQueryDownstreamReferences[renameView.id]?.loading ?? true}
                    referencesError={dataWarehouseSavedQueryDownstreamReferences[renameView.id]?.error ?? false}
                    plan={renameView.plan}
                    onNameChange={setRenameViewName}
                    onClose={closeRenameView}
                    onSubmit={submitRenameView}
                />
            ) : null}
        </>
    )
}
