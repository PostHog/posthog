//! Agent transcript data, without a harness or transport.
use serde::{Deserialize, Serialize};

/// A selection in a particular revision of a view.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ElementReference {
    /// Identifier of this selection.
    pub id: String,
    /// View containing the selected element.
    pub view_id: String,
    /// Revision visible when the selection was made.
    pub revision: String,
    /// Identifier assigned to the element by the view.
    pub element_id: String,
    /// Display label captured with the selection.
    pub label: String,
    /// Role of the selected element.
    pub role: String,
    /// Source file for the selected element, when available.
    pub source_file: Option<String>,
    /// Line in the source file, when available.
    pub source_line: Option<u32>,
    /// Logical pixels relative to the selected view, not screen coordinates.
    pub bounds: [f32; 4],
    /// Message attached to the selection.
    pub comment: String,
    /// Whether the selection belongs to an earlier revision.
    #[serde(default)]
    pub stale: bool,
}
/// Metadata for a file sent with a message.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct MessageAttachment {
    /// Attachment identifier.
    pub id: String,
    /// Display filename.
    pub name: String,
    /// Media type supplied by the host.
    pub mime_type: String,
    /// File size in bytes.
    pub bytes: usize,
}
/// One user or agent turn in a conversation.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct AgentMessage {
    /// Author role, such as `user` or `assistant`.
    pub role: String,
    /// Display name of the responding agent, when known.
    #[serde(default)]
    pub agent_name: String,
    /// Message body or plain-text summary of a structured turn.
    pub text: String,
    /// Ordered content and tool calls in the turn.
    #[serde(default)]
    pub blocks: Vec<SessionBlock>,
    /// View selections included by the sender.
    #[serde(default)]
    pub references: Vec<ElementReference>,
    /// Files included by the sender.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub attachments: Vec<MessageAttachment>,
    /// When the message was sent or the reply began, in Unix milliseconds.
    /// Zero for messages saved before timestamps were kept.
    #[serde(default)]
    pub created_at: i64,
}
/// One piece of text, reasoning, or tool activity within a turn.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct SessionBlock {
    /// Block identifier.
    pub id: String,
    /// Content kind, such as `text`, `thinking`, or `tool`.
    pub kind: String,
    /// Block text or tool name.
    pub text: String,
    /// Optional service identity for a tool row, separate from its authored title.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub app: Option<String>,
    /// Execution state for an activity block.
    #[serde(default)]
    pub status: String,
    /// Tool input as presented to the reader.
    #[serde(default)]
    pub input: String,
    /// Tool result as presented to the reader.
    #[serde(default)]
    pub output: String,
}
