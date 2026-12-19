import type { LocalTool, LocalToolCtx, LocalToolGateMeta } from "./registry";
import { cloneRepoTool } from "./tools/clone-repo";
import { finishTool } from "./tools/finish";
import { ghStackTool } from "./tools/gh-stack";
import { gitlabMergeRequestTool } from "./tools/gitlab-merge-request";
import { listReposTool } from "./tools/list-repos";
import { reportActivityTool } from "./tools/report-activity";
import { showActionsTool } from "./tools/show-actions";
import { signedCommitTool } from "./tools/signed-commit";
import { signedMergeTool } from "./tools/signed-merge";
import { signedRewriteTool } from "./tools/signed-rewrite";
import { speakTool } from "./tools/speak";
import { taskSummaryUpdateTool } from "./tools/task-summary-update";
import { uploadArtifactTool } from "./tools/upload-artifact";

export {
  LOCAL_TOOLS_MCP_NAME,
  type LocalTool,
  type LocalToolCtx,
  type LocalToolGateMeta,
  qualifiedLocalToolName,
} from "./registry";

/** Every tool the general local MCP server can expose. Add new tools here. */
export const LOCAL_TOOLS: LocalTool[] = [
  signedCommitTool,
  signedMergeTool,
  signedRewriteTool,
  ghStackTool,
  gitlabMergeRequestTool,
  listReposTool,
  cloneRepoTool,
  speakTool,
  showActionsTool,
  uploadArtifactTool,
  reportActivityTool,
  taskSummaryUpdateTool,
  finishTool,
];

/** The tools that run no commands and touch no file the model can name. */
const TOOL_ONLY_LOCAL_TOOLS: ReadonlySet<LocalTool> = new Set([
  speakTool,
  showActionsTool,
  reportActivityTool,
  taskSummaryUpdateTool,
  finishTool,
]);

/** Tools whose gate passes for the given context — the set to actually expose. */
export function enabledLocalTools(
  ctx: LocalToolCtx,
  meta: LocalToolGateMeta | undefined,
): LocalTool[] {
  return LOCAL_TOOLS.filter(
    (t) =>
      (!meta?.toolOnly || TOOL_ONLY_LOCAL_TOOLS.has(t)) &&
      t.isEnabled(ctx, meta),
  );
}
