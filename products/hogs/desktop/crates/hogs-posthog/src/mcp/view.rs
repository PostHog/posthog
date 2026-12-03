//! Read-only data access for rendered workspace views.
use super::{Gateway, McpClient};
use crate::api::ProjectEndpoint;
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use serde_json::{Value, json};
use uuid::Uuid;

const NATIVE: &[&str] = &[
    "insights-list",
    "insight-get",
    "feature-flag-get-all",
    "feature-flag-get-definition",
    "event-definitions-list",
    "query-run",
    "execute-sql",
];
/// Whether a native PostHog tool is available to rendered views.
pub fn native_allowed(name: &str) -> bool {
    NATIVE.contains(&name.replace('_', "-").as_str())
}

/// Whether a call goes through the single `exec` tool to a read-only native tool,
/// as in `call --json execute-sql {...}`.
fn exec_allowed(tool: &str, args: &Value) -> bool {
    let Some(command) = args["command"].as_str().filter(|_| tool == "exec") else {
        return false;
    };
    let mut words = command.split_whitespace();
    words.next() == Some("call")
        && words
            .find(|w| !w.starts_with("--"))
            .is_some_and(native_allowed)
}

#[derive(Deserialize)]
struct TopicListArgs {
    limit: Option<u32>,
    offset: Option<u32>,
}

#[derive(Deserialize)]
struct TopicGetArgs {
    id: Uuid,
    result_path: Option<String>,
    offset: Option<u32>,
    workflow_server_id: Option<Uuid>,
}

fn split_word(value: &str) -> (&str, &str) {
    let value = value.trim();
    value.split_once(char::is_whitespace).unwrap_or((value, ""))
}

fn trim_call_flags(mut input: &str) -> &str {
    loop {
        let (word, rest) = split_word(input);
        if !matches!(word, "--json" | "--confirm") {
            return input.trim();
        }
        input = rest;
    }
}

fn hogs_topic_path(tool: &str, args: &Value) -> Result<Option<String>> {
    let is_exec = tool == "exec";
    let (tool, body) = if is_exec {
        let Some(command) = args["command"].as_str() else {
            return Ok(None);
        };
        let (verb, rest) = split_word(command);
        if verb != "call" {
            return Ok(None);
        }
        let (name, body) = split_word(trim_call_flags(rest));
        let mut body = trim_call_flags(body);
        while let Some((rest, "--json" | "--confirm")) = body.rsplit_once(char::is_whitespace) {
            body = rest.trim_end();
        }
        (name, body)
    } else {
        (tool, "")
    };
    let tool = tool.replace('_', "-");
    let list = match tool.as_str() {
        "hogs-topic-list" | "meep-topic-list" => true,
        "hogs-topic-get" | "meep-topic-get" => false,
        _ => return Ok(None),
    };
    let args = if is_exec && body.is_empty() {
        json!({})
    } else if !body.is_empty() {
        serde_json::from_str(body).context("Expected JSON arguments for the Hogs topic read")?
    } else {
        args.clone()
    };
    let mut query = url::form_urlencoded::Serializer::new(String::new());
    let path = if list {
        let args: TopicListArgs = serde_json::from_value(args)?;
        if let Some(limit) = args.limit {
            query.append_pair("limit", &limit.to_string());
        }
        if let Some(offset) = args.offset {
            query.append_pair("offset", &offset.to_string());
        }
        "topics/".to_owned()
    } else {
        let args: TopicGetArgs = serde_json::from_value(args)?;
        if let Some(path) = args.result_path {
            query.append_pair("result_path", &path);
        }
        if let Some(offset) = args.offset {
            query.append_pair("offset", &offset.to_string());
        }
        if let Some(server) = args.workflow_server_id {
            query.append_pair("workflow_server_id", &server.to_string());
        }
        format!("topics/{}/", args.id)
    };
    let query = query.finish();
    Ok(Some(if query.is_empty() {
        path
    } else {
        format!("{path}?{query}")
    }))
}

/// Execute a native or approved installation read under the signed-in account.
pub async fn read_source(
    client: McpClient,
    origin: &str,
    project: u64,
    token: &str,
    source: &str,
    tool: &str,
    args: &Value,
) -> Result<Value> {
    let result = if source.eq_ignore_ascii_case("posthog") {
        if let Some(path) = hogs_topic_path(tool, args)? {
            return ProjectEndpoint::new(origin, project, "hogs")?
                .get(token, &path)
                .await;
        }
        ensure!(
            native_allowed(tool) || exec_allowed(tool, args),
            "Unsupported PostHog read operation"
        );
        client
            .initialize(token)
            .await?
            .call(tool, args.clone())
            .await?
    } else {
        let id = source.parse::<Uuid>()?;
        let gateway = Gateway::new(origin, project)?;
        ensure!(
            gateway
                .available(token)
                .await?
                .iter()
                .any(|s| s.installation_id == id
                    && s.tools.iter().any(|t| t.name == tool
                        && t.approval_state == "approved"
                        && t.annotations["readOnlyHint"] == true)),
            "Read access unavailable for this tool"
        );
        gateway
            .call(
                token,
                id,
                tool,
                args.as_object().context("Expected arguments")?,
            )
            .await?
    };
    ensure!(!result.is_error, "PostHog declined the read operation");
    if let Some(value) = result.structured_content {
        return Ok(value);
    }
    if let Some(text) = result.content.first().and_then(|v| v["text"].as_str()) {
        return Ok(serde_json::from_str(text)
            .or_else(|_| toon_format::decode_strict(text))
            .unwrap_or_else(|_| json!(text)));
    }
    Ok(json!(result.content))
}
