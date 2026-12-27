from products.warehouse_sources.backend.connector_gateway.contract.envelope import ContractModel


class ActionArgs(ContractModel):
    """The base of each action's args model. The action table names the model of each action."""


class ActionResult(ContractModel):
    """The base of each action's result model. The action table names the model of each action."""


class NoArgs(ActionArgs):
    pass


class NoResult(ActionResult):
    pass
