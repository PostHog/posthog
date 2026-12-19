import { describe, expect, it } from "vitest";
import {
  normalizeBranchPrefix,
  sanitizeBranchName,
  suggestBranchName,
  validateBranchName,
  validateBranchPrefix,
} from "./branchName";

describe("sanitizeBranchName", () => {
  it("replaces spaces with dashes", () => {
    expect(sanitizeBranchName("my new branch")).toBe("my-new-branch");
  });

  it("replaces multiple consecutive spaces", () => {
    expect(sanitizeBranchName("a  b   c")).toBe("a--b---c");
  });

  it("returns the same string when there are no spaces", () => {
    expect(sanitizeBranchName("feature/foo-bar")).toBe("feature/foo-bar");
  });

  it("handles empty string", () => {
    expect(sanitizeBranchName("")).toBe("");
  });
});

describe("validateBranchName", () => {
  it("returns null for valid branch names", () => {
    expect(validateBranchName("feature/my-branch")).toBeNull();
    expect(validateBranchName("fix-123")).toBeNull();
    expect(validateBranchName("release/v1.0.0")).toBeNull();
    expect(validateBranchName("user/feature")).toBeNull();
  });

  it("returns null for empty string", () => {
    expect(validateBranchName("")).toBeNull();
  });

  it("rejects control characters", () => {
    expect(validateBranchName("branch\x00name")).not.toBeNull();
    expect(validateBranchName("branch\x1fname")).not.toBeNull();
    expect(validateBranchName("branch\x7fname")).not.toBeNull();
  });

  it('rejects ".."', () => {
    expect(validateBranchName("branch..name")).not.toBeNull();
  });

  it("rejects forbidden characters", () => {
    for (const char of ["~", "^", ":", "?", "*", "[", "]", "\\"]) {
      expect(validateBranchName(`branch${char}name`)).not.toBeNull();
    }
  });

  it("rejects spaces", () => {
    expect(validateBranchName("branch name")).not.toBeNull();
  });

  it("rejects names starting or ending with a dot", () => {
    expect(validateBranchName(".branch")).not.toBeNull();
    expect(validateBranchName("branch.")).not.toBeNull();
  });

  it('rejects names ending with ".lock"', () => {
    expect(validateBranchName("branch.lock")).not.toBeNull();
  });

  it('rejects "@{"', () => {
    expect(validateBranchName("branch@{0}")).not.toBeNull();
  });

  it('rejects bare "@"', () => {
    expect(validateBranchName("@")).not.toBeNull();
  });

  it('allows "@" as part of a longer name', () => {
    expect(validateBranchName("user@feature")).toBeNull();
  });

  it('rejects "//"', () => {
    expect(validateBranchName("branch//name")).not.toBeNull();
  });

  it("rejects path components starting or ending with a dot", () => {
    expect(validateBranchName("feature/.hidden")).not.toBeNull();
    expect(validateBranchName("feature/name.")).not.toBeNull();
  });

  it("returns a descriptive error message", () => {
    expect(validateBranchName("a..b")).toBe('Branch name cannot contain "..".');
  });
});

describe("suggestBranchName", () => {
  it("returns the base name when no collision exists", () => {
    expect(suggestBranchName("Fix bug", "abc", [], "posthog/")).toBe(
      "posthog/fix-bug",
    );
  });

  it("appends -2 on first collision", () => {
    expect(
      suggestBranchName("Fix bug", "abc", ["posthog/fix-bug"], "posthog/"),
    ).toBe("posthog/fix-bug-2");
  });

  it("increments past consecutive collisions", () => {
    expect(
      suggestBranchName(
        "Fix bug",
        "abc",
        ["posthog/fix-bug", "posthog/fix-bug-2", "posthog/fix-bug-3"],
        "posthog/",
      ),
    ).toBe("posthog/fix-bug-4");
  });

  it("checks collisions under the given prefix", () => {
    expect(suggestBranchName("Fix bug", "abc", ["fix-bug"], "")).toBe(
      "fix-bug-2",
    );
    expect(suggestBranchName("Fix bug", "abc", ["fix-bug"], "raj/")).toBe(
      "raj/fix-bug",
    );
  });
});

describe("normalizeBranchPrefix", () => {
  it.each([
    ["", ""],
    ["   ", ""],
    ["/", ""],
    ["posthog", "posthog/"],
    ["posthog/", "posthog/"],
    ["/raj//", "raj/"],
    ["team/raj", "team/raj/"],
    ["  my prefix ", "my-prefix/"],
  ])("turns %j into %j", (input, expected) => {
    expect(normalizeBranchPrefix(input)).toBe(expected);
  });
});

describe("validateBranchPrefix", () => {
  it.each(["", "posthog/", "team/raj/", "user@home/"])(
    "accepts %j",
    (prefix) => {
      expect(validateBranchPrefix(prefix)).toBeNull();
    },
  );

  it.each(["feat:", "a..b", "a//b", "~me", ".hidden", "team/.x", "-wip"])(
    "rejects %j once normalized",
    (input) => {
      expect(validateBranchPrefix(normalizeBranchPrefix(input))).not.toBeNull();
    },
  );
});
