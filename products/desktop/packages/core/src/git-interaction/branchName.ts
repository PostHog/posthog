export function sanitizeBranchName(input: string): string {
  return input.replace(/ /g, "-");
}

export function validateBranchName(name: string): string | null {
  if (name === "") return null;

  // biome-ignore lint/suspicious/noControlCharactersInRegex: intentionally matching ASCII control characters forbidden by git
  if (/[\x00-\x1f\x7f]/.test(name)) {
    return "Branch name cannot contain control characters.";
  }

  if (name.includes("..")) {
    return 'Branch name cannot contain "..".';
  }

  if (/[~^:?*[\]\\]/.test(name)) {
    return "Branch name cannot contain ~, ^, :, ?, *, [, ], or \\.";
  }

  if (name.includes(" ")) {
    return "Branch name cannot contain spaces.";
  }

  if (name.startsWith(".") || name.endsWith(".")) {
    return "Branch name cannot start or end with a dot.";
  }

  if (name.endsWith(".lock")) {
    return 'Branch name cannot end with ".lock".';
  }

  if (name.includes("@{")) {
    return 'Branch name cannot contain "@{".';
  }

  if (name === "@") {
    return 'Branch name cannot be "@".';
  }

  if (name.includes("//")) {
    return 'Branch name cannot contain "//".';
  }

  const components = name.split("/");
  for (const component of components) {
    if (component.startsWith(".") || component.endsWith(".")) {
      return "Path components cannot start or end with a dot.";
    }
  }

  return null;
}

/**
 * A branch prefix as the settings store holds it: "" for none, otherwise a
 * name ending in "/". Spaces become dashes as in `sanitizeBranchName`, and
 * slashes at either end are trimmed before the one separator is added.
 */
export function normalizeBranchPrefix(input: string): string {
  const name = sanitizeBranchName(input.trim()).replace(/^\/+|\/+$/g, "");
  return name ? `${name}/` : "";
}

/**
 * Why git would refuse branches under a normalized prefix, or null when it
 * would take them: a prefix only has to work with a name after it. Git also
 * refuses any branch name that starts with "-", which `validateBranchName`
 * does not check.
 */
export function validateBranchPrefix(prefix: string): string | null {
  if (prefix === "") return null;
  if (prefix.startsWith("-")) return 'Branch name cannot start with "-".';
  return validateBranchName(`${prefix}x`);
}

export function deriveBranchName(
  title: string,
  fallbackId: string,
  prefix: string,
): string {
  const slug = title
    .toLowerCase()
    .trim()
    .replace(/[^a-z0-9-]+/g, "-")
    .replace(/-{2,}/g, "-")
    .replace(/^-|-$/g, "")
    .slice(0, 60)
    .replace(/-$/, "");

  if (!slug) return `${prefix}task-${fallbackId}`;
  return `${prefix}${slug}`;
}

export function suggestBranchName(
  title: string,
  fallbackId: string,
  existingBranches: string[],
  prefix: string,
): string {
  const base = deriveBranchName(title, fallbackId, prefix);

  if (!existingBranches.includes(base)) return base;

  let n = 2;
  while (existingBranches.includes(`${base}-${n}`)) n++;
  return `${base}-${n}`;
}
