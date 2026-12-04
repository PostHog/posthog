//! Django invokes this helper when serving desktop custom views.
use chrono::DateTime;
use hogs_topic::TopicState;
use serde::Deserialize;
use serde_json::{Value, json};
use std::io;

fn view_request(request: &Value) -> Result<Value, Box<dyn std::error::Error>> {
    let operation = request["operation"]
        .as_str()
        .ok_or("missing view operation")?;
    let state = &request["state"];
    let envelope = &request["envelope"];
    match operation {
        "view" => {
            let mut view = Option::<hogs_views::View>::deserialize(state)?;
            hogs_views::ViewEnvelope::deserialize(envelope)?.apply(&mut view)?;
            Ok(serde_json::to_value(view)?)
        }
        "publish-view" => {
            let mut view = hogs_views::View::deserialize(state)?;
            let source = String::deserialize(&envelope["source"])?;
            if source.len() > 512 * 1024 {
                return Err("Source exceeds 512 KiB.".into());
            }
            hogs_script::script::validate(&source, &json!({}))?;
            let expected = u64::deserialize(&envelope["expected"])?;
            let now = DateTime::deserialize(&request["now"])?;
            view.publish(expected, source, now)?;
            Ok(serde_json::to_value(view)?)
        }
        "topic-rows" => {
            let topic = TopicState::deserialize(state)?;
            let tool = envelope["tool"].as_str().ok_or("missing tool")?;
            Ok(json!({"rows": hogs_views::topic_rows(&topic, tool)?}))
        }
        _ => Err(format!("unknown view operation {operation}").into()),
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let request: Value = serde_json::from_reader(io::stdin().lock())?;
    let response = match view_request(&request) {
        Ok(state) => json!({"state": state}),
        Err(error) => json!({"error": error.to_string()}),
    };
    serde_json::to_writer(io::stdout().lock(), &response)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOW: &str = "2026-12-01T10:00:00Z";
    const SOURCE: &str = "view({render:()=>Page({},Text('Activation'))})";

    fn create_view() -> Value {
        view_request(&json!({
            "operation": "view",
            "state": null,
            "envelope": {
                "id": "00000000-0000-0000-0000-000000000001",
                "view": "00000000-0000-0000-0000-000000000002",
                "at": NOW,
                "command": {"kind": "create", "prompt": "Show activation"}
            }
        }))
        .unwrap()
    }

    fn publish(
        state: &Value,
        source: &str,
        expected: u64,
    ) -> Result<Value, Box<dyn std::error::Error>> {
        view_request(&json!({
            "operation": "publish-view",
            "state": state,
            "envelope": {"expected": expected, "source": source},
            "now": NOW,
        }))
    }

    #[test]
    fn rejects_non_view_operations() {
        for operation in ["topic", "file", "board", "import-topic", "import-view"] {
            let error = view_request(&json!({ "operation": operation })).unwrap_err();
            assert_eq!(
                error.to_string(),
                format!("unknown view operation {operation}")
            );
        }
    }

    #[test]
    fn validates_scripts_and_publishes_only_the_current_generation() {
        let view = create_view();
        assert!(publish(&view, "view({", 0).is_err());
        assert_eq!(
            publish(&view, &"a".repeat(512 * 1024 + 1), 0)
                .unwrap_err()
                .to_string(),
            "Source exceeds 512 KiB."
        );
        let published = publish(&view, SOURCE, 0).unwrap();
        assert_eq!(published["revisions"][0]["source"], SOURCE);
        assert!(publish(&published, SOURCE, 0).is_err());
    }
}
