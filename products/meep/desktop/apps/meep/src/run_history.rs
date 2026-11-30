use super::*;
use meep_ui::gpui_kit::component::Icon;
use meep_wire::{WorkflowRun, WorkflowStep};

struct Output<'a> {
    path: &'a str,
    title: String,
    kind: &'a str,
    order: (u64, usize, u64),
}

fn outputs<'a>(
    workflow: &str,
    run: &str,
    graph: &'a [WorkflowStep],
    files: &'a [String],
) -> Vec<Output<'a>> {
    let prefix = format!("Routine results/{workflow}/{run}/");
    let namespace = Uuid::parse_str(workflow).ok();
    let steps: BTreeMap<_, _> = graph
        .iter()
        .enumerate()
        .filter_map(|(index, step)| {
            let key = Uuid::new_v5(&namespace?, step.id.as_bytes())
                .simple()
                .to_string();
            Some((key[..8].to_owned(), (index, step)))
        })
        .collect();
    let mut rows = Vec::new();
    for path in files {
        let Some(name) = path.strip_prefix(&prefix) else {
            continue;
        };
        let stem = name.rsplit_once('.').map_or(name, |(stem, _)| stem);
        let (visit, rest) = stem.split_once('-').unwrap_or(("", stem));
        let (label, hash) = rest.rsplit_once('-').unwrap_or((rest, ""));
        let (visit, retry) = visit.split_once(".r").unwrap_or((visit, "0"));
        let step = steps.get(hash);
        let title = step
            .map(|(_, s)| s.name.clone())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| {
                let words = label.replace('-', " ");
                let mut chars = words.chars();
                chars
                    .next()
                    .map(|first| first.to_uppercase().collect::<String>() + chars.as_str())
                    .unwrap_or_else(|| name.to_owned())
            });
        rows.push(Output {
            path,
            title,
            kind: step.map_or("", |(_, s)| &s.kind),
            order: (
                visit.parse().unwrap_or(u64::MAX),
                step.map_or(usize::MAX, |(index, _)| *index),
                retry.parse().unwrap_or(0),
            ),
        });
    }
    rows.sort_by_key(|row| row.order);
    rows
}

pub(super) fn run_header(run: &WorkflowRun, open: bool, button: Button) -> Button {
    let label = super::pages::run_label(&run.status);
    let color = super::pages::run_color(&run.status);
    let status_icon = match label {
        "Completed" => Glyph::CircleCheck,
        "Failed" => Glyph::CircleX,
        "Running" => Glyph::Play,
        "Canceled" => Glyph::X,
        _ => Glyph::Clock,
    };
    let when = run.at.map(|at| {
        at.with_timezone(&chrono::Local)
            .format("%b %-d, %H:%M")
            .to_string()
    });
    let has_time = when.is_some() || run.duration_ms.is_some();
    let action = if open { "Collapse" } else { "Expand" };
    let description = format!(
        "{action} run, {label}{}",
        when.as_ref()
            .map(|time| format!(", {time}"))
            .unwrap_or_default()
    );
    let header = ui::row()
        .w_full()
        .child(
            Icon::new(if open {
                Glyph::ChevronDown
            } else {
                Glyph::ChevronRight
            })
            .size(px(13.))
            .text_color(rgb(ui::theme::color(ui::SECONDARY))),
        )
        .flex_wrap()
        .gap(px(8.))
        .children(when.map(|text| div().font_weight(FontWeight::MEDIUM).child(text)))
        .children(run.duration_ms.map(|ms| {
            ui::caption(if ms < 1000 {
                format!("{ms} ms")
            } else {
                format!("{:.1} s", ms as f64 / 1000.)
            })
        }))
        .when(has_time, |row| row.child(div().flex_1()))
        .child(
            ui::row()
                .gap(px(5.))
                .rounded_full()
                .px(px(7.))
                .py(px(1.))
                .bg(rgb(color).opacity(0.09))
                .child(Icon::new(status_icon).size(px(12.)).text_color(rgb(color)))
                .child(ui::caption(label).text_color(rgb(color))),
        );
    button
        .accessibility_label(description)
        .h(px(30.))
        .px(px(4.))
        .child(header)
}

pub(super) fn run_body(
    run: &WorkflowRun,
    workflow: &str,
    invocation: Option<Uuid>,
    graph: &[WorkflowStep],
    files: &[String],
    open_result: impl Fn(String) -> Button,
    copy_result: impl Fn(&str) -> Option<Button>,
) -> Div {
    let label = super::pages::run_label(&run.status);
    let mut entry = ui::column().gap_0().pl(px(16.));
    if let Some(message) = run
        .result
        .as_ref()
        .filter(|s| !s.is_empty() && !s.eq_ignore_ascii_case(label))
    {
        entry = entry.child(ui::caption(message.clone()).whitespace_normal());
    }
    let rows = invocation
        .map(|id| outputs(workflow, &id.to_string(), graph, files))
        .unwrap_or_default();
    if rows.is_empty()
        && run
            .result
            .as_deref()
            .is_none_or(|s| s.is_empty() || s.eq_ignore_ascii_case(label))
    {
        return entry.child(ui::caption("No saved step outputs yet."));
    }
    let count = rows.len();
    for (index, output) in rows.into_iter().enumerate() {
        let (glyph, foreground) = match output.kind {
            "trigger" => (Glyph::Play, ui::SECONDARY),
            "exit" => (Glyph::Flag, ui::SECONDARY),
            _ => (Glyph::FileText, ui::INK),
        };
        let rail = div()
            .relative()
            .w(px(18.))
            .h(px(30.))
            .flex_none()
            .flex()
            .items_center()
            .justify_center()
            .when(index > 0, |r| {
                r.child(
                    div()
                        .absolute()
                        .top_0()
                        .left(px(8.5))
                        .h(px(7.))
                        .w(px(1.))
                        .bg(ui::ink(0x25)),
                )
            })
            .when(index + 1 < count, |r| {
                r.child(
                    div()
                        .absolute()
                        .bottom_0()
                        .left(px(8.5))
                        .h(px(7.))
                        .w(px(1.))
                        .bg(ui::ink(0x25)),
                )
            })
            .child(
                Icon::new(glyph)
                    .size(px(13.))
                    .text_color(rgb(ui::theme::color(ui::SECONDARY))),
            );
        let body = ui::row()
            .w_full()
            .gap(px(9.))
            .child(rail)
            .child(
                div()
                    .min_w_0()
                    .flex_1()
                    .truncate()
                    .text_color(rgb(ui::theme::color(foreground)))
                    .font_weight(if foreground == ui::INK {
                        FontWeight::MEDIUM
                    } else {
                        FontWeight::NORMAL
                    })
                    .child(output.title.clone()),
            )
            .child(super::topic_pages::chevron());
        let button = open_result(output.path.to_owned())
            .accessibility_label(format!("Open result for {}", output.title))
            .flex_1()
            .h(px(30.))
            .px(px(4.))
            .rounded(px(5.))
            .child(body);
        entry = entry.child(ui::row().child(button).children(copy_result(output.path)));
    }
    entry
}

#[cfg(test)]
mod tests {
    use super::{Uuid, WorkflowStep, outputs};

    #[test]
    fn saved_outputs_keep_workflow_names_and_execution_order() {
        let workflow = Uuid::nil().to_string();
        let graph = [("start", "Manual"), ("fetch", "Look up API changes")].map(|(id, name)| {
            WorkflowStep {
                id: id.into(),
                kind: "function".into(),
                name: name.into(),
                detail: None,
                branch: None,
                depth: 0,
                counts: None,
            }
        });
        let files = [
            "run/10-retired-step-00000000.md",
            "run/2-look-up-api-changes-508d5212.json",
            "run/2-manual-4f23094e.json",
            "other/0-manual-4f23094e.json",
        ]
        .map(|suffix| format!("Routine results/{workflow}/{suffix}"));
        let rows = outputs(&workflow, "run", &graph, &files);
        assert_eq!(
            rows.iter()
                .map(|row| row.title.as_str())
                .collect::<Vec<_>>(),
            ["Manual", "Look up API changes", "Retired step"]
        );
        assert_eq!(rows[1].path, files[1]);
    }
}
