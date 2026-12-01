import re

from products.warehouse_sources.sources.sdk import IncrementalField

S3_NAMESPACE = "{http://s3.amazonaws.com/doc/2006-03-01/}"
S3_SIGNING_NAME = "s3"

LIST_PAGE_SIZE = 1000
# Bytes per read when streaming a data file to disk.
DOWNLOAD_CHUNK_BYTES = 8 * 1024 * 1024
# Rows per batch handed to the pipeline, matching its own batcher.
ROWS_PER_BATCH = 5000

# Data Exports names each partition directory `BILLING_PERIOD=YYYY-MM`. A CUR 2.0 export writes the
# name in upper case and a FOCUS export can write it in lower case, so the match ignores case and the
# directory name found under data/ is reused for the metadata/ path.
BILLING_PERIOD_DIRECTORY = re.compile(r"(BILLING_PERIOD=(\d{4})-(\d{2}))/?$", re.IGNORECASE)
# A carbon emissions export partitions by methodology, then by month: `model_version=v3.0.0/usage_period=2025-01`.
MODEL_VERSION_DIRECTORY = re.compile(r"(model_version=([^/]+))/?$", re.IGNORECASE)
USAGE_PERIOD_DIRECTORY = re.compile(r"(usage_period=(\d{4})-(\d{2}))/?$", re.IGNORECASE)
# A cost optimization recommendations export writes one full snapshot per day: `date=2025-01-31`.
EXPORT_DATE_DIRECTORY = re.compile(r"(date=(\d{4})-(\d{2})-(\d{2}))/?$", re.IGNORECASE)
BILLING_PERIOD_INPUT = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
DATA_FILE_SUFFIXES = (".parquet", ".csv.gz")
BUCKET_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
DECIMAL_TYPE = re.compile(r"^decimal\((\d+),\s*(\d+)\)$")

COST_AND_USAGE = "cost_and_usage"
CARBON_EMISSIONS = "carbon_emissions"
COST_OPTIMIZATION_RECOMMENDATIONS = "cost_optimization_recommendations"

ENDPOINTS = (COST_AND_USAGE, CARBON_EMISSIONS, COST_OPTIMIZATION_RECOMMENDATIONS)

# Each table is a separate Data Exports export, so the two below sync only once their export is named.
SHOULD_SYNC_DEFAULT = {CARBON_EMISSIONS: False, COST_OPTIMIZATION_RECOMMENDATIONS: False}

# AWS restates whole billing periods, and the line item id is not stable between deliveries, so
# there is no key to merge on. The table is rebuilt from the latest delivery of each period.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {}

ENDPOINT_DESCRIPTIONS: dict[str, str] = {
    COST_AND_USAGE: "Every line item of the export, from the latest delivery of each billing period in range.",
    CARBON_EMISSIONS: "Estimated carbon emissions by account, region and service for each month, from the carbon emissions export.",
    COST_OPTIMIZATION_RECOMMENDATIONS: "The current Cost Optimization Hub recommendations, from the latest daily snapshot of the recommendations export.",
}


# The IAM actions this source calls. A role session can use only these.
# kms:Decrypt reads reports encrypted with a customer managed key.
AWS_SESSION_ACTIONS = (
    "kms:Decrypt",
    "s3:GetObject",
    "s3:ListBucket",
)
