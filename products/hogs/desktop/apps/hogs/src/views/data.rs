use crate::deep_links::{Anchor, Destination, Project};
use crate::*;
use anyhow::{Context as _, bail, ensure};
use hogs_render::{HostError, sdk::ViewHost};
use serde_json::{Value, json};
use tokio::sync::{Mutex, mpsc, oneshot};

pub(super) struct DataBridge {
    id: Uuid,
    client: Client,
    project: Option<Project>,
    requests: mpsc::Sender<ViewRequest>,
    write: Mutex<()>,
}

struct Confirmation {
    detail: String,
    answer: oneshot::Sender<bool>,
}

enum ViewRequest {
    Confirm(Confirmation),
    OpenLink(String),
}

impl DataBridge {
    pub(super) fn new(
        id: Uuid,
        client: Client,
        project: Option<Project>,
        w: &Window,
        cx: &Context<Desktop>,
    ) -> (Self, gpui_kit::Task<()>) {
        let (sender, mut requests) = mpsc::channel::<ViewRequest>(1);
        let task = cx.spawn_in(w, async move |desktop, cx| {
            while let Some(request) = requests.recv().await {
                let request = match request {
                    ViewRequest::OpenLink(url) => {
                        if desktop
                            .update_in(cx, |s, w, cx| s.open_deep_link(&url, w, cx))
                            .is_err()
                        {
                            break;
                        }
                        continue;
                    }
                    ViewRequest::Confirm(request) => request,
                };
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
                project,
                requests: sender,
                write: Mutex::new(()),
            },
            task,
        )
    }

    async fn call(&self, method: &str, params: Value) -> Result<Value> {
        if method == "views.state" {
            return Ok(Value::Null);
        }
        if method == "native.apps.open" {
            ensure!(
                params["_activation"] == true,
                "Use a View button to open this link."
            );
            let url = params["url"].as_str().context("Choose a Hogs link.")?;
            let destination = Destination::parse(url).context("This Hogs link is invalid.")?;
            if let Destination::Workspace(project, ..) = destination {
                ensure!(
                    self.project.as_ref() == Some(&project),
                    "This link belongs to a different PostHog project."
                );
            }
            self.requests
                .send(ViewRequest::OpenLink(url.to_owned()))
                .await
                .context("This View is closed.")?;
            return Ok(json!({"opened": true}));
        }
        ensure!(
            method == "sources.call",
            "This operation is unavailable in Hogs Views."
        );
        if !matches!(params["source"].as_str(), Some("topics" | "hogs" | "meep")) {
            return self.client.view_source(self.id, params).await;
        }

        let args = &params["arguments"];
        let tool = params["tool"]
            .as_str()
            .context("Choose a Hogs operation.")?;
        match tool {
            "list_topics" => Ok(json!(
                self.client
                    .topics()?
                    .iter()
                    .map(|state| self.topic_summary(state))
                    .collect::<Vec<_>>()
            )),
            "list_archived_topics" => Ok(json!(
                self.client
                    .archived_topics()?
                    .iter()
                    .map(|state| self.topic_summary(state))
                    .collect::<Vec<_>>()
            )),
            "list_views" => {
                let views = self.client.views()?;
                let summaries: Vec<_> = views
                    .into_iter()
                    .map(|view| json!({
                        "id": view.id, "title": view.title, "icon": view.icon, "color": view.color,
                        "deepLink": self.link(Page::View(view.id)),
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
                    Ok(json!(hogs_wire::table::read(path, &file.bytes)?))
                }
            }
            _ => {
                let mut state = self.topic(topic)?;
                let mut value = match tool {
                    "get_topic" => return Ok(self.topic_summary(&state)),
                    "activity" => return Ok(json!(state.activity)),
                    "routine_data" => {
                        return Ok(state.view_data.remove(&self.id).unwrap_or_default());
                    }
                    "goals" => json!(state.topic.goals),
                    "rules" => json!(state.topic.rules),
                    "sources" => json!(state.topic.context_sources),
                    "routines" => json!(state.topic.routines),
                    "scouts" => json!(state.scouts),
                    _ => hogs_wire::views::topic_rows(&state, tool)?,
                };
                if let Some(rows) = value.as_array_mut() {
                    for row in rows {
                        if let Some(url) = self.row_link(topic, tool, row) {
                            row["deepLink"] = json!(url);
                        }
                    }
                }
                Ok(value)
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
                    "Create Hog {}\nMission: {}\nHogs starts the Hog’s mission after creation.",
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
        self.requests
            .send(ViewRequest::Confirm(Confirmation { detail, answer }))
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

    fn link(&self, page: Page) -> Option<String> {
        Destination::Workspace(self.project.clone()?, page, Anchor::Page).url()
    }

    fn row_link(&self, topic: TopicId, tool: &str, row: &Value) -> Option<String> {
        let id = || Uuid::parse_str(row["id"].as_str()?).ok();
        let (tab, detail, anchor) = match tool {
            "tasks" => (Tab::Tasks, Detail::Task(TaskId(id()?)), Anchor::Page),
            "threads" => {
                let thread: Thread = serde_json::from_value(row.clone()).ok()?;
                (
                    if thread.is_topic_chat() {
                        Tab::Chat
                    } else {
                        Tab::Inbox
                    },
                    Detail::Thread(thread.id),
                    Anchor::Page,
                )
            }
            "facts" => (Tab::Facts, Detail::Fact(FactId(id()?)), Anchor::Page),
            "goals" => (Tab::Mission, Detail::Goal(GoalId(id()?)), Anchor::Page),
            "rules" => {
                return Destination::Workspace(
                    self.project.clone()?,
                    Page::Topic(topic, Tab::Rules, None),
                    Anchor::Rule(RuleId(id()?)),
                )
                .url();
            }
            "sources" => (
                Tab::Sources,
                Detail::Source(row["key"].as_str()?.to_owned()),
                Anchor::Page,
            ),
            "routines" => (
                Tab::Routines,
                Detail::Routine(row["binding"]["id"].as_str()?.to_owned()),
                Anchor::Page,
            ),
            "scouts" => (Tab::Routines, Detail::Scout(id()?), Anchor::Page),
            _ => return None,
        };
        Destination::Workspace(
            self.project.clone()?,
            Page::Topic(topic, tab, Some(detail)),
            anchor,
        )
        .url()
    }

    fn topic_summary(&self, state: &TopicState) -> Value {
        let topic = &state.topic;
        json!({
            "id": topic.id, "title": topic.name, "mission": topic.mission,
            "icon": topic.icon, "created_at": topic.created_at, "archived": state.archived,
            "deepLink": self.link(Page::Topic(topic.id, Tab::Chat, None)),
        })
    }
}

#[async_trait::async_trait]
impl ViewHost for DataBridge {
    fn script_context(&self) -> Value {
        json!({"deepLink": self.link(Page::View(self.id))})
    }

    async fn request(&self, method: &str, params: Value) -> Result<Value, HostError> {
        self.call(method, params)
            .await
            .map_err(|error| error.to_string().into())
    }
}

fn topic_id(args: &Value) -> Result<TopicId> {
    serde_json::from_value(args["topic"].clone()).context("Choose a Hog ID.")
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
            format!("Archive Hog {name}. This pauses its Scouts and stops running tasks.")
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
        _ => bail!("This change is unavailable in Hogs Views."),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use hogs_client::HttpTransport;

    #[tokio::test]
    async fn workspace_view_reads_and_edits_the_signed_in_replica() -> Result<()> {
        let dir = tempfile::tempdir()?;
        let transport = Arc::new(HttpTransport::new("http://localhost:1", "fixture")?);
        let client = Client::open(dir.path().join("replica.sqlite"), transport)?;
        let topic = TopicId(Uuid::from_u128(1));
        client.create_topic(topic, "Launch".into(), "Track the launch".into(), "posthog")?;
        let (sender, mut requests) = mpsc::channel(1);
        let bridge = DataBridge {
            id: Uuid::from_u128(2),
            client: client.clone(),
            project: Some(Project {
                region: Region::Us,
                id: 42,
            }),
            requests: sender,
            write: Mutex::new(()),
        };
        let list = json!({"source": "hogs", "tool": "list_topics"});
        let rows = bridge.call("sources.call", list.clone()).await?;
        assert_eq!(rows[0]["id"], json!(topic));
        assert_eq!(rows[0]["title"], "Launch");
        assert_eq!(
            rows[0]["deepLink"],
            format!("hogs://open/us/42/hogs/{topic}")
        );
        let link = bridge.script_context()["deepLink"].clone();
        assert_eq!(link, format!("hogs://open/us/42/views/{}", bridge.id));
        assert!(
            bridge
                .call("native.apps.open", json!({"url":link}))
                .await
                .is_err()
        );
        bridge
            .call("native.apps.open", json!({"url":link, "_activation":true}))
            .await?;
        assert!(matches!(requests.try_recv()?, ViewRequest::OpenLink(url) if json!(url) == link));

        let edit = json!({"source": "hogs", "tool": "topic_command", "arguments": {
            "topic": topic, "command": {"kind": "RenameTopic", "name": "Release"}
        }});
        assert!(bridge.call("sources.call", edit.clone()).await.is_err());
        assert!(requests.try_recv().is_err());
        let mut edit = edit;
        edit["_activation"] = json!(true);
        for approved in [false, true] {
            let (result, ()) = tokio::join!(bridge.call("sources.call", edit.clone()), async {
                let ViewRequest::Confirm(request) =
                    tokio::time::timeout(std::time::Duration::from_secs(1), requests.recv())
                        .await
                        .unwrap()
                        .unwrap()
                else {
                    panic!("Expected a confirmation")
                };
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
