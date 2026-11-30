use super::*;
use meep_shell::settings::{self as set, group, section};
use meep_ui::gpui_kit::component::{Disableable, Icon};
use std::collections::{HashMap, HashSet};

pub(super) fn source_tile(connection: &str, kind: &str) -> Div {
    if matches!(connection, "posthog" | "topic") {
        set::tile().child(ui::nav::glyph(super::overview::source_glyph(kind), false))
    } else {
        set::logo_tile().child(meep_render::brands::logo(
            &connection.replace('-', " "),
            16.,
        ))
    }
}

impl Desktop {
    pub(super) fn service_name(&self, connection: &str) -> String {
        let label = self.connection_label(connection);
        if label != connection {
            return label.to_owned();
        }
        label
            .split(['-', '_', ' '])
            .filter(|w| !w.is_empty())
            .map(|w| {
                let mut chars = w.chars();
                chars
                    .next()
                    .map(|c| c.to_uppercase().chain(chars).collect::<String>())
                    .unwrap_or_default()
            })
            .collect::<Vec<_>>()
            .join(" ")
    }

    pub(super) fn sources_page(&self, topic: &Topic, cx: &Context<Self>) -> Div {
        use super::topic_pages::{chevron, empty_group, nav_row};
        let id = topic.id;
        if self.source_picker.topic == Some(id) {
            return self.source_picker_view(topic, cx);
        }
        if topic.context_sources.is_empty() {
            return ui::column().child(empty_group(
                "No sources yet",
                "Add a dashboard, flag, channel or repository the agent should read.",
            ));
        }
        let mut connections: Vec<&str> = Vec::new();
        for watch in &topic.context_sources {
            if !connections.contains(&watch.connection.as_str()) {
                connections.push(&watch.connection);
            }
        }
        connections.sort_by_key(|c| {
            (
                *c != "posthog",
                *c != "github",
                self.service_name(c).to_lowercase(),
            )
        });
        let mut page = ui::column();
        for (n, connection) in connections.into_iter().enumerate() {
            let rows = topic
                .context_sources
                .iter()
                .filter(|w| w.connection == connection)
                .map(|watch| {
                    let key = watch.key.clone();
                    let caption = if watch.connection == "github" {
                        "Repository".to_owned()
                    } else {
                        super::overview::source_kind(&watch.kind)
                    };
                    nav_row(format!("context-source-{}", watch.id))
                        .aria_label(SharedString::from(watch.label.clone()))
                        .child(source_tile(&watch.connection, &watch.kind))
                        .child(set::copy(watch.label.clone(), caption))
                        .child(chevron())
                        .on_click(cx.listener(move |s, _, w, cx| {
                            s.go(
                                Page::Topic(id, Tab::Sources, Some(Detail::Source(key.clone()))),
                                w,
                                cx,
                            )
                        }))
                        .into_any_element()
                });
            page = page
                .child(section(self.service_name(connection), "", None, n == 0))
                .child(group(rows));
        }
        page
    }
}

const GROUP_ROWS: usize = 50;
const POSTHOG_GROUPS: [(&str, &str, &str, &str, &str); 5] = [
    (
        "dashboard",
        "Dashboards",
        "dashboard",
        "Search dashboards",
        "Collections of charts",
    ),
    (
        "insight",
        "Insights",
        "insight",
        "Search insights",
        "Single charts and queries",
    ),
    (
        "flag",
        "Feature flags",
        "flag",
        "Search feature flags",
        "Rollouts and toggles",
    ),
    (
        "experiment",
        "Experiments",
        "experiment",
        "Search experiments",
        "A/B tests and their results",
    ),
    (
        "cohort,survey,notebook,action,event",
        "Cohorts, surveys and more",
        "notebook",
        "Search cohorts, surveys, notebooks, actions and events",
        "Cohorts, surveys, notebooks, actions and events",
    ),
];

fn posthog_group(
    key: &str,
) -> Option<&'static (
    &'static str,
    &'static str,
    &'static str,
    &'static str,
    &'static str,
)> {
    let kinds = key.strip_prefix("posthog:")?;
    POSTHOG_GROUPS.iter().find(|g| g.0 == kinds)
}

const SEARCH_DELAY: std::time::Duration = std::time::Duration::from_millis(250);

type Listed = Option<Result<Vec<meep_wire::SourceCandidate>, String>>;

pub(super) struct SourcePicker {
    pub topic: Option<TopicId>,
    query: Entity<InputState>,
    posthog: Listed,
    asked: Option<String>,
    providers: Option<Result<Vec<meep_wire::SourceProvider>, String>>,
    listed: HashMap<i64, Result<Vec<meep_wire::SourceCandidate>, String>>,
    expanded: HashSet<String>,
    pub kind: Option<String>,
    servers: Option<Result<Vec<meep_wire::SourceServer>, String>>,
    server_search: Option<Result<meep_wire::ServerSearch, String>>,
    allowing: bool,
}

impl SourcePicker {
    pub fn new(w: &mut Window, cx: &mut Context<Desktop>) -> Self {
        let query = cx.new(|cx| InputState::new(w, cx).placeholder("Search"));
        cx.subscribe_in(&query, w, |s: &mut Desktop, _, e: &InputEvent, w, cx| {
            if matches!(e, InputEvent::Change) {
                s.search_sources_later(w, cx);
                cx.notify()
            }
        })
        .detach();
        Self {
            topic: None,
            query,
            posthog: None,
            asked: None,
            providers: None,
            listed: HashMap::new(),
            expanded: HashSet::new(),
            kind: None,
            servers: None,
            server_search: None,
            allowing: false,
        }
    }

    fn text(&self, cx: &App) -> String {
        self.query.read(cx).value().trim().to_owned()
    }
}

fn reason(e: &anyhow::Error) -> String {
    failure_text(e).unwrap_or_else(|| "PostHog didn’t answer. Try again in a moment.".into())
}

fn matches(candidate: &meep_wire::SourceCandidate, words: &[String]) -> bool {
    let text = format!("{} {}", candidate.label, candidate.detail).to_lowercase();
    words.iter().all(|word| text.contains(word.as_str()))
}

impl Desktop {
    pub(super) fn open_source_picker(
        &mut self,
        id: TopicId,
        w: &mut Window,
        cx: &mut Context<Self>,
    ) {
        let picker = &mut self.source_picker;
        picker.topic = Some(id);
        picker.posthog = None;
        picker.asked = None;
        picker.providers = None;
        picker.listed.clear();
        picker.expanded.clear();
        picker.kind = None;
        self.content_scroll.set_offset(Point::default());
        self.github.picker = Some(id);
        self.refresh_github(w, cx);
        self.source_picker.servers = None;
        let c = self.client().clone();
        self.job(
            async move { c.source_servers().await },
            w,
            cx,
            move |s, r, _, _| {
                if s.source_picker.topic == Some(id) {
                    s.source_picker.servers = Some(r.map_err(|e| reason(&e)));
                }
            },
        );
        let c = self.client().clone();
        self.job(
            async move { c.source_providers().await },
            w,
            cx,
            move |s, r, w, cx| {
                if s.source_picker.topic != Some(id) {
                    return;
                }
                let ids: Vec<i64> = r
                    .as_ref()
                    .map(|p| p.iter().map(|p| p.id).collect())
                    .unwrap_or_default();
                s.source_picker.providers = Some(r.map_err(|e| reason(&e)));
                for provider in ids {
                    s.list_provider_sources(id, provider, w, cx);
                }
            },
        );
    }

    fn list_provider_sources(
        &mut self,
        id: TopicId,
        provider: i64,
        w: &Window,
        cx: &mut Context<Self>,
    ) {
        self.source_picker.listed.remove(&provider);
        let c = self.client().clone();
        self.job(
            async move { c.provider_sources(provider).await },
            w,
            cx,
            move |s, r, _, _| {
                if s.source_picker.topic == Some(id) {
                    s.source_picker
                        .listed
                        .insert(provider, r.map_err(|e| reason(&e)));
                }
            },
        );
    }

    fn search_sources_later(&mut self, w: &Window, cx: &mut Context<Self>) {
        let typed = self.source_picker.text(cx);
        cx.spawn_in(w, async move |this, cx| {
            cx.background_executor().timer(SEARCH_DELAY).await;
            let _ = this.update_in(cx, |s, w, cx| {
                let searching_posthog = s
                    .source_picker
                    .kind
                    .as_deref()
                    .is_some_and(|k| k.starts_with("posthog:"));
                if s.source_picker.text(cx) != typed {
                    return;
                }
                if searching_posthog {
                    s.search_posthog_sources(typed, w, cx);
                } else if let Some(host) = s
                    .source_picker
                    .kind
                    .clone()
                    .and_then(|k| k.strip_prefix("server:").map(str::to_owned))
                {
                    s.search_server_sources(host, typed, w, cx);
                }
            });
        })
        .detach();
    }

    fn search_posthog_sources(&mut self, query: String, w: &Window, cx: &mut Context<Self>) {
        let Some(group) = self.source_picker.kind.as_deref().and_then(posthog_group) else {
            return;
        };
        let asked = format!("{}|{query}", group.0);
        if self.source_picker.asked.as_deref() == Some(asked.as_str()) {
            return;
        }
        self.source_picker.asked = Some(asked.clone());
        let c = self.client().clone();
        let kinds = group.0;
        self.job(
            async move { c.posthog_sources(&query, kinds).await },
            w,
            cx,
            move |s, r, _, _| {
                if s.source_picker.asked.as_deref() == Some(asked.as_str()) {
                    s.source_picker.posthog = Some(r.map_err(|e| reason(&e)));
                }
            },
        );
    }

    fn source_server(&self, host: &str) -> Option<&meep_wire::SourceServer> {
        match &self.source_picker.servers {
            Some(Ok(servers)) => servers.iter().find(|s| s.host == host),
            _ => None,
        }
    }

    fn search_server_sources(
        &mut self,
        host: String,
        query: String,
        w: &Window,
        cx: &mut Context<Self>,
    ) {
        let asked = format!("server:{host}|{query}");
        if self.source_picker.asked.as_deref() == Some(asked.as_str()) {
            return;
        }
        self.source_picker.asked = Some(asked.clone());
        self.source_picker.server_search = None;
        let c = self.client().clone();
        self.job(
            async move { c.server_sources(&host, &query).await },
            w,
            cx,
            move |s, r, _, _| {
                if s.source_picker.asked.as_deref() == Some(asked.as_str()) {
                    s.source_picker.server_search = Some(r.map_err(|e| reason(&e)));
                }
            },
        );
    }

    fn allow_server_search(&mut self, host: String, w: &Window, cx: &mut Context<Self>) {
        let Some(server) = self.source_server(&host) else {
            return;
        };
        let (Some(tool), Ok(id)) = (server.tool.clone(), server.installation_id.parse::<Uuid>())
        else {
            return;
        };
        self.source_picker.allowing = true;
        let client = self.client().clone();
        let operation = meep_wire::mcp_store::Operation::SetPolicy {
            id,
            name: tool,
            policy: meep_wire::mcp_store::Policy::Approved,
        };
        self.job(
            async move { client.mcp_store(&operation).await },
            w,
            cx,
            move |s, r, w, cx| {
                s.source_picker.allowing = false;
                if let Err(e) = r {
                    s.fail(e);
                    return;
                }
                let typed = s.source_picker.text(cx);
                s.source_picker.asked = None;
                s.search_server_sources(host, typed, w, cx);
            },
        );
    }

    fn link_source(&mut self, id: TopicId, candidate: &meep_wire::SourceCandidate) {
        self.issue(
            id,
            Command::AddContextSource {
                source: Watch {
                    id: WatchId(Uuid::new_v4()),
                    connection: candidate.connection.clone(),
                    kind: candidate.kind.clone(),
                    key: candidate.key.clone(),
                    label: candidate.label.clone(),
                },
                by_agent: false,
            },
        );
    }

    fn github_candidates(&self, words: &[String]) -> Listed {
        if self.github.failed {
            return Some(Err("Couldn’t reach GitHub. Try again in a moment.".into()));
        }
        let data = self.github.data.as_ref()?;
        if data.accounts.is_empty() {
            return Some(Err(
                "Connect GitHub in Settings to link repositories.".into()
            ));
        }
        if data.repositories.is_empty() && self.github.busy {
            return None;
        }
        Some(Ok(data
            .repositories
            .iter()
            .map(|name| meep_wire::SourceCandidate {
                connection: "github".into(),
                kind: "repository".into(),
                key: name.clone(),
                label: name.clone(),
                detail: String::new(),
            })
            .filter(|c| matches(c, words))
            .collect()))
    }

    fn other_topics(&self, topic: &Topic) -> Vec<meep_wire::SourceCandidate> {
        self.states
            .iter()
            .filter(|s| s.topic.id != topic.id && !s.archived)
            .map(|s| meep_wire::SourceCandidate {
                connection: "topic".into(),
                kind: "topic".into(),
                key: s.topic.id.to_string(),
                label: s.topic.name.clone(),
                detail: String::new(),
            })
            .collect()
    }

    fn choose_source_kind(&mut self, kind: &str, w: &mut Window, cx: &mut Context<Self>) {
        let placeholder = match (posthog_group(kind), kind) {
            (Some(group), _) => group.3.to_owned(),
            (None, "github") => "Search repositories".to_owned(),
            (None, "topics") => "Search topics".to_owned(),
            (None, server) if server.starts_with("server:") => format!(
                "Search {}",
                self.source_server(&server["server:".len()..])
                    .map_or("this app", |s| s.name.as_str())
            ),
            _ => format!("Search {}", self.provider_noun(kind).to_lowercase()),
        };
        self.source_picker.kind = Some(kind.to_owned());
        self.content_scroll.set_offset(Point::default());
        self.source_picker.expanded.clear();
        self.source_picker.asked = None;
        self.source_picker.posthog = None;
        self.source_picker.server_search = None;
        let query = self.source_picker.query.clone();
        query.update(cx, |e, cx| {
            e.set_placeholder(placeholder, w, cx);
            e.set_value("", w, cx);
            e.focus(w, cx)
        });
        if posthog_group(kind).is_some() {
            self.search_posthog_sources(String::new(), w, cx);
        }
        cx.notify()
    }

    fn provider(&self, key: &str) -> Option<&meep_wire::SourceProvider> {
        let id: i64 = key.strip_prefix("provider-")?.parse().ok()?;
        match &self.source_picker.providers {
            Some(Ok(providers)) => providers.iter().find(|p| p.id == id),
            _ => None,
        }
    }

    fn provider_noun(&self, key: &str) -> &'static str {
        match self.provider(key).map(|p| p.provider.as_str()) {
            Some("slack") => "Public channels",
            Some("linear") => "Teams",
            Some("jira" | "gitlab") => "Projects",
            _ => "Items",
        }
    }

    pub(super) fn source_picker_view(&self, topic: &Topic, cx: &Context<Self>) -> Div {
        match self.source_picker.kind.clone() {
            None => self.source_kind_choice(cx),
            Some(kind) => self.source_kind_search(topic, &kind, cx),
        }
    }

    fn source_kind_choice(&self, cx: &Context<Self>) -> Div {
        use super::topic_pages::{chevron, nav_row};
        let choice =
            |key: String, logo: Option<&str>, glyph: Glyph, title: String, detail: &str| {
                let tile = match logo {
                    Some(service) => {
                        set::logo_tile().child(meep_render::brands::logo(service, 16.))
                    }
                    None => set::tile().child(ui::nav::glyph(glyph, false)),
                };
                let chosen = key.clone();
                nav_row(format!("source-kind-{key}"))
                    .aria_label(SharedString::from(title.clone()))
                    .child(tile)
                    .child(set::copy(title, detail.to_owned()))
                    .child(chevron())
                    .on_click(cx.listener(move |s, _, w, cx| s.choose_source_kind(&chosen, w, cx)))
                    .into_any_element()
            };
        let posthog: Vec<AnyElement> = POSTHOG_GROUPS
            .iter()
            .map(|(kinds, title, icon_kind, _, detail)| {
                choice(
                    format!("posthog:{kinds}"),
                    None,
                    super::overview::source_glyph(icon_kind),
                    (*title).to_owned(),
                    detail,
                )
            })
            .collect();
        let mut rows = vec![choice(
            "github".into(),
            Some("github"),
            Glyph::Plug,
            "GitHub".into(),
            "Repositories",
        )];
        if let Some(Ok(providers)) = &self.source_picker.providers {
            for p in providers {
                let key = format!("provider-{}", p.id);
                let noun = self.provider_noun(&key);
                rows.push(choice(
                    key,
                    Some(&p.provider),
                    Glyph::Plug,
                    p.name.clone(),
                    noun,
                ));
            }
        }
        let mut apps: Vec<AnyElement> = Vec::new();
        match &self.source_picker.servers {
            None => apps.push(source_note("Loading your connected apps…").into_any_element()),
            Some(Err(e)) => apps.push(source_note(e.clone()).into_any_element()),
            Some(Ok(servers)) => {
                for server in servers {
                    let detail = if server.tool.is_some() {
                        format!("Search {}", server.name)
                    } else {
                        "The agent finds items here for you".to_owned()
                    };
                    apps.push(choice(
                        format!("server:{}", server.host),
                        Some(&server.name),
                        Glyph::Plug,
                        server.name.clone(),
                        &detail,
                    ));
                }
                apps.push(
                    nav_row("source-connect-app")
                        .child(set::tile().child(ui::nav::glyph(Glyph::Plus, false)))
                        .child(set::copy(
                            "Connect an app",
                            "Notion, Linear, Slack, Jira and more, in Settings → MCP servers"
                                .to_owned(),
                        ))
                        .child(chevron())
                        .on_click(cx.listener(|s, _, w, cx| {
                            s.source_picker.topic = None;
                            s.settings_page = SettingsPage::Connections;
                            s.go(Page::Settings, w, cx)
                        }))
                        .into_any_element(),
                );
            }
        }
        rows.push(choice(
            "topics".into(),
            None,
            Glyph::AtSign,
            "Another topic".into(),
            "Let this topic read another one",
        ));
        let agent = nav_row("source-ask-agent")
            .child(set::tile().child(ui::nav::glyph(Glyph::Sparkles, false)))
            .child(set::copy(
                "Ask the agent",
                "For anything else, such as a Notion page or a Sentry project".to_owned(),
            ))
            .child(chevron())
            .on_click(cx.listener(|s, _, w, cx| {
                s.source_picker.topic = None;
                s.github.picker = None;
                s.ask_in_chat("Link this source to the topic: ", w, cx)
            }))
            .into_any_element();
        ui::column()
            .child(section("From PostHog", "", None, true))
            .child(group(posthog))
            .child(section("From your connected apps", "", None, false))
            .child(group(apps))
            .child(section("From other places", "", None, false))
            .child(group(rows))
            .child(group([agent]).mt(px(12.)))
    }

    fn source_kind_search(&self, topic: &Topic, kind: &str, cx: &Context<Self>) -> Div {
        let picker = &self.source_picker;
        let text = picker.text(cx);
        let words: Vec<String> = text
            .to_lowercase()
            .split_whitespace()
            .map(str::to_owned)
            .collect();
        let filtered = |items: Listed| {
            items.map(|r| r.map(|items| items.into_iter().filter(|c| matches(c, &words)).collect()))
        };
        let (title, items): (String, Listed) = match kind {
            key if posthog_group(key).is_some() => (
                posthog_group(key).map_or("PostHog", |g| g.1).to_owned(),
                picker.posthog.clone(),
            ),
            key if key.starts_with("server:") => {
                let server = self.source_server(&key["server:".len()..]);
                let items = match &picker.server_search {
                    None if text.is_empty() => Some(Ok(vec![])),
                    None => None,
                    Some(Err(e)) => Some(Err(e.clone())),
                    Some(Ok(found)) if found.status == "ok" => Some(Ok(found.items.clone())),
                    Some(Ok(_)) => Some(Ok(vec![])),
                };
                (
                    server.map_or_else(|| "Connected app".into(), |s| s.name.clone()),
                    items,
                )
            }
            "github" => ("GitHub".into(), self.github_candidates(&words)),
            "topics" => (
                "Another topic".into(),
                filtered(Some(Ok(self.other_topics(topic)))),
            ),
            key => (
                self.provider(key)
                    .map_or_else(|| "Connection".into(), |p| p.name.clone()),
                filtered(
                    self.provider(key)
                        .and_then(|p| picker.listed.get(&p.id).cloned()),
                ),
            ),
        };
        let back = ui::icon_button("source-kind-back", Glyph::ChevronLeft, "Back").on_click(
            cx.listener(|s, _, _, cx| {
                s.source_picker.kind = None;
                s.content_scroll.set_offset(Point::default());
                cx.notify()
            }),
        );
        let body = self.source_group(topic, kind, items, &text, cx);
        let server_help = kind
            .strip_prefix("server:")
            .map(|host| self.server_help(host, &text, cx));
        ui::column()
            .child(
                ui::row()
                    .gap(px(6.))
                    .ml(px(-6.))
                    .pb(px(10.))
                    .child(back)
                    .child(
                        div()
                            .text_size(px(15.))
                            .font_weight(FontWeight::SEMIBOLD)
                            .child(title),
                    ),
            )
            .child(
                div().w_full().pb(px(12.)).child(
                    Input::new(&picker.query).aria_label("Search").prefix(
                        Icon::new(Glyph::Search)
                            .size(px(14.))
                            .text_color(rgb(ui::theme::color(ui::TERTIARY))),
                    ),
                ),
            )
            .when(!body.is_empty(), |col| col.child(group(body)))
            .children(server_help)
    }

    fn server_help(&self, host: &str, text: &str, cx: &Context<Self>) -> Div {
        use super::topic_pages::{chevron, nav_row};
        let name = self
            .source_server(host)
            .map_or_else(|| "this app".to_owned(), |s| s.name.clone());
        let found = match &self.source_picker.server_search {
            Some(Ok(found)) => Some(found),
            _ => None,
        };
        let status = found.map(|f| f.status.as_str()).unwrap_or("ok");
        let mut col = ui::column().gap(px(12.));
        if status == "needs_approval" {
            let allow_host = host.to_owned();
            col = col.child(group([ui::row()
                .w_full()
                .px(px(set::ROW_X))
                .py(px(12.))
                .gap(px(12.))
                .child(set::tile().child(ui::nav::glyph(Glyph::ShieldCheck, false)))
                .child(set::copy(
                    format!("Allow Meep to search {name}"),
                    format!(
                        "{name} asks before each search. Allow its {} tool to search as you type. You can change this in Settings → MCP servers.",
                        found.and_then(|f| f.tool.clone()).unwrap_or_default()
                    ),
                ))
                .child(
                    control("allow-server-search", if self.source_picker.allowing { "Allowing…" } else { "Allow" }, true, cx, move |s, w, cx| {
                        s.allow_server_search(allow_host.clone(), w, cx)
                    })
                    .disabled(self.source_picker.allowing),
                )
                .into_any_element()]));
        } else if status != "ok" {
            let reason = match status {
                "no_search" => format!("{name} has no search tool, so the agent looks for you."),
                "unreadable" => format!(
                    "{name} answered in a form Meep cannot list, so the agent looks for you."
                ),
                _ => found.map_or_else(String::new, |f| f.detail.clone()),
            };
            if !reason.is_empty() {
                col = col.child(source_note(reason));
            }
        }
        let show_agent = !matches!(status, "ok" | "needs_approval") || !text.is_empty();
        if show_agent {
            let ask = if text.is_empty() {
                format!("Link this source from {name}: ")
            } else {
                format!("Link this source from {name}: {text}")
            };
            col = col.child(group([nav_row("server-ask-agent")
                .child(set::tile().child(ui::nav::glyph(Glyph::Sparkles, false)))
                .child(set::copy(
                    if text.is_empty() {
                        "Ask the agent".to_owned()
                    } else {
                        format!("Ask the agent to find “{text}”")
                    },
                    format!("It searches {name} with all its tools"),
                ))
                .child(chevron())
                .on_click(cx.listener(move |s, _, w, cx| {
                    s.source_picker.topic = None;
                    s.github.picker = None;
                    s.ask_in_chat(&ask, w, cx)
                }))
                .into_any_element()]));
        }
        col
    }

    fn source_group(
        &self,
        topic: &Topic,
        key: &str,
        items: Listed,
        text: &str,
        cx: &Context<Self>,
    ) -> Vec<AnyElement> {
        let items = match items {
            None => return vec![source_note("Loading…").into_any_element()],
            Some(Err(e)) => return vec![source_note(e).into_any_element()],
            Some(Ok(items)) if items.is_empty() && key.starts_with("server:") => {
                let searched =
                    matches!(&self.source_picker.server_search, Some(Ok(f)) if f.status == "ok");
                return if text.is_empty() {
                    vec![source_note("Type what you are looking for.").into_any_element()]
                } else if searched {
                    vec![source_note(format!("Nothing matches “{text}”.")).into_any_element()]
                } else {
                    vec![]
                };
            }
            Some(Ok(items)) if items.is_empty() => {
                return match (key, text.is_empty()) {
                    (_, false) => {
                        vec![source_note(format!("Nothing matches “{text}”.")).into_any_element()]
                    }
                    (k, true) if posthog_group(k).is_some() => vec![
                        source_note(format!(
                            "There are no {} in this project yet.",
                            posthog_group(k).map_or("items", |g| g.1).to_lowercase()
                        ))
                        .into_any_element(),
                    ],
                    ("topics", true) => {
                        vec![source_note("There are no other topics yet.").into_any_element()]
                    }
                    ("github", true) => vec![
                        source_note("No repositories are shared with PostHog yet.")
                            .into_any_element(),
                    ],
                    _ => vec![
                        source_note("Nothing to link from this connection.").into_any_element(),
                    ],
                };
            }
            Some(Ok(items)) => items,
        };
        let open = self.source_picker.expanded.contains(key);
        let limit = if open || posthog_group(key).is_some() {
            usize::MAX
        } else {
            GROUP_ROWS
        };
        let mut rows: Vec<AnyElement> = items
            .iter()
            .take(limit)
            .map(|c| {
                self.source_row(topic, c, key.contains(','), cx)
                    .into_any_element()
            })
            .collect();
        let hidden = items.len().saturating_sub(limit);
        if hidden > 0 {
            let group = key.to_owned();
            rows.push(
                ui::row()
                    .id(SharedString::from(format!("source-more-{key}")))
                    .role(Role::Button)
                    .w_full()
                    .h(px(36.))
                    .px(px(set::ROW_X))
                    .gap(px(12.))
                    .text_size(px(13.))
                    .text_color(rgb(ui::theme::color(ui::SECONDARY)))
                    .cursor_pointer()
                    .hover(|s| {
                        s.bg(ui::ink(0x05))
                            .text_color(rgb(ui::theme::color(ui::INK)))
                    })
                    .child(div().size(px(32.)).flex_none())
                    .child(format!("Show {hidden} more"))
                    .on_click(cx.listener(move |s, _, _, cx| {
                        s.source_picker.expanded.insert(group.clone());
                        cx.notify()
                    }))
                    .into_any_element(),
            );
        }
        rows
    }

    fn source_row(
        &self,
        topic: &Topic,
        c: &meep_wire::SourceCandidate,
        mixed: bool,
        cx: &Context<Self>,
    ) -> Stateful<Div> {
        let id = topic.id;
        let existing = topic
            .context_sources
            .iter()
            .find(|w| w.connection == c.connection && w.kind == c.kind && w.key == c.key)
            .map(|w| w.id);
        let linked = existing.is_some();
        let caption = if mixed {
            let kind = super::overview::source_kind(&c.kind);
            if c.detail.is_empty() {
                kind
            } else {
                format!("{kind} · {}", c.detail)
            }
        } else {
            c.detail.clone()
        };
        let candidate = c.clone();
        ui::row()
            .id(SharedString::from(format!(
                "source-{}-{}-{}",
                c.connection, c.kind, c.key
            )))
            .role(Role::Button)
            .aria_label(SharedString::from(c.label.clone()))
            .w_full()
            .min_h(px(48.))
            .px(px(set::ROW_X))
            .py(px(6.))
            .gap(px(12.))
            .cursor_pointer()
            .hover(|s| s.bg(ui::ink(0x05)))
            .child(source_tile(&c.connection, &c.kind))
            .child(set::copy(c.label.clone(), caption))
            .child(
                div().flex_none().w(px(16.)).child(
                    Icon::new(if linked { Glyph::Check } else { Glyph::Plus })
                        .size(px(14.))
                        .text_color(rgb(ui::theme::color(if linked {
                            ui::INK
                        } else {
                            ui::TERTIARY
                        }))),
                ),
            )
            .on_click(cx.listener(move |s, _, _, cx| {
                match existing {
                    Some(source) => {
                        s.issue(id, Command::RemoveContextSource { source });
                    }
                    None => s.link_source(id, &candidate),
                }
                cx.notify()
            }))
    }
}

fn source_note(text: impl Into<SharedString>) -> Div {
    div()
        .w_full()
        .px(px(set::ROW_X))
        .py(px(8.))
        .text_size(px(12.5))
        .text_color(rgb(ui::theme::color(ui::SECONDARY)))
        .child(text.into())
}
