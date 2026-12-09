from pydantic import BaseModel


class PartitionManagementInput(BaseModel):
    pass


class ManagePartitionsActivityInput(BaseModel):
    # An earlier attempt leaves the Slack alert to a later attempt, which can still succeed.
    alert_on_failure: bool = True
