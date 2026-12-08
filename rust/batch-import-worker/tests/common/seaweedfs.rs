use std::sync::Arc;
use std::time::Duration;

use object_store::aws::AmazonS3Builder;
use object_store::path::Path;
use object_store::{Error, ObjectStore, ObjectStoreExt};

pub const ENDPOINT: &str = "http://localhost:19000";
pub const BUCKET: &str = "posthog";
pub const REGION: &str = "us-east-1";
pub const ACCESS_KEY_ID: &str = "object_storage_root_user";
pub const SECRET_ACCESS_KEY: &str = "object_storage_root_password";

pub async fn connect() -> Option<Arc<dyn ObjectStore>> {
    let store = Arc::new(
        AmazonS3Builder::new()
            .with_bucket_name(BUCKET)
            .with_endpoint(ENDPOINT)
            .with_region(REGION)
            .with_allow_http(true)
            .with_virtual_hosted_style_request(false)
            .with_access_key_id(ACCESS_KEY_ID)
            .with_secret_access_key(SECRET_ACCESS_KEY)
            .build()
            .expect("failed to build SeaweedFS object_store"),
    );

    let probe = Path::from("__reachability_probe__");
    match tokio::time::timeout(Duration::from_secs(3), store.head(&probe)).await {
        Ok(Ok(_)) | Ok(Err(Error::NotFound { .. })) => Some(store),
        Ok(Err(err @ (Error::PermissionDenied { .. } | Error::Unauthenticated { .. }))) => {
            panic!("SeaweedFS at {ENDPOINT} rejected the dev keys: {err}");
        }
        _ if std::env::var("CI").is_ok() => {
            panic!("SeaweedFS unreachable at {ENDPOINT} in CI — the dev stack must be up");
        }
        _ => {
            eprintln!("SeaweedFS unreachable at {ENDPOINT}, skipping test");
            None
        }
    }
}
