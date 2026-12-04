//! Stateless adapter for the same transitions used by the offline desktop replica.
use chrono::{DateTime, Utc};
use hogs_topic::{Envelope, TopicState};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{fmt::Display, io};

#[derive(Deserialize)]
struct TopicRequest {
    envelope: Envelope,
    state: Option<TopicState>,
    now: DateTime<Utc>,
}

fn state_response(state: Result<impl Serialize, impl Display>) -> Value {
    match state {
        Ok(state) => json!({"state": state}),
        Err(error) => json!({"error": error.to_string()}),
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let request: Value = serde_json::from_reader(io::stdin().lock())?;
    let state = &request["state"];
    let envelope = &request["envelope"];
    let response = if request["operation"] == "file" {
        let mut state = TopicState::deserialize(state)?;
        let now = DateTime::deserialize(&request["now"])?;
        let path = String::deserialize(&envelope["path"])?;
        let current = u64::deserialize(&envelope["current"])?;
        state.deleted_files.remove(&path);
        state.refresh_file_reviews(&path, current, now);
        if let Some(candidate) = envelope["candidate"].as_u64() {
            let thread = hogs_topic::ThreadId::deserialize(&envelope["id"])?;
            let msg = hogs_topic::Message {
                id: thread.0.into(),
                author: "File sync".into(),
                text: format!("Conflicting revisions {current} and {candidate} of {path}"),
                at: now,
                producer: hogs_topic::Producer::System,
                origin: None,
                external_id: None,
            };
            state.receive(msg, format!("file-review/{candidate}/{path}"), thread, now)?;
            state.sort(
                thread,
                hogs_topic::Decision::Ask {
                    summary: format!("Choose the current revision of {path}"),
                    reason: "Both revisions are saved.".into(),
                    suggestions: [false, true]
                        .into_iter()
                        .map(|use_candidate| hogs_topic::Suggestion::ChooseFileRevision {
                            path: path.clone(),
                            current,
                            candidate,
                            use_candidate,
                        })
                        .collect(),
                },
                now,
            )?;
        }
        json!({"state": state})
    } else if request["operation"] == "board" {
        let mut state = TopicState::deserialize(state)?;
        let id = hogs_topic::TaskId::deserialize(&envelope["id"])?;
        let now = DateTime::deserialize(&request["now"])?;
        let text = envelope["text"].as_str().unwrap_or_default().to_owned();
        let result = match envelope["stage"].as_str() {
            Some("start")
                if state
                    .tasks
                    .iter()
                    .any(|t| t.id == id && t.column == hogs_topic::Column::Todo) =>
            {
                state.start(id, text, now)
            }
            Some("start") => state.progress(id, text, now),
            Some("done") => state.complete(id, text, now),
            Some("question") => state.ask_user(id, text, now),
            _ => state.work_needs_attention(id, text, now),
        };
        state_response(result.map(|_| state))
    } else if request["operation"] == "publish-view" {
        let mut view = hogs_views::View::deserialize(state)?;
        let source = String::deserialize(&envelope["source"])?;
        if source.len() > 512 * 1024 {
            json!({"error":"Source exceeds 512 KiB."})
        } else if let Err(error) = hogs_script::script::validate(&source, &json!({})) {
            json!({"error":error})
        } else {
            let expected = u64::deserialize(&envelope["expected"])?;
            let now = DateTime::deserialize(&request["now"])?;
            state_response(view.publish(expected, source, now).map(|()| view))
        }
    } else if request["operation"] == "topic-rows" {
        let state = TopicState::deserialize(state)?;
        let tool = envelope["tool"].as_str().ok_or("missing tool")?;
        json!({"state":{"rows":hogs_views::topic_rows(&state,tool)?}})
    } else if request["operation"] == "import-topic" {
        json!({"state": TopicState::deserialize(state)?})
    } else if request["operation"] == "import-view" {
        json!({"state": hogs_views::View::deserialize(state)?})
    } else if request["operation"] == "view" {
        let mut state = Option::<hogs_views::View>::deserialize(state)?;
        match hogs_views::ViewEnvelope::deserialize(envelope) {
            Ok(envelope) => state_response(envelope.apply(&mut state).map(|()| state)),
            Err(err) => json!({"error": err.to_string()}),
        }
    } else {
        match serde_json::from_value::<TopicRequest>(request) {
            Ok(req) => {
                let result = match req.state {
                    Some(mut state) => state.apply_at(&req.envelope, req.now).map(|_| state),
                    None => req.envelope.create_at(req.now).map(|(state, _)| state),
                };
                state_response(result)
            }
            Err(err) => json!({"error": err.to_string()}),
        }
    };
    serde_json::to_writer(io::stdout().lock(), &response)?;
    Ok(())
}
