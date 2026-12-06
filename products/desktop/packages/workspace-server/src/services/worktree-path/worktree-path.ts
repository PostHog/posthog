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
 * Returns the app-owned `<base>/<name>` folder that holds a worktree at
 * `<base>/<name>/<repo>`, or null for any other path. Adopted worktrees keep
 * their own location, so their parent folder belongs to the user.
 */
export function getManagedWorktreeContainer(
  worktreeBasePath: string,
  folderPath: string,
  worktreePath: string,
): string | null {
  const resolvedWorktreePath = path.resolve(worktreePath);
  const container = path.dirname(resolvedWorktreePath);
  const resolvedFolderPath = path.resolve(folderPath);

  if (path.basename(resolvedWorktreePath) !== path.basename(folderPath)) {
    return null;
  }
  if (path.dirname(container) !== path.resolve(worktreeBasePath)) return null;
  if (
    resolvedFolderPath === container ||
    resolvedFolderPath.startsWith(container + path.sep)
  ) {
    return null;
  }
  return container;
}
