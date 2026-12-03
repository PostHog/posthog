from enum import StrEnum


class CredentialsCaller(StrEnum):
    """The product asking for a credential.

    Passed explicitly at every call site rather than read from a setting, so the code
    says which product wanted the credential instead of the pod it happened to run in.
    One pod hosts many products, and "Django read this" is not a useful answer during an
    incident.

    This is attribution, not authorization. The service does not trust it: Django holds
    one signing key and hosts every product below, so a compromised Django pod could name
    any of them. What bounds a request is the deployment's signing key, which decides
    whether the token verifies at all, and the `keys` claim inside it, which is the whole
    of the request scope. There is no per-deployment allowlist.

    The service keeps no list of these names. It writes the claim to its audit log and
    nowhere else, so adding a member here needs no change on the service side.
    """

    WAREHOUSE_SOURCES = "warehouse-sources"
    # Batch exports use platform credentials to authenticate with export destinations.
    BATCH_EXPORTS = "batch-exports"
    CDP = "cdp"
    MESSAGING = "messaging"
    TASKS = "tasks"
    WEB_ANALYTICS = "web-analytics"
    STAMPHOG = "stamphog"
    CONVERSATIONS = "conversations"
    SKILLS = "skills"
    # Shared integration plumbing (OAuth connect, token refresh, account listing) that runs on
    # behalf of many products. The call sites cannot tell which product asked, so they say so.
    INTEGRATIONS = "integrations"
    # Sampled reads that compare the Django rows with the service rows, off the user path.
    INTEGRATIONS_SHADOW = "integrations-shadow"
