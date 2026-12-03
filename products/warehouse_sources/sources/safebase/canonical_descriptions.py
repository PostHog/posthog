from products.warehouse_sources.sources.sdk import CanonicalDescriptions

CANONICAL_DESCRIPTIONS: CanonicalDescriptions = {
    "access_requests": {
        "description": "A request from a visitor to get access to the private content of your SafeBase Trust Center.",
        "docs_url": "https://docs.safebase.io/reference/getrequests-1",
        "columns": {
            "id": "The unique identifier of the access request.",
            "firstName": "First name of the person who requested access.",
            "lastName": "Last name of the person who requested access.",
            "email": "Email address of the person who requested access.",
            "companyName": "Company name that the person entered on the request.",
            "status": "Review status of the request: Pending, Approved or Declined.",
            "createdAt": "When the request was made.",
        },
    },
    "accounts": {
        "description": "A company account that has access to your SafeBase Trust Center, with its members and NDA state.",
        "docs_url": "https://docs.safebase.io/reference/getaccounts",
        "columns": {
            "id": "The unique identifier of the account.",
            "name": "Name of the account.",
            "description": "Description of the account.",
            "domains": "Domains associated with the account.",
            "sfdcAccountId": "The Salesforce account ID associated with the account.",
            "reviewStatus": "Where the account is in the review process.",
            "accessExpiresAt": "When the account's access to the Trust Center expires.",
            "ndaProvider": "The provider used for the account's NDA.",
            "createdAt": "When the account was created.",
            "numMembers": "Number of members in the account.",
            "isNdaDone": "Whether the account has agreed to the NDA.",
            "lastSeen": "The last time a member of the account interacted with the Trust Center.",
        },
    },
}
