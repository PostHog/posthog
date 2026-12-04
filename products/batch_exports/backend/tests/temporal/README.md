# Testing batch exports

This module contains unit tests covering activities, workflows, and helper functions that power batch exports. Tests are divided by destination, and some destinations require setup steps to enable tests.

## Testing BigQuery batch exports

BigQuery batch exports can be tested against a real BigQuery instance, but doing so requires additional setup. BigQuery currently supports multiple authentication mechanisms:

1. Authenticating directly with a JSON key file
2. Using an integration populated with a JSON key file
3. Using an integration without any keys to impersonate the account using our own credentials

All tests still require a JSON key file for setup so, regardless of which authentication method is being tested, all these tests are skipped unless an environment variable pointing to a BigQuery credentials file (`GOOGLE_APPLICATION_CREDENTIALS=/path/to/my/project-credentials.json`) is set.

Additionally, any tests that are specific to the 3rd authentication method in the list (impersonation) require AWS credentials to be available to `boto3`, and the following settings to be configured:

- `BATCH_EXPORT_BIGQUERY_SERVICE_ACCOUNT`
- `BATCH_EXPORT_BIGQUERY_STS_AUDIENCE_FIELD`

For PostHog employees, development values for these settings are available in the PostHog password manager.

> [!WARNING]
> Since BigQuery batch export tests require additional setup, we skip them by default and will not be ran by automated CI pipelines. Please ensure these tests pass when making changes that affect BigQuery batch exports.

When starting from scratch, to enable testing for BigQuery batch exports, we require:

1. A BigQuery project
2. A Google Cloud service account with BigQuery access in said project. See the [BigQuery batch export documentation](https://posthog.com/docs/cdp/batch-exports/bigquery#setting-up-bigquery-access) on detailed steps to setup a service account.
3. A [JSON key file](https://cloud.google.com/iam/docs/keys-create-delete#creating) for the service account, saved to a local file.
4. If testing impersonation:
   - Another Google Cloud service account that can be used to impersonate the service account from the previous step is required.
   - A workload identity federation provider and pool setup to grant access to this other service account.

For PostHog employees, all of this is already setup for you. You can obtain a JSON key file, and the necessary values for the settings detailed above from the PostHog password manager.

Tests for BigQuery batch exports can be then run from the root of the `posthog` repo:

```bash
DEBUG=1 GOOGLE_APPLICATION_CREDENTIALS=/path/to/my/project-credentials.json pytest products/batch_exports/backend/tests/temporal/destinations/test_bigquery_batch_export_workflow.py
```

## Testing Redshift batch exports

Redshift batch exports can be tested against a real Redshift (or Redshift Serverless) instance, with additional setup steps required. Moreover, testing the 'COPY' version of the Redshift batch export additionally requires access to an S3 bucket in the same region as the Redshift instance.

Due to these additional requirements, all or some of these tests are skipped unless Redshift credentials and S3 credentials are specified in the environment.

> [!WARNING]
> Since Redshift batch export tests require additional setup, we skip them by default and will not be ran by automated CI pipelines. Please ensure these tests pass when making changes that affect Redshift batch exports.

To enable testing for Redshift batch exports, we require:

1. A Redshift (or Redshift Serverless) instance.
2. Network access to this instance (via a VPN connection or jumphost, making a Redshift instance publicly available has serious security implications).
3. User credentials (user requires `CREATEDB` permissions for testing but **not** superuser access).
4. (Optional: For 'COPY' tests): An S3 bucket and credentials to access it.

For PostHog employees, check the password manager as a set of development credentials should already be available. You will also need to use the `dev` exit node in Tailscale and be added to the `group:engineering` group in the tailnet policy. With these credentials, and Tailscale setup, we can run the tests from the root of the `posthog` repo with:

```bash
DEBUG=1 REDSHIFT_HOST=workgroup.111222333.region.redshift-serverless.amazonaws.com REDSHIFT_USER=test_user REDSHIFT_PASSWORD=test_password pytest products/batch_exports/backend/tests/temporal/destinations/redshift
```

Replace the `REDSHIFT_*` environment variables with the values obtained from the setup steps.

To additionally also run 'COPY' tests (available in the `test_copy_activity.py` module), make sure AWS credentials are available in the environment (or pass them along), and set the `S3_TEST_BUCKET` environment variable to the name of the test bucket:

```bash
DEBUG=1 AWS_ACCESS_KEY_ID="AAAA" AWS_SECRET_ACCESS_KEY="BBBB" AWS_REGION="region" S3_TEST_BUCKET="my-test-bucket" REDSHIFT_HOST=workgroup.111222333.region.redshift-serverless.amazonaws.com REDSHIFT_USER=test_user REDSHIFT_PASSWORD=test_password pytest products/batch_exports/backend/tests/temporal/destinations/redshift
```

## Testing S3 batch exports

S3 batch exports are tested against a local object storage (SeaweedFS) bucket available in the local development stack. However there are also unit tests that specifically target an S3 bucket (like `test_s3_export_workflow_with_s3_bucket`), tests that target a Google Cloud Storage (GCS) bucket, and tests that run against a playground AWS account.

If no environment variables are defined and no AWS credentials are present, then just the tests targeting local object storage will be run (the tests targeting S3/GCS will be skipped).

### Using an S3 bucket

Additional setup is required to run the tests against an S3 bucket:

1. Ensure you are logged in to an AWS account.
2. Create or choose an existing S3 bucket from that AWS account to use as the test bucket.
3. Create or choose an existing KMS key id from that AWS account to use in tests.
4. Make sure the role/user you are logged in as has permissions to use the bucket and KMS key.

> [!NOTE]
> For PostHog employees, your password manager contains a set of credentials for S3 batch exports development testing. You may populate your development environment with these credentials and use the provided test bucket and KMS key.

With these setup steps done, we can run the S3-specific tests from the root of the `posthog` repo with:

```bash
DEBUG=1 S3_TEST_KMS_KEY_ID='1111111-2222-3333-4444-55555555555' S3_TEST_BUCKET='your-test-bucket' AWS_ACCESS_KEY_ID="AAAA" AWS_SECRET_ACCESS_KEY="BBBB" pytest products/batch_exports/backend/tests/temporal/destinations/s3/test_workflow_with_s3_bucket.py
```

Replace the environment variables with the values obtained from the setup steps.

### Using a GCS bucket

Additional setup is required to run the tests against a GCS bucket:

1. Ensure you are logged in to a Google Cloud account.
2. Create or choose an existing GCS bucket from that account to use as the test bucket.
3. Create or choose an existing service principal or user.
4. Make sure this service principal or user has permissions to use the bucket.
5. Generate HMAC keys (AWS compatible access keys). This can be done by going to `Cloud Storage -> Settings -> Interoperability`

> [!NOTE]
> For PostHog employees, your password manager contains a set of credentials for GCS batch exports development testing. You may populate your development environment with these credentials and use the provided test bucket.

With these setup steps done, we can run the GCS-specific tests from the root of the `posthog` repo with:

```bash
DEBUG=1 GCS_TEST_BUCKET='your-test-bucket' AWS_ACCESS_KEY_ID="AAAA" AWS_SECRET_ACCESS_KEY="BBBB" pytest products/batch_exports/backend/tests/temporal/destinations/s3/test_workflow_with_gcs_bucket.py
```

Replace the environment variables with the values obtained from the setup steps.

### Using an AWS playground account

Tests in `test_activity_with_role_assumption` require an AWS playground account to run. The good news is that once we are logged in to the AWS playground account, no additional setup is required. The test suite is configured to setup every AWS resource required.

Any AWS account can be a playground account, but the account used must allow chained role assumption (or rather, not block it).

> [!NOTE]
> For PostHog employees, an AWS playground account is available for you.

After acquiring an AWS account, simply log in to it and run the tests like normal. No special environment variables are required. Tests clean-up after themselves once done.

## Testing Snowflake batch exports

Snowflake batch exports are tested against a real Snowflake instance, with additional setup steps required. Due to this requirement, these tests are skipped unless Snowflake credentials are specified in the environment.

> [!NOTE]
> The `Warehouse destinations CI` workflow (`.github/workflows/ci-warehouse-destinations.yml`) runs these tests against a CI Snowflake account on pull requests that change the Snowflake destination and on manual dispatch.
> The check is not required, so still run the tests yourself when you change Snowflake batch exports.
> It sets `POSTHOG_VENDOR_CREDENTIAL_TESTS=snowflake`, which keeps the tests marked `requires_vendor_credentials(vendor="snowflake")` and fails them, not skips them, when the credentials are missing.

To enable testing for Snowflake batch exports, we require:

1. A Snowflake account.
2. A Snowflake user and role with the necessary permissions to create and manage tables in the database.
3. A Snowflake warehouse (compute resource) that the user has access to.

For PostHog employees, check the password manager as a set of development credentials should already be available. You can either use these or ask someone to create a new user for you.

We currently support 2 types of authentication for Snowflake batch exports:

### Password authentication

For password authentication, you can run the tests from the root of the `posthog` repo with:

```bash
DEBUG=1 SNOWFLAKE_WAREHOUSE='your-warehouse' SNOWFLAKE_USERNAME='your-username' SNOWFLAKE_PASSWORD='your-password' SNOWFLAKE_ACCOUNT='your-account' SNOWFLAKE_ROLE='your-role' pytest products/batch_exports/backend/tests/temporal/destinations/snowflake
```

Replace the `SNOWFLAKE_*` environment variables with the values obtained from the setup steps.

### Key pair authentication

For key pair authentication, you will first need to generate a key pair. You can find instructions on how to do this in the [Snowflake documentation](https://docs.snowflake.com/en/user-guide/key-pair-auth#configuring-key-pair-authentication)

Once you have generated the key pair, you can run the tests from the root of the `posthog` repo with:

```bash
DEBUG=1 SNOWFLAKE_WAREHOUSE='your-warehouse' SNOWFLAKE_USERNAME='your-username' SNOWFLAKE_PRIVATE_KEY='your-private-key' SNOWFLAKE_PRIVATE_KEY_PASSPHRASE='your-passphrase' SNOWFLAKE_ACCOUNT='your-account' SNOWFLAKE_ROLE='your-role' pytest products/batch_exports/backend/tests/temporal/destinations/snowflake
```

Replace the `SNOWFLAKE_*` environment variables with the values obtained from the setup steps.

### Snowflake CI setup

The CI job uses a GitHub OIDC token to sign in as a Snowflake bootstrap user.
Snowflake grants the bootstrap user access to two procedures in the CI account.
Those procedures create and drop a separate service user for each run attempt.
The runner keeps the private key in its temporary directory and passes it to pytest.
The test step removes the OIDC request credentials from its environment before it starts pytest.
GitHub grants OIDC permission to the whole job, including other code that runs in that job.

#### GitHub environment and claims

Create the `warehouse-destinations-snowflake-ci` GitHub environment and add these variables.

| Variable                                               | Value                                                                                   |
| ------------------------------------------------------ | --------------------------------------------------------------------------------------- |
| `WAREHOUSE_DESTINATIONS_SNOWFLAKE_ACCOUNT`             | The existing CI account identifier for the Python connector, for example `org-account`. |
| `WAREHOUSE_DESTINATIONS_SNOWFLAKE_WAREHOUSE`           | `WAREHOUSE_DESTINATIONS_CI_WH`.                                                         |
| `WAREHOUSE_DESTINATIONS_SNOWFLAKE_OIDC_PR_SUBJECT`     | The exact `sub` from an eligible pull request job.                                      |
| `WAREHOUSE_DESTINATIONS_SNOWFLAKE_OIDC_MANUAL_SUBJECT` | The exact `sub` from the manual job.                                                    |

Set the account and warehouse variables first.
Run the workflow for each event with its subject variable unset to read the claims.
For the manual probe, select the branch with these changes in the workflow dispatch menu.
The mint step adds a `GitHub OIDC claims` notice to the check annotations.
The notice shows the subject and confirms that the audience matches, without showing the account URL.
The mint step stops before connecting to Snowflake when the subject is unset.
Use the reported subjects to set the variables and configure Snowflake.
Keep the repository OIDC subject template in place because existing AWS roles depend on it.
[GitHub OIDC reference](https://docs.github.com/en/actions/reference/security/oidc)

Snowflake checks the GitHub issuer, the exact subject, the audience, and the token signature and lifetime.
With GitHub's default subject format, both events use the repository and environment in `sub`.
Other workflows in the repository that can use this environment and request OIDC tokens can use a shared subject.
The account-specific audience limits token reuse across Snowflake accounts.
It does not restrict which workflow can request a token.
The helper checks the workflow path, event, repository, and environment as diagnostics.
Snowflake enforces those details only when they are part of the configured subject.
Have Team Security review the observed subjects and the GitHub environment's deployment rules before enabling the identity.
[Snowflake workload identity federation](https://docs.snowflake.com/en/user-guide/workload-identity-federation)

#### Snowflake administrator setup

Run the [admin SQL](../../../../../.github/scripts/warehouse_destinations_snowflake_admin.sql) in the dedicated CI account.
It transfers ownership of `WAREHOUSE_DESTINATIONS_CI_ROLE` to the procedure owner and copies existing grants.
Ownership lets the procedure grant this role without the global `MANAGE GRANTS` privilege.
The bootstrap role has procedure access and usage on the existing capped warehouse.
Keep the existing warehouse and its resource monitor.
[Snowflake role-grant privileges](https://docs.snowflake.com/en/sql-reference/sql/grant-role)

Create the bootstrap identity after you confirm the claims.
Replace the subject placeholders with the values from the GitHub notices.
The audience has the form `https://<lowercase-account-identifier>.snowflakecomputing.com`.

```sql
USE ROLE ACCOUNTADMIN;
CREATE USER WAREHOUSE_DESTINATIONS_CI_BOOTSTRAP
    TYPE = SERVICE
    DEFAULT_ROLE = 'WAREHOUSE_DESTINATIONS_CI_BOOTSTRAP_ROLE'
    DEFAULT_SECONDARY_ROLES = ()
    WORKLOAD_IDENTITY = (
        TYPE = OIDC
        ISSUER = 'https://token.actions.githubusercontent.com'
        SUBJECT = '<observed PR subject>'
        OIDC_AUDIENCE_LIST = ('<observed account-specific audience>')
    );
GRANT ROLE WAREHOUSE_DESTINATIONS_CI_BOOTSTRAP_ROLE TO USER WAREHOUSE_DESTINATIONS_CI_BOOTSTRAP;
```

If the manual job uses a different subject, register it on the same user.

```sql
ALTER USER WAREHOUSE_DESTINATIONS_CI_BOOTSTRAP ADD WORKLOAD IDENTITY MANUAL
    TYPE = OIDC
    ISSUER = 'https://token.actions.githubusercontent.com'
    SUBJECT = '<observed manual subject>'
    OIDC_AUDIENCE_LIST = ('<observed account-specific audience>');
```

The workflow uses the pinned Python connector's `WORKLOAD_IDENTITY` authenticator with provider `OIDC`.
[Snowflake custom OIDC provider setup](https://docs.snowflake.com/en/user-guide/workload-identity-federation#authenticate-using-a-custom-openid-connect-oidc-provider)

#### Validate expiry and cutover

Snowflake sets `DAYS_TO_EXPIRY = 1` when it creates the run user.
The mint procedure checks the expiry timestamp before it grants the test role.
The test role grant also expires after one hour.
Both limits apply when a run stops before cleanup.
Manual runs sweep expired run users and test objects left by earlier runs.
[Snowflake user expiry](https://docs.snowflake.com/en/sql-reference/sql/create-user)

Before cutover, validate idle expiry in the CI account with an admin-controlled key.

1. On a secure workstation, generate an RSA key and select a fresh name of the form
   `WAREHOUSE_DESTINATIONS_CI_RUN_0_1_<32 uppercase hex digits>`.
   As `ACCOUNTADMIN`, select the capped CI warehouse and call `MINT_RUN_USER`.
   Pass the name, the base64-encoded DER public key, and the lowercase SHA-256 hex digest of a random cleanup token.
2. Use the private key to open a fresh connector session with `authenticator="SNOWFLAKE_JWT"` and `role="PUBLIC"`.
   Confirm that the connection works and close it.
   Using `PUBLIC` isolates the login test from the timed grant on the CI role.
3. Leave the user and key in place to simulate a canceled runner.
   As the procedure owner, use `SHOW USERS` to record the user's `expires_at_time`.
   After that time, confirm the user still exists and retry a fresh login with the same key.
   Check the Snowflake login history to confirm the expiry caused the rejection.
4. Drop the probe user and delete its local key after the check.
   Keep the key on the workstation throughout the probe.

Verify a successful same-repository PR run and a successful manual dispatch from `master` after merge.
Check that both runs clean up their run user and that the manual sweep preserves live users and unrelated objects.
Keep the six existing `WAREHOUSE_DESTINATIONS_SNOWFLAKE_*` organization secrets and the old key until these checks pass.
The repository owner handles secret deletion and key retirement after cutover.

## Testing Azure Blob Storage batch exports

Azure Blob Storage batch exports are tested against the [Azurite](https://learn.microsoft.com/en-us/azure/storage/common/storage-use-azurite) emulator available in the local development stack. This allows running tests without requiring real Azure credentials.

### Using the Azurite emulator (default)

The Azurite emulator provides Azure Storage API compatibility locally. To run the tests:

1. Ensure the development Docker stack is running (includes Azurite):

   ```bash
   docker compose -f docker-compose.dev.yml --profile batch-exports up -d
   ```

2. Run the tests from the root of the `posthog` repo:

   ```bash
   DEBUG=1 pytest products/batch_exports/backend/tests/temporal/destinations/azure_blob/ -v
   ```

### Using a real Azure Storage account

To run tests against a real Azure Storage account (for E2E validation):

1. Create an Azure Storage account
2. Create a container for testing
3. Generate a connection string with access to the container

> [!NOTE]
> For PostHog employees, check the password manager for Azure Storage development credentials.

With these setup steps done, we can run the Azure-specific tests from the root of the `posthog` repo with:

```bash
DEBUG=1 AZURE_STORAGE_CONNECTION_STRING='DefaultEndpointsProtocol=https;AccountName=<ACCOUNT_NAME>;AccountKey=<ACCOUNT_KEY>;EndpointSuffix=core.windows.net' \
    AZURE_TEST_CONTAINER='<CONTAINER_NAME>' \
    pytest products/batch_exports/backend/tests/temporal/destinations/azure_blob/test_workflow_with_azure_account.py -v
```

## Testing File Download batch exports

File download batch exports are tested against a real AWS account. A real account is required as the batch export is essentially a wrapper around an S3 batch export, and we already have tests for S3 batch exports to ensure they work with and without an AWS account. The only parts that are left outside of the S3 batch export interact with AWS directly: Generating temporary credentials and checking S3 bucket status.

PostHog has AWS playground accounts that we can leverage for our tests:

1. Obtain an AWS playground account by following [this runbook](https://runbooks.posthog.com/aws/aws-playground)
2. Configure your environment with the AWS playground's admin credentials. I recommend setting up SSO in your `~/.aws/config` so that credentials are automatically refreshed, logging in with SSO using `aws sso login --profile {profile_name}`, and then setting `AWS_PROFILE={profile_name}` in your environment before running the tests. Here is an example on how to configure this using `playground` as the `{profile_name}`), replace the variables with the details in the playground login page:

   ```ini
   [sso-session sso-playground]
   sso_start_url = {SSO URL from playground account}
   sso_region = {SSO region from playground account}
   sso_registration_scopes = sso:account:access

   [profile playground]
   sso_session = sso-playground
   sso_account_id = {Playground account ID}
   sso_role_name = {PostHog Admin role}
   region = us-east-1
   ```

3. Verify you did everything correctly by calling `aws sts get-caller-identity --profile {profile_name}`
4. Run the tests:

   ```bash
   AWS_PROFILE={profile_name} DEBUG=1 pytest products/batch_exports/backend/tests/temporal/destinations/file_download/ -v
   ```

The tests fixtures will setup the necessary role and bucket for the tests to run, and also clean it up after the test is done.
