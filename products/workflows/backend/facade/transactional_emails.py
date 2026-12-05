"""Transactional emails: a message template made sendable over the API, backed by a one-step workflow."""

from products.workflows.backend.facade.contracts import (
    CodeEmailWorkflow,
    SendingDomainSetup,
    TransactionalEmailContent,
    TransactionalEmailContentInvalid,
    TransactionalEmailSenderRequired,
    TransactionalEmailSenderUnavailable,
    WorkflowNotFound,
)
from products.workflows.backend.services.transactional_email_workflows import (
    code_send_sandbox_sender_available,
    code_send_sender_id,
    create_code_email_workflow,
    create_transactional_email_workflow,
    get_code_email_workflows,
    resolve_transactional_email_sender,
    sending_domain_setup,
    transactional_test_sender_available,
    transactional_workflows_on_test_sender,
    update_code_email_labels,
    update_transactional_email_workflow,
)

__all__ = [
    "CodeEmailWorkflow",
    "SendingDomainSetup",
    "TransactionalEmailContent",
    "TransactionalEmailContentInvalid",
    "TransactionalEmailSenderRequired",
    "TransactionalEmailSenderUnavailable",
    "WorkflowNotFound",
    "code_send_sandbox_sender_available",
    "code_send_sender_id",
    "create_code_email_workflow",
    "create_transactional_email_workflow",
    "get_code_email_workflows",
    "resolve_transactional_email_sender",
    "sending_domain_setup",
    "transactional_test_sender_available",
    "transactional_workflows_on_test_sender",
    "update_code_email_labels",
    "update_transactional_email_workflow",
]
