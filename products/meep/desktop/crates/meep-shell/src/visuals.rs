use meep_protocol::sessions::{AgentMessage, SessionBlock};
use serde_json::Value;

#[derive(Clone, Debug, PartialEq)]
pub struct TurnVisual {
    pub id: String,
    pub title: String,
    pub detail: String,
    pub app: String,
    pub server: String,
    pub resource_uri: String,
    pub input: Value,
    pub result: Value,
    pub url: Option<String>,
}

fn json(text: &str) -> Option<Value> {
    match serde_json::from_str(text.trim()).ok()? {
        Value::String(inner) => serde_json::from_str(&inner).ok(),
        value => Some(value),
    }
}

pub fn visual_result(block: &SessionBlock) -> Option<(String, Value)> {
    if block.kind != "tool" || block.status != "completed" || !block.output.contains("resourceUri")
    {
        return None;
    }
    let result = json(&block.output)?;
    let meta = &result["_meta"];
    let uri = meta
        .pointer("/ui/resourceUri")
        .or_else(|| meta.get("ui/resourceUri"))
        .and_then(Value::as_str)
        .filter(|uri| uri.starts_with("ui://"))?
        .to_owned();
    Some((uri, result))
}

fn words(name: &str) -> String {
    let spaced = name.replace(['-', '_'], " ");
    let mut chars = spaced.trim().chars();
    chars
        .next()
        .map(|c| c.to_uppercase().chain(chars).collect())
        .unwrap_or_default()
}

fn tool_name(block: &SessionBlock, input: &Value) -> String {
    if let Some(command) = input["command"].as_str() {
        let mut parts = command.split_whitespace();
        if parts.next() == Some("call")
            && let Some(name) = parts.find(|w| !w.starts_with("--"))
        {
            return name.to_owned();
        }
    }
    let name = block.text.rsplit(['.', '/']).next().unwrap_or(&block.text);
    name.rsplit("__").next().unwrap_or(name).to_owned()
}

fn call_arguments(input: &Value) -> Value {
    input["command"]
        .as_str()
        .and_then(|c| c.find('{').map(|i| &c[i..]))
        .and_then(|args| serde_json::from_str(args).ok())
        .unwrap_or_else(|| input.clone())
}

fn detail(input: &Value) -> String {
    let args = call_arguments(input);
    let series = args
        .pointer("/series")
        .or_else(|| args.pointer("/query/series"))
        .or_else(|| args.pointer("/source/series"))
        .and_then(Value::as_array);
    if let Some(series) = series {
        let names: Vec<String> = series
            .iter()
            .filter_map(|s| {
                let name = ["custom_name", "name", "event"]
                    .iter()
                    .find_map(|k| s[*k].as_str().filter(|v| !v.is_empty()))?;
                let name = name.trim_start_matches('$').replace('_', " ");
                Some(match s["math"].as_str() {
                    Some("dau") => format!("{name}, unique users"),
                    Some("weekly_active") => format!("{name}, weekly active"),
                    Some("monthly_active") => format!("{name}, monthly active"),
                    _ => name,
                })
            })
            .collect();
        if !names.is_empty() {
            return names.join(" · ");
        }
    }
    ["name", "title", "query", "search"]
        .iter()
        .find_map(|k| args[*k].as_str())
        .map(|v| v.chars().take(80).collect())
        .unwrap_or_default()
}

pub fn turn_visuals(message: &AgentMessage) -> Vec<TurnVisual> {
    let mut out: Vec<TurnVisual> = vec![];
    for block in &message.blocks {
        let Some((uri, result)) = visual_result(block) else {
            continue;
        };
        let input = json(&block.input).unwrap_or(Value::Null);
        let page = uri.rsplit('/').next().unwrap_or(&uri);
        let server = uri
            .trim_start_matches("ui://")
            .split('/')
            .next()
            .unwrap_or_default();
        let url = [
            "/_meta/com.posthog.mcp~1app_data/_posthogUrl",
            "/structuredContent/_posthogUrl",
        ]
        .iter()
        .find_map(|p| result.pointer(p).and_then(Value::as_str))
        .filter(|u| u.starts_with("https://") || u.starts_with("http://"))
        .map(str::to_owned);
        let visual = TurnVisual {
            id: block.id.clone(),
            title: words(&tool_name(block, &input)),
            detail: detail(&input),
            app: words(page.trim_end_matches(".html")),
            server: if server.eq_ignore_ascii_case("posthog") {
                "PostHog".into()
            } else {
                words(server)
            },
            resource_uri: uri,
            input,
            result,
            url,
        };
        out.retain(|v| !(v.resource_uri == visual.resource_uri && v.input == visual.input));
        out.push(visual);
    }
    out
}

pub fn answer_visuals(messages: &[AgentMessage], ask: &str) -> Vec<TurnVisual> {
    let ask = ask.trim();
    let asked = |m: &AgentMessage| m.role == "user" && !ask.is_empty() && m.text.contains(ask);
    let start = messages
        .iter()
        .rposition(asked)
        .or_else(|| messages.iter().rposition(|m| m.role == "user"))
        .map_or(0, |i| i + 1);
    let blocks = messages[start..]
        .iter()
        .take_while(|m| m.role != "user")
        .flat_map(|m| m.blocks.iter().cloned())
        .collect();
    turn_visuals(&AgentMessage {
        role: "assistant".into(),
        blocks,
        ..Default::default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn tool(id: &str, command: &str, output: Value) -> SessionBlock {
        SessionBlock {
            id: id.into(),
            kind: "tool".into(),
            text: "mcp__posthog__exec".into(),
            app: None,
            status: "completed".into(),
            input: serde_json::to_string_pretty(&json!({ "command": command })).unwrap(),
            output: serde_json::to_string_pretty(&output).unwrap(),
        }
    }

    #[test]
    fn a_turn_keeps_app_results_and_the_latest_of_a_repeated_call() {
        let ui = |n: i64| {
            json!({"content": [{"type": "text", "text": "ok"}], "structuredContent": {"n": n},
                "_meta": {"ui": {"resourceUri": "ui://posthog/query-results.html"},
                    "com.posthog.mcp/app_data": {"_posthogUrl": "https://example.com/insights/new"}}})
        };
        let trends = "call query-trends {\"series\":[]}";
        let message = AgentMessage {
            role: "assistant".into(),
            blocks: vec![
                tool("a", trends, ui(1)),
                tool(
                    "b",
                    "call event-definitions-list {}",
                    json!({"content": []}),
                ),
                tool(
                    "c",
                    "call --json execute-sql {}",
                    json!({"_meta": {"ui/resourceUri": "ui://posthog/query-results.html"}}),
                ),
                tool("d", trends, ui(2)),
            ],
            ..Default::default()
        };
        let visuals = turn_visuals(&message);
        let ids: Vec<&str> = visuals.iter().map(|v| v.id.as_str()).collect();
        assert_eq!(ids, ["c", "d"]);
        assert_eq!(visuals[0].title, "Execute sql");
        assert_eq!(visuals[1].title, "Query trends");
        assert_eq!(visuals[1].app, "Query results");
        assert_eq!(visuals[1].detail, "");
        assert_eq!(visuals[1].server, "PostHog");
        assert_eq!(visuals[1].result["structuredContent"]["n"], 2);
        assert_eq!(
            visuals[1].url.as_deref(),
            Some("https://example.com/insights/new")
        );
        assert_eq!(visuals[0].url, None);
    }
}
