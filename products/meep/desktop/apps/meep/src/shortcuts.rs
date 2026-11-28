pub(super) use meep_shell::shortcuts::*;

pub(super) const SEARCH: Shortcut = Shortcut::cmd("k");
pub(super) const NEW_TOPIC: Shortcut = Shortcut::cmd("n");
pub(super) const GO_BACK: Shortcut = Shortcut::cmd("[");
pub(super) const GO_FORWARD: Shortcut = Shortcut::cmd("]");
pub(super) const OVERVIEW: Shortcut = Shortcut::cmd("o").control();
pub(super) const TASK_BOARD: Shortcut = Shortcut::cmd("b");
pub(super) const NEW_TASK: Shortcut = Shortcut::key("c");
