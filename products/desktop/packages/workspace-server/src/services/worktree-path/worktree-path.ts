import * as fs from "node:fs";
import path from "node:path";

/**
 * Resolves a worktree's on-disk path. Prefers the current layout
 * (`<base>/<name>/<repo>`) and falls back to the legacy `<base>/<repo>/<name>`.
 * Checks disk rather than the name: names are now slugs, not numbers.
 */
export function deriveWorktreePath(
  worktreeBasePath: string,
  folderPath: string,
  worktreeName: string,
): string {
  const repoName = path.basename(folderPath);

  const newFormatPath = path.join(worktreeBasePath, worktreeName, repoName);
  const legacyFormatPath = path.join(worktreeBasePath, repoName, worktreeName);

  if (fs.existsSync(newFormatPath)) return newFormatPath;
  if (fs.existsSync(legacyFormatPath)) return legacyFormatPath;
  return newFormatPath;
}

/**
 * Returns the dedicated per-worktree container (`<base>/<name>`) for an
 * app-managed worktree in the current `<base>/<name>/<repo>` layout, or null
 * for external checkouts and the shared legacy `<base>/<repo>/<name>` layout.
 */
export function getManagedWorktreeParentDir(
  worktreePath: string,
  worktreeBasePath: string,
  folderPath: string,
): string | null {
  const base = path.resolve(worktreeBasePath);
  const relative = path.relative(base, path.resolve(worktreePath));

  if (path.isAbsolute(relative)) return null;

  const parts = relative.split(path.sep);
  if (parts.length !== 2 || parts.some((part) => !part || part === "..")) {
    return null;
  }

  const [worktreeName, worktreeRepoName] = parts as [string, string];
  const repoName = path.basename(path.resolve(folderPath));

  // `<base>/<repo>/<repo>` is ambiguous with the shared legacy folder, so let
  // WorktreeManager's non-recursive parent cleanup handle it.
  if (worktreeRepoName !== repoName || worktreeName === repoName) {
    return null;
  }

  return path.join(base, worktreeName);
}
