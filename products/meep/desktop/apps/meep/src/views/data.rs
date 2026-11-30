use crate::*;
use anyhow::{Context as _, bail, ensure};
use meep_render::{HostError, sdk::ViewHost};
use serde_json::{Value, json};
use tokio::sync::{Mutex, mpsc, oneshot};

pub(super) struct DataBridge {
    id: Uuid,
    client: Client,
    confirmations: mpsc::Sender<Confirmation>,
    write: Mutex<()>,
}

struct Confirmation {
    detail: String,
    answer: oneshot::Sender<bool>,
}

impl DataBridge {
    pub(super) fn new(
        id: Uuid,
        client: Client,
        w: &Window,
        cx: &Context<Desktop>,
    ) -> (Self, gpui_kit::Task<()>) {
        let (confirmations, mut requests) = mpsc::channel::<Confirmation>(1);
        let task = cx.spawn_in(w, async move |_, cx| {
            while let Some(request) = requests.recv().await {
                let dialog = cx.update(|w, cx| {
                    w.prompt(
                        PromptLevel::Warning,
                        "Allow this View to change your workspace?",
                        Some(&request.detail),
                        &["Cancel", "Allow"],
                        cx,
                    )
                });
                let approved = match dialog {
                    Ok(dialog) => dialog.await == Ok(1),
                    Err(_) => false,
                };
                let _ = request.answer.send(approved);
            }
        });
        (
            Self {
                id,
                client,
                confirmations,
                write: Mutex::new(()),
            },
            task,
        )
    }

    async fn call(&self, method: &str, params: Value) -> Result<Value> {
        if method == "views.state" {
            return Ok(Value::Null);
        }
        ensure!(
            method == "sources.call",
            "This operation is unavailable in Meep Views."
        );
        if !matches!(params["source"].as_str(), Some("topics" | "meep")) {
            return self.client.view_source(self.id, params).await;
        }

        let args = &params["arguments"];
        let tool = params["tool"]
            .as_str()
            .context("Choose a Meep operation.")?;
        match tool {
            "list_topics" => Ok(json!(
                self.client
                    .topics()?
                    .iter()
                    .map(topic_summary)
                    .collect::<Vec<_>>()
            )),
            "list_archived_topics" => Ok(json!(
                self.client
                    .archived_topics()?
                    .iter()
                    .map(topic_summary)
                    .collect::<Vec<_>>()
            )),
            "list_views" => {
                let views = self.client.views()?;
                let summaries: Vec<_> = views
                    .into_iter()
                    .map(|view| json!({
                        "id": view.id, "title": view.title, "icon": view.icon, "color": view.color,
                    }))
                    .collect();
                Ok(json!(summaries))
            }
            "needs_you" => Ok(serde_json::to_value(self.client.needs_you()?)?),
            "topic_command" => self.edit_topic(&params).await,
            _ => self.read_topic(tool, args).await,
        }
    }

    fn topic(&self, id: TopicId) -> Result<TopicState> {
        self.client
            .topic(id)?
            .filter(|state| !state.deleted)
            .context("This Hog is unavailable.")
    }

    async fn read_topic(&self, tool: &str, args: &Value) -> Result<Value> {
        let topic = topic_id(args)?;
        match tool {
            "files" => {
                if let Err(error) = self.client.refresh_files(topic).await
                    && !matches!(self.client.status(), Status::Offline { .. })
                {
                    return Err(error);
                }
                Ok(json!(self.client.cached_files(topic)?))
            }
            "file" | "table" => {
                let path = args["path"].as_str().context("Choose a file path.")?;
                let file = self.client.get_file(topic, path).await?;
                if tool == "file" {
                    Ok(json!(String::from_utf8(file.bytes)?))
                } else {
                    Ok(json!(meep_wire::table::read(path, &file.bytes)?))
                }
            }
            _ => {
                let mut state = self.topic(topic)?;
                match tool {
                    "get_topic" => Ok(topic_summary(&state)),
                    "goals" => Ok(json!(state.topic.goals)),
                    "rules" => Ok(json!(state.topic.rules)),
                    "sources" => Ok(json!(state.topic.context_sources)),
                    "routines" => Ok(json!(state.topic.routines)),
                    "scouts" => Ok(json!(state.scouts)),
                    "activity" => Ok(json!(state.activity)),
                    "routine_data" => Ok(state.view_data.remove(&self.id).unwrap_or_default()),
                    _ => meep_wire::views::topic_rows(&state, tool),
                }
            }
        }
    }

    async fn edit_topic(&self, params: &Value) -> Result<Value> {
        ensure!(
            params["_activation"] == true,
            "Use a View button to request this change."
        );
        let _pending = self
            .write
            .try_lock()
            .context("A workspace change is already awaiting confirmation.")?;
        let args = &params["arguments"];
        let command: Command = serde_json::from_value(args["command"].clone())?;
        let (topic, detail) = if let Command::CreateTopic { name, mission } = &command {
            (
                TopicId(Uuid::new_v4()),
                format!(
                    "Create Hog {}\nMission: {}\nMeep starts the Hog’s mission after creation.",
                    quoted(name),
                    quoted(mission)
                ),
            )
        } else {
            let topic = topic_id(args)?;
            (topic, describe_edit(&self.topic(topic)?, &command)?)
        };
        ensure!(
            detail.len() <= 2048,
            "This change is too long to show for confirmation."
        );
        let (answer, confirmed) = oneshot::channel();
        self.confirmations
            .send(Confirmation { detail, answer })
            .await
            .context("This View is closed.")?;
        if confirmed.await != Ok(true) {
            return Ok(json!({"queued": false}));
        }
        match command {
            Command::CreateTopic { name, mission } => {
                self.client.create_topic(topic, name, mission, "posthog")?
            }
            command => self.client.issue(topic, command)?,
        };
        Ok(json!({"queued": true, "topic": topic}))
    }
}

#[async_trait::async_trait]
impl ViewHost for DataBridge {
    async fn request(&self, method: &str, params: Value) -> Result<Value, HostError> {
        self.call(method, params)
            .await
            .map_err(|error| error.to_string().into())
    }
}

fn topic_id(args: &Value) -> Result<TopicId> {
    serde_json::from_value(args["topic"].clone()).context("Choose a Hog ID.")
}

fn topic_summary(state: &TopicState) -> Value {
    let topic = &state.topic;
    json!({
        "id": topic.id, "title": topic.name, "mission": topic.mission,
        "icon": topic.icon, "created_at": topic.created_at, "archived": state.archived,
    })
}

fn quoted(value: &str) -> String {
    format!("{value:?}")
}

fn describe_edit(state: &TopicState, command: &Command) -> Result<String> {
    let name = quoted(&state.topic.name);
    Ok(match command {
        Command::RenameTopic { name: new } => format!("Rename Hog {name} to {}.", quoted(new)),
        Command::SetMission { mission } => {
            format!("Set the mission for {name} to {}.", quoted(mission))
        }
        Command::ArchiveTopic => {
            format!("Archive Hog {name}. This pauses its Scouts and stops running board tasks.")
        }
        Command::UnarchiveTopic => format!("Restore Hog {name} from the archive."),
        Command::AddTask { title, .. } => format!("Add task {} to {name}.", quoted(title)),
        Command::MoveTask { task, column } => {
            let task = state
                .tasks
                .iter()
                .find(|item| item.id == *task)
                .context("This task is unavailable.")?;
            let column = match column {
                Column::Todo => "To do",
                Column::InProgress => "In progress",
                Column::NeedsYou => "Needs you",
                Column::Done => "Done",
            };
            format!("Move task {} in {name} to {column}.", quoted(&task.title))
        }
        Command::ArchiveThread { thread } => {
            let thread = state
                .threads
                .iter()
                .find(|item| item.id == *thread)
                .context("This conversation is unavailable.")?;
            format!(
                "Archive conversation {} in {name}.",
                quoted(&thread.subject)
            )
        }
        _ => bail!("This change is unavailable in Meep Views."),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use meep_client::HttpTransport;

    #[tokio::test]
    async fn workspace_view_reads_and_edits_the_signed_in_replica() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let transport = Arc::new(HttpTransport::new("http://localhost:1", "fixture")?);
        let client = Client::open(dir.path().join("replica.sqlite"), transport)?;
        let topic = TopicId(Uuid::from_u128(1));
        client.create_topic(topic, "Launch".into(), "Track the launch".into(), "posthog")?;
        let (confirmations, mut requests) = mpsc::channel(1);
        let bridge = DataBridge {
            id: Uuid::from_u128(2),
            client: client.clone(),
            confirmations,
            write: Mutex::new(()),
        };
        let list = json!({"source": "meep", "tool": "list_topics"});
        let rows = bridge.call("sources.call", list.clone()).await?;
        assert_eq!(rows[0]["id"], json!(topic));
        assert_eq!(rows[0]["title"], "Launch");

        let edit = json!({"source": "meep", "tool": "topic_command", "arguments": {
            "topic": topic, "command": {"kind": "RenameTopic", "name": "Release"}
        }});
        assert!(bridge.call("sources.call", edit.clone()).await.is_err());
        assert!(requests.try_recv().is_err());
        let mut edit = edit;
        edit["_activation"] = json!(true);
        for approved in [false, true] {
            let (result, ()) = tokio::join!(bridge.call("sources.call", edit.clone()), async {
                let request =
                    tokio::time::timeout(std::time::Duration::from_secs(1), requests.recv())
                        .await
                        .unwrap()
                        .unwrap();
                assert_eq!(request.detail, "Rename Hog \"Launch\" to \"Release\".");
                assert!(request.answer.send(approved).is_ok());
            });
            assert_eq!(result?["queued"], approved);
            assert_eq!(
                bridge.call("sources.call", list.clone()).await?[0]["title"],
                if approved { "Release" } else { "Launch" }
            );
        }
        assert_eq!(client.topics()?[0].topic.name, "Release");
        Ok(())
    }
}
