use super::*;
use percent_encoding::percent_decode_str;
use reqwest::Url;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct Project {
    pub region: Region,
    pub id: u64,
}

impl From<&Identity> for Project {
    fn from(identity: &Identity) -> Self {
        Self {
            region: identity.region,
            id: identity.project_id(),
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(super) enum Anchor {
    #[default]
    Page,
    Overview,
    Folder(String),
    ChatMessage(MessageId),
    InboxMessage(MessageId),
    TaskRun(Uuid),
    FileRevision(u64),
    RoutineRun(Uuid),
    RoutineOutput(String, Uuid),
    ScoutFinding(Uuid),
    Rule(RuleId),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum Destination {
    Settings(Option<SettingsPage>),
    Workspace(Project, Page, Anchor),
}

const SECTIONS: &[(Tab, &str)] = &[
    (Tab::Needs, "needs"),
    (Tab::Inbox, "inbox"),
    (Tab::Tasks, "tasks"),
    (Tab::Files, "files"),
    (Tab::Routines, "routines"),
    (Tab::Mission, "mission"),
    (Tab::Facts, "facts"),
    (Tab::Sources, "sources"),
    (Tab::Rules, "rules"),
];

const SETTINGS: &[(SettingsPage, &str)] = &[
    (SettingsPage::General, "general"),
    (SettingsPage::Connections, "mcp-servers"),
    (SettingsPage::Notifications, "notifications"),
    (SettingsPage::Permissions, "permissions"),
    (SettingsPage::Appearance, "appearance"),
    (SettingsPage::Shortcuts, "shortcuts"),
    (SettingsPage::Advanced, "advanced"),
];

impl Destination {
    pub(super) fn parse(input: &str) -> Option<Self> {
        if input.len() > 8192 {
            return None;
        }
        let url = Url::parse(input).ok()?;
        if !matches!(url.scheme(), "hogs" | "meep")
            || url.host_str() != Some("open")
            || !url.username().is_empty()
            || url.password().is_some()
            || url.port().is_some()
            || url.query().is_some()
            || url.fragment().is_some()
        {
            return None;
        }
        let segments = url
            .path_segments()?
            .map(|segment| percent_decode_str(segment).decode_utf8().ok())
            .collect::<Option<Vec<_>>>()?;
        let segments: Vec<_> = segments.iter().map(|segment| segment.as_ref()).collect();
        match segments.as_slice() {
            ["settings"] => Some(Self::Settings(None)),
            ["settings", section] => Some(Self::Settings(Some(
                SETTINGS.iter().find(|(_, slug)| slug == section)?.0,
            ))),
            [region, project, rest @ ..] => {
                let project = Project {
                    region: match *region {
                        "us" => Region::Us,
                        "eu" => Region::Eu,
                        "local" => Region::Local,
                        _ => return None,
                    },
                    id: project.parse::<u64>().ok().filter(|id| *id > 0)?,
                };
                let (page, anchor) = match rest {
                    ["needs"] => (Page::Needs, Anchor::Page),
                    ["views", id] => (Page::View(uuid(id)?), Anchor::Page),
                    ["hogs" | "topics", id, path @ ..] => parse_hog(TopicId(uuid(id)?), path)?,
                    _ => return None,
                };
                Some(Self::Workspace(project, page, anchor))
            }
            _ => None,
        }
    }

    pub(super) fn url(&self) -> Option<String> {
        let mut url = Url::parse("hogs://open").ok()?;
        {
            let mut path = url.path_segments_mut().ok()?;
            match self {
                Self::Settings(section) => {
                    path.push("settings");
                    if let Some(section) = section {
                        path.push(SETTINGS.iter().find(|(page, _)| page == section)?.1);
                    }
                }
                Self::Workspace(project, page, anchor) => {
                    path.extend([project.region.key(), &project.id.to_string()]);
                    match page {
                        Page::Needs => {
                            path.push("needs");
                        }
                        Page::View(id) => {
                            path.extend(["views", &id.to_string()]);
                        }
                        Page::Topic(id, tab, detail) => {
                            path.extend(["hogs", &id.to_string()]);
                            path.extend(hog_path(*tab, detail.as_ref(), anchor)?);
                        }
                        Page::NewView | Page::Settings => return None,
                    }
                }
            }
        }
        let url = url.to_string();
        Self::parse(&url).map(|_| url)
    }
}

fn uuid(value: &str) -> Option<Uuid> {
    Uuid::parse_str(value).ok().filter(|id| !id.is_nil())
}

fn key(value: &str) -> Option<String> {
    (!value.is_empty() && !matches!(value, "." | "..") && !value.chars().any(char::is_control))
        .then(|| value.to_owned())
}

fn file_path(value: &str) -> Option<String> {
    (!value.contains('\\') && value.split('/').all(|part| key(part).is_some()))
        .then(|| value.to_owned())
}

pub(super) fn chat_reply_id(thread: ThreadId, index: usize, text: &str) -> MessageId {
    MessageId(Uuid::new_v5(
        &thread.0,
        format!("{index}:{text}").as_bytes(),
    ))
}

fn parse_hog(id: TopicId, path: &[&str]) -> Option<(Page, Anchor)> {
    let (tab, detail, anchor) = match path {
        [] => (Tab::Chat, None, Anchor::Page),
        ["overview"] => (Tab::Chat, None, Anchor::Overview),
        ["chat", thread] => (
            Tab::Chat,
            Some(Detail::Thread(ThreadId(uuid(thread)?))),
            Anchor::Page,
        ),
        ["chat", thread, "messages", message] => (
            Tab::Chat,
            Some(Detail::Thread(ThreadId(uuid(thread)?))),
            Anchor::ChatMessage(MessageId(uuid(message)?)),
        ),
        ["inbox", thread] => (
            Tab::Inbox,
            Some(Detail::Thread(ThreadId(uuid(thread)?))),
            Anchor::Page,
        ),
        ["inbox", thread, "messages", message] => (
            Tab::Inbox,
            Some(Detail::Thread(ThreadId(uuid(thread)?))),
            Anchor::InboxMessage(MessageId(uuid(message)?)),
        ),
        ["tasks", task] => (
            Tab::Tasks,
            Some(Detail::Task(TaskId(uuid(task)?))),
            Anchor::Page,
        ),
        ["tasks", task, "runs", run] => (
            Tab::Tasks,
            Some(Detail::Task(TaskId(uuid(task)?))),
            Anchor::TaskRun(uuid(run)?),
        ),
        ["files", "folders", folder] => (Tab::Files, None, Anchor::Folder(file_path(folder)?)),
        ["files", "tables", table] => (
            Tab::Files,
            Some(Detail::Table(file_path(table)?)),
            Anchor::Page,
        ),
        ["files", file] => (
            Tab::Files,
            Some(Detail::File(file_path(file)?)),
            Anchor::Page,
        ),
        ["files", file, "revisions", revision] => (
            Tab::Files,
            Some(Detail::File(file_path(file)?)),
            Anchor::FileRevision(revision.parse::<u64>().ok().filter(|n| *n > 0)?),
        ),
        ["routines", routine] => (
            Tab::Routines,
            Some(Detail::Routine(key(routine)?)),
            Anchor::Page,
        ),
        ["routines", routine, "runs", run] => (
            Tab::Routines,
            Some(Detail::Routine(key(routine)?)),
            Anchor::RoutineRun(uuid(run)?),
        ),
        ["routines", routine, "runs", run, "outputs", file] => (
            Tab::Files,
            Some(Detail::File(file_path(file)?)),
            Anchor::RoutineOutput(key(routine)?, uuid(run)?),
        ),
        ["scouts", scout] => (
            Tab::Routines,
            Some(Detail::Scout(uuid(scout)?)),
            Anchor::Page,
        ),
        ["scouts", scout, "findings", finding] => (
            Tab::Inbox,
            Some(Detail::Scout(uuid(scout)?)),
            Anchor::ScoutFinding(uuid(finding)?),
        ),
        ["mission", "goals", goal] => (
            Tab::Mission,
            Some(Detail::Goal(GoalId(uuid(goal)?))),
            Anchor::Page,
        ),
        ["facts", fact] => (
            Tab::Facts,
            Some(Detail::Fact(FactId(uuid(fact)?))),
            Anchor::Page,
        ),
        ["sources", source] => (
            Tab::Sources,
            Some(Detail::Source(key(source)?)),
            Anchor::Page,
        ),
        ["rules", rule] => (Tab::Rules, None, Anchor::Rule(RuleId(uuid(rule)?))),
        ["needs", item] => (
            Tab::Routines,
            Some(Detail::Problem(key(item)?)),
            Anchor::Page,
        ),
        [section] => (
            SECTIONS.iter().find(|(_, slug)| slug == section)?.0,
            None,
            Anchor::Page,
        ),
        _ => return None,
    };
    Some((Page::Topic(id, tab, detail), anchor))
}

fn hog_path(tab: Tab, detail: Option<&Detail>, anchor: &Anchor) -> Option<Vec<String>> {
    let mut path = match (detail, anchor) {
        (Some(Detail::File(file)), Anchor::RoutineOutput(routine, run)) => {
            return Some(vec![
                "routines".into(),
                routine.clone(),
                "runs".into(),
                run.to_string(),
                "outputs".into(),
                file_path(file)?,
            ]);
        }
        (None, Anchor::Overview) => return Some(vec!["overview".into()]),
        (None, Anchor::Folder(folder)) => {
            return Some(vec!["files".into(), "folders".into(), file_path(folder)?]);
        }
        (None, Anchor::Rule(rule)) => return Some(vec!["rules".into(), rule.to_string()]),
        (None, _) if tab == Tab::Chat => return Some(vec![]),
        (None, _) => return Some(vec![SECTIONS.iter().find(|(t, _)| *t == tab)?.1.into()]),
        (Some(Detail::Thread(thread)), _) => vec![
            if tab == Tab::Chat { "chat" } else { "inbox" }.into(),
            thread.to_string(),
        ],
        (Some(Detail::Task(task)), _) => vec!["tasks".into(), task.to_string()],
        (Some(Detail::File(file)), _) => vec!["files".into(), file_path(file)?],
        (Some(Detail::Table(file)), _) => vec!["files".into(), "tables".into(), file_path(file)?],
        (Some(Detail::Routine(key)), _) => vec!["routines".into(), key.clone()],
        (Some(Detail::Scout(scout)), _) => vec!["scouts".into(), scout.to_string()],
        (Some(Detail::Goal(goal)), _) => vec!["mission".into(), "goals".into(), goal.to_string()],
        (Some(Detail::Fact(fact)), _) => vec!["facts".into(), fact.to_string()],
        (Some(Detail::Source(source)), _) => vec!["sources".into(), source.clone()],
        (Some(Detail::Problem(item)), _) => vec!["needs".into(), item.clone()],
    };
    match anchor {
        Anchor::ChatMessage(message) | Anchor::InboxMessage(message) => {
            path.extend(["messages".into(), message.to_string()]);
        }
        Anchor::TaskRun(run) => path.extend(["runs".into(), run.to_string()]),
        Anchor::FileRevision(revision) => path.extend(["revisions".into(), revision.to_string()]),
        Anchor::RoutineRun(run) => path.extend(["runs".into(), run.to_string()]),
        Anchor::ScoutFinding(finding) => path.extend(["findings".into(), finding.to_string()]),
        Anchor::Page
        | Anchor::Overview
        | Anchor::Folder(_)
        | Anchor::Rule(_)
        | Anchor::RoutineOutput(..) => {}
    }
    Some(path)
}

impl Desktop {
    pub(super) fn destination(&self, page: Page, anchor: Anchor) -> Option<Destination> {
        if page == Page::Settings {
            return Some(Destination::Settings(Some(self.settings_page)));
        }
        Some(Destination::Workspace(
            self.identity.as_ref()?.into(),
            page,
            anchor,
        ))
    }

    pub(super) fn deep_link_for(&self, page: Page, anchor: Anchor) -> Option<String> {
        self.destination(page, anchor)?.url()
    }

    pub(super) fn copy_destination(&self, page: Page, anchor: Anchor, cx: &mut App) {
        if let Some(url) = self.deep_link_for(page, anchor) {
            cx.write_to_clipboard(ClipboardItem::new_string(url));
        }
    }

    pub(super) fn copy_link_button(
        &self,
        id: impl Into<ElementId>,
        page: Page,
        anchor: Anchor,
    ) -> Option<Button> {
        let url = self.deep_link_for(page, anchor)?;
        Some(
            ui::icon_button(id, Glyph::Link, "Copy link")
                .tooltip("Copy link")
                .on_click(move |_, _, cx| {
                    cx.stop_propagation();
                    cx.write_to_clipboard(ClipboardItem::new_string(url.clone()));
                }),
        )
    }

    pub(super) fn current_link_button(&self) -> Option<Button> {
        let (page, anchor) = self
            .active_link
            .clone()
            .unwrap_or_else(|| (self.page.clone(), Anchor::Page));
        self.copy_link_button("copy-current-link", page, anchor)
    }

    pub(super) fn link_anchor(&self) -> &Anchor {
        self.active_link
            .as_ref()
            .map_or(&Anchor::Page, |(_, anchor)| anchor)
    }

    pub(super) fn open_deep_link(&mut self, url: &str, w: &mut Window, cx: &mut Context<Self>) {
        self.pending_link = Destination::parse(url);
        if self.pending_link.is_none() {
            self.error = Some("This Hogs link is invalid.".into());
        }
        self.open_pending_link(w, cx);
        cx.notify();
    }

    pub(super) fn linked_row(&self, anchor: &Anchor, scroll: &ScrollHandle) -> Div {
        let row = ui::column();
        if self.link_anchor() != anchor {
            return row;
        }
        let pending = self.link_scroll.clone();
        let scroll = scroll.clone();
        row.rounded(px(6.))
            .bg(ui::ink(0x0d))
            .on_children_prepainted(move |children, w, _| {
                if let Some(bounds) = children.first().filter(|_| pending.get()) {
                    let top = bounds.top();
                    let pending = pending.clone();
                    let scroll = scroll.clone();
                    w.on_next_frame(move |w, _| {
                        if pending.replace(false) {
                            let mut offset = scroll.offset();
                            offset.y += scroll.bounds().top() - top;
                            scroll.set_offset(offset);
                            w.refresh();
                        }
                    });
                }
            })
    }

    pub(super) fn open_pending_link(&mut self, w: &mut Window, cx: &mut Context<Self>) {
        let Some(link) = self.pending_link.clone() else {
            return;
        };
        let (page, anchor) = match link {
            Destination::Settings(section) => {
                self.settings_page = section.unwrap_or(SettingsPage::General);
                (Page::Settings, Anchor::Page)
            }
            Destination::Workspace(project, page, anchor) => {
                let Some(identity) = &self.identity else {
                    if self.region != project.region {
                        self.pending_link = None;
                        self.error = Some(format!(
                            "Open Hogs in the {} region to use this link.",
                            project.region.key().to_uppercase()
                        ));
                    }
                    return;
                };
                if Project::from(identity) != project {
                    self.pending_link = None;
                    self.error = Some(format!(
                        "Open PostHog project {} in Hogs, then try this link again.",
                        project.id
                    ));
                    return;
                }
                if !self.link_target_exists(&page, &anchor) {
                    if !self.link_synced || matches!(self.client().status(), Status::Syncing) {
                        return;
                    }
                    self.pending_link = None;
                    self.error = Some(
                        if matches!(self.client().status(), Status::Offline { .. }) {
                            "This destination is unavailable offline. Try again when Hogs reconnects."
                        } else {
                            "Hogs couldn’t find this destination. It may have been removed or you may no longer have access."
                        }
                        .into(),
                    );
                    return;
                }
                (page, anchor)
            }
        };
        self.pending_link = None;
        if let Page::Topic(topic, Tab::Chat, Some(Detail::Thread(thread))) = page {
            self.go(Page::Topic(topic, Tab::Chat, None), w, cx);
            self.chat_request.set(Some(thread));
        } else {
            self.go(page.clone(), w, cx);
        }
        match (&page, &anchor) {
            (Page::Topic(topic, ..), Anchor::Overview) => {
                if !self.overview_docked(w) && !self.overview_overlay {
                    self.toggle_overview(*topic, w);
                }
            }
            (Page::Topic(topic, ..), Anchor::Folder(path)) => {
                self.files_tree_hidden = false;
                self.reveal_file(*topic, &format!("{path}/"));
            }
            (Page::Topic(topic, _, Some(Detail::File(path))), Anchor::FileRevision(revision)) => {
                let (topic, path, revision) = (*topic, path.clone(), *revision);
                let selection = page.clone();
                let client = self.client().clone();
                self.job(
                    async move { client.get_file_at(topic, &path, revision).await },
                    w,
                    cx,
                    move |s, result, _, _| {
                        if s.active_link == Some((selection, Anchor::FileRevision(revision))) {
                            s.link_file_revision = Some(result.map(|f| f.bytes).map_err(|_| {
                                "Hogs couldn’t open this revision. Check your connection and try again."
                                    .to_owned()
                            }));
                        }
                    },
                );
            }
            (Page::Topic(topic, _, Some(Detail::Routine(key))), Anchor::RoutineRun(run)) => {
                let flow = self
                    .states
                    .iter()
                    .find(|state| state.topic.id == *topic)
                    .and_then(|state| {
                        state
                            .topic
                            .routines
                            .iter()
                            .find(|routine| routine.binding.id == *key)
                    })
                    .and_then(|routine| Uuid::parse_str(&routine.binding.external_id).ok());
                if let Some(flow) = flow {
                    let (run, topic) = (*run, *topic);
                    let selection = page.clone();
                    self.run_disclosures
                        .remove(&format!("routine-run-{flow}-{run}"));
                    let backend = self.backend.clone();
                    self.job(async move {
                        let result = backend.routine_run(flow, run).await;
                        let _ = backend.client.refresh_files(topic).await;
                        result
                    }, w, cx, move |s, result, _, _| {
                        if s.active_link == Some((selection, Anchor::RoutineRun(run))) {
                            s.link_routine_run = Some(result.map_err(|_| {
                                "Hogs couldn’t open this run. Check your connection and try again.".to_owned()
                            }));
                        }
                    });
                }
            }
            _ => {}
        }
        self.active_link = Some((page, anchor));
        self.link_scroll.set(true);
        cx.notify();
    }

    fn link_target_exists(&self, page: &Page, anchor: &Anchor) -> bool {
        match page {
            Page::View(id) => self.views.rows.iter().any(|view| view.id == *id),
            Page::Topic(topic, _, detail) => {
                let Some(state) = self.states.iter().find(|state| state.topic.id == *topic) else {
                    return false;
                };
                match detail {
                    Some(Detail::Thread(id)) => state.threads.iter().any(|thread| {
                        thread.id == *id
                            && (!matches!(page, Page::Topic(_, Tab::Chat, _)) || thread.is_topic_chat())
                            && match anchor {
                                Anchor::ChatMessage(id) => {
                                    thread.is_topic_chat() && (thread.messages.iter().any(|message| message.id == *id)
                                        || thread.outcomes.iter().enumerate().any(|(index, outcome)| {
                                            matches!(outcome, Outcome::Reply { to: Source::User, text }
                                                if chat_reply_id(thread.id, index, text) == *id)
                                        }))
                                }
                                Anchor::InboxMessage(id) => {
                                    thread.messages.iter().any(|message| message.id == *id)
                                }
                                _ => true,
                            }
                    }),
                    Some(Detail::Task(id)) => state.tasks.iter().any(|task| task.id == *id),
                    Some(Detail::Routine(id)) => state
                        .topic
                        .routines
                        .iter()
                        .any(|routine| routine.binding.id == *id),
                    Some(Detail::Scout(id)) => state.scouts.iter().any(|scout| {
                        scout.id == *id
                            && match anchor {
                                Anchor::ScoutFinding(id) => {
                                    scout.reports.iter().any(|report| report.id == *id)
                                }
                                _ => true,
                            }
                    }),
                    Some(Detail::Goal(id)) => state.topic.goals.iter().any(|goal| goal.id == *id),
                    Some(Detail::Fact(id)) => state.topic.facts.iter().any(|fact| fact.id == *id),
                    Some(Detail::Source(key)) => state
                        .topic
                        .context_sources
                        .iter()
                        .any(|source| source.key == *key),
                    Some(Detail::File(file)) => match anchor {
                        Anchor::RoutineOutput(key, run) => state.topic.routines.iter().any(|routine| {
                            routine.binding.id == *key && file.starts_with(&format!(
                                "Routine results/{}/{run}/", routine.binding.external_id
                            ))
                        }),
                        _ => true,
                    },
                    Some(Detail::Problem(key)) => self.needs.iter().any(|item| {
                        matches!(item, NeedsYouItem::Problem { topics, connection, .. }
                            if topics.contains(topic) && connection == key)
                    }),
                    None if matches!(anchor, Anchor::Rule(_)) => state
                        .topic
                        .rules
                        .iter()
                        .any(|rule| *anchor == Anchor::Rule(rule.id)),
                    _ => true,
                }
            }
            Page::Needs | Page::Settings => true,
            Page::NewView => false,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use core::prelude::v1::test;

    #[test]
    fn published_links_round_trip_through_the_desktop_router() {
        let id = Uuid::from_u128(1);
        let item = Uuid::from_u128(2);
        let nested = Uuid::from_u128(3);
        let base = "hogs://open/us/42";
        let hog = format!("{base}/hogs/{id}");
        let path = "Reports%2Flaunch%20%23%201%E2%80%93a.csv";
        let mut urls = vec![
            format!("{base}/needs"),
            format!("{base}/views/{item}"),
            hog.clone(),
            format!("{hog}/overview"),
            format!("{hog}/chat/{item}"),
            format!("{hog}/chat/{item}/messages/{nested}"),
            format!("{hog}/inbox/{item}"),
            format!("{hog}/inbox/{item}/messages/{nested}"),
            format!("{hog}/tasks/{item}"),
            format!("{hog}/tasks/{item}/runs/{nested}"),
            format!("{hog}/files/folders/Reports"),
            format!("{hog}/files/{path}"),
            format!("{hog}/files/{path}/revisions/3"),
            format!("{hog}/files/tables/{path}"),
            format!("{hog}/routines/routine%2Fweekly"),
            format!("{hog}/routines/routine%2Fweekly/runs/{nested}"),
            format!("{hog}/routines/routine%2Fweekly/runs/{nested}/outputs/{path}"),
            format!("{hog}/scouts/{item}"),
            format!("{hog}/scouts/{item}/findings/{nested}"),
            format!("{hog}/mission/goals/{item}"),
            format!("{hog}/facts/{item}"),
            format!("{hog}/rules/{item}"),
            format!("{hog}/sources/slack%3A%2F%2Fchannel"),
            format!("{hog}/needs/connection-1"),
            "hogs://open/settings".into(),
        ];
        urls.extend(
            [
                "needs", "inbox", "tasks", "files", "routines", "mission", "facts", "sources",
                "rules",
            ]
            .map(|section| format!("{hog}/{section}")),
        );
        urls.extend(
            [
                "general",
                "mcp-servers",
                "notifications",
                "permissions",
                "appearance",
                "shortcuts",
                "advanced",
            ]
            .map(|section| format!("hogs://open/settings/{section}")),
        );
        for url in urls {
            let parsed = Destination::parse(&url).unwrap_or_else(|| panic!("Could not open {url}"));
            let generated = parsed.url().unwrap();
            assert!(generated.starts_with("hogs://"));
            assert_eq!(
                Destination::parse(&url.replacen("hogs://", "meep://", 1)),
                Some(parsed.clone())
            );
            assert_eq!(Destination::parse(&generated), Some(parsed), "{url}");
        }
        assert_eq!(
            Destination::parse(&format!("{hog}/files/{path}/revisions/3")),
            Some(Destination::Workspace(
                Project {
                    region: Region::Us,
                    id: 42
                },
                Page::Topic(
                    TopicId(id),
                    Tab::Files,
                    Some(Detail::File("Reports/launch # 1–a.csv".into()))
                ),
                Anchor::FileRevision(3),
            ))
        );
    }

    #[test]
    fn unsupported_links_and_unsafe_file_paths_are_rejected() {
        let hog = format!("hogs://open/eu/42/hogs/{}", Uuid::from_u128(1));
        for url in [
            format!("{hog}/files/folder%2F..%2Fprivate"),
            format!("{hog}/files/%2Fprivate"),
            format!("{hog}/files/file%5Cprivate"),
            format!("{hog}/files/%00"),
            format!("{hog}/files/report.csv/revisions/0"),
            format!("{hog}/unknown"),
            "hogs://open/us/0/needs".into(),
            "hogs://open/us/42/needs?account=other".into(),
            "hogs://user@open/settings".into(),
            "hogs://other/settings".into(),
            "https://open/settings".into(),
        ] {
            assert!(Destination::parse(&url).is_none(), "{url}");
        }
    }
}
