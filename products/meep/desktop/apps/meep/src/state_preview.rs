use super::*;

#[derive(Clone, Copy, Default, PartialEq, Eq)]
pub(super) enum Scene {
    #[default]
    Opening,
    Reply,
    View,
    Error,
    RoutineLoading,
    RoutineSlow,
    RoutineFailed,
}

impl Host {
    pub(super) fn preview_states(&self, cx: &mut Context<Self>) -> AnyElement {
        let prompt = "Summarize this week’s activity.";
        let body = match self.preview {
            Scene::Opening | Scene::Error => self.opening_screen(cx),
            Scene::View => views::building(Some((prompt, &meep_wire::views::Stage::Starting)))
                .into_any_element(),
            Scene::Reply => ui::column()
                .size_full()
                .items_center()
                .justify_center()
                .child(
                    ui::column()
                        .w(px(390.))
                        .gap(px(18.))
                        .child(
                            ui::row().justify_end().child(
                                div()
                                    .rounded(px(12.))
                                    .bg(ui::ink(12))
                                    .px(px(12.))
                                    .py(px(7.))
                                    .child(prompt),
                            ),
                        )
                        .child(meep_shell::transcript::pending_reply()),
                )
                .into_any_element(),
            Scene::RoutineLoading | Scene::RoutineSlow | Scene::RoutineFailed => {
                let head = ui::column().gap(px(6.)).child(
                    div()
                        .text_size(px(18.))
                        .font_weight(FontWeight::SEMIBOLD)
                        .child("Workshop reading list"),
                );
                let head = head.child(ui::caption("Manual"));
                let head = ui::column().child(head).child(
                    ui::row()
                        .pt(px(12.))
                        .child(ui::button("run-now", "Run now")),
                );
                let last_run = Some(chrono::Utc::now() - chrono::Duration::hours(3));
                let mut panel = ui::column().gap(px(22.)).w(px(720.)).child(head);
                panel = match self.preview {
                    Scene::RoutineFailed => panel.child(pages::workflow_unavailable(
                        "Meep can't reach PostHog right now.",
                        ui::button("retry-workflow", "Try again"),
                    )),
                    scene => panel.children(pages::workflow_loading(
                        last_run,
                        scene == Scene::RoutineSlow,
                        cx.reduce_motion(),
                    )),
                };
                ui::column()
                    .size_full()
                    .items_center()
                    .pt(px(48.))
                    .child(panel)
                    .into_any_element()
            }
        };
        let mut buttons = ui::row().justify_center().gap(px(6.)).py(px(12.));
        for (scene, label) in [
            (Scene::Opening, "Opening workspace"),
            (Scene::Reply, "Chat reply"),
            (Scene::View, "Building a view"),
            (Scene::Error, "Connection error"),
            (Scene::RoutineLoading, "Routine loading"),
            (Scene::RoutineSlow, "Routine still waiting"),
            (Scene::RoutineFailed, "Routine error"),
        ] {
            let button = if scene == self.preview {
                ui::primary_button(label, label)
            } else {
                ui::button(label, label)
            };
            buttons = buttons.child(button.on_click(cx.listener(move |s, _, _, cx| {
                s.preview = scene;
                s.error = (scene == Scene::Error).then(|| "Could not connect to PostHog.".into());
                cx.notify();
            })));
        }
        let dark = ui::theme::is_dark();
        buttons = buttons.child(
            ui::button(
                "preview-theme",
                if dark { "Light mode" } else { "Dark mode" },
            )
            .on_click(cx.listener(move |_, _, _, cx| {
                meep_shell::appearance::set_palette(
                    if dark {
                        meep_ui::design::LIGHT
                    } else {
                        meep_ui::design::GRAPHITE
                    },
                    cx,
                );
                cx.notify();
            })),
        );
        ui::page()
            .child(div().flex_1().min_h_0().child(body))
            .child(buttons)
            .into_any_element()
    }
}
