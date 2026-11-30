use super::*;
use meep_shell::settings::{self as set, Tone, group, section};
use meep_ui::gpui_kit::component::Disableable;

#[derive(Default)]
pub(super) struct Github {
    pub data: Option<backend::GithubAccount>,
    pub busy: bool,
    pub failed: bool,
    refresh_requested: bool,
    browser_open: bool,
    pub picker: Option<TopicId>,
}

fn github_tile() -> Div {
    set::logo_tile().child(meep_render::brands::logo("github", 16.))
}

fn account_row(title: impl Into<SharedString>, detail: &str, trailing: impl IntoElement) -> Div {
    ui::row()
        .w_full()
        .min_h(px(60.))
        .px(px(set::ROW_X))
        .py(px(12.))
        .gap(px(12.))
        .child(github_tile())
        .child(set::copy(title, detail.to_owned()).min_w(px(64.)))
        .child(div().flex_none().child(trailing))
}

impl Desktop {
    pub(super) fn refresh_github(&mut self, w: &Window, cx: &mut Context<Self>) {
        if self.identity.is_none() {
            return;
        }
        if self.github.busy {
            self.github.refresh_requested = true;
            return;
        }
        self.github.busy = true;
        let backend = self.backend.clone();
        let repositories = self.github.picker.is_some();
        self.job(
            async move { backend.github_account(repositories).await },
            w,
            cx,
            |s, result, w, cx| {
                s.github.busy = false;
                if s.identity.is_none() {
                    return;
                }
                if std::mem::take(&mut s.github.refresh_requested) {
                    s.refresh_github(w, cx);
                    return;
                }
                match result {
                    Ok(data) => {
                        s.github.failed = false;
                        s.github.data = Some(data);
                    }
                    Err(_) => {
                        s.github.failed = true;
                        s.github.data = None;
                    }
                }
            },
        );
    }

    pub(super) fn github_return(&mut self, w: &Window, cx: &mut Context<Self>) {
        if self.github.browser_open {
            self.github.browser_open = false;
            self.refresh_github(w, cx);
        }
    }

    fn open_github_settings(&mut self, cx: &mut Context<Self>) {
        if let Some(identity) = &self.identity {
            self.github.picker = None;
            self.github.browser_open = true;
            cx.open_url(&identity.github_settings_url());
        }
    }

    fn checking_github(&self) -> bool {
        self.github.busy && self.github.data.is_none()
    }

    pub(super) fn github_settings(&self, cx: &Context<Self>) -> Div {
        let data = self.github.data.as_ref();
        let connected = data.is_some_and(|d| !d.accounts.is_empty());
        let waiting = self.github.browser_open;
        let action = (!self.checking_github() && !self.github.failed).then(|| {
            let label = match (waiting, connected) {
                (true, _) => "Waiting for PostHog…",
                (false, true) => "Manage in PostHog",
                (false, false) => "Connect GitHub",
            };
            control(
                "github-connect",
                label,
                !connected && !waiting,
                cx,
                |s, _, cx| s.open_github_settings(cx),
            )
            .disabled(waiting)
            .into_any_element()
        });
        let mut rows = Vec::new();
        if self.checking_github() {
            rows.push(account_row("Checking GitHub…", "", div()));
        } else if self.github.failed {
            rows.push(account_row(
                "Couldn’t check GitHub",
                "PostHog didn’t answer. Your connection is unchanged.",
                control("github-retry", "Try again", false, cx, |s, w, cx| {
                    s.refresh_github(w, cx)
                }),
            ));
        } else if let Some(data) = data {
            for login in &data.accounts {
                rows.push(account_row(
                    login.clone(),
                    "Topics can read the repositories it shares",
                    set::status("Connected", Tone::Positive),
                ));
            }
            if data.needs_reconnect {
                rows.push(account_row(
                    "Connection expired",
                    "Reconnect in PostHog to restore repository access.",
                    control("github-reconnect", "Reconnect", false, cx, |s, _, cx| {
                        s.open_github_settings(cx)
                    }),
                ));
            }
            if data.pending {
                rows.push(account_row(
                    "Waiting for approval",
                    "An organization owner must approve the PostHog app on GitHub.",
                    set::status("Pending", Tone::Warning),
                ));
            }
            if rows.is_empty() {
                rows.push(account_row(
                    "No GitHub account linked",
                    "Connect one so topics can read a repository.",
                    div(),
                ));
            }
        }
        ui::column()
            .child(section(
                "GitHub",
                "Your GitHub account, for repository context in every topic.",
                action,
                false,
            ))
            .child(group(rows.into_iter().map(IntoElement::into_any_element)))
            .when(waiting, |col| {
                col.child(set::note("Finish in your browser, then come back to Meep."))
            })
    }
}
