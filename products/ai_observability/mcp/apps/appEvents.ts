// pinned: analytics event names. Renaming one breaks the insights built on it.
// Properties carry counts, kinds and modes only, never the customer's conversation content.
export const AI_APP_EVENTS = {
    traceViewed: 'mcp_ui_app_ai_trace_viewed',
    sessionViewed: 'mcp_ui_app_ai_session_viewed',
    fullViewOpened: 'mcp_ui_app_ai_full_view_opened',
    traceStepSelected: 'mcp_ui_app_ai_trace_step_selected',
    traceModeChanged: 'mcp_ui_app_ai_trace_mode_changed',
    traceStepTabChanged: 'mcp_ui_app_ai_trace_step_tab_changed',
    sessionTraceOpened: 'mcp_ui_app_ai_session_trace_opened',
    sessionBackClicked: 'mcp_ui_app_ai_session_back_clicked',
    sessionConversationOnlyToggled: 'mcp_ui_app_ai_session_conversation_only_toggled',
    sessionMoreTurnsLoaded: 'mcp_ui_app_ai_session_more_turns_loaded',
    sessionMessageExpanded: 'mcp_ui_app_ai_session_message_expanded',
    sessionToolCallExpanded: 'mcp_ui_app_ai_session_tool_call_expanded',
} as const
