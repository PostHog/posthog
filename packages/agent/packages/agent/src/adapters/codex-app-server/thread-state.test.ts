import { execFileSync } from "node:child_process";
import {
  access,
  chmod,
  mkdir,
  mkdtemp,
  readdir,
  rm,
  stat,
  symlink,
  writeFile,
} from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  onTestFinished,
  vi,
} from "vitest";
import {
  findCodexRollout,
  hasCodexThreadState,
  recordCodexSessionThread,
  resolveCodexSessionThread,
} from "./thread-state";

const THREAD_ID = "0199a5c3-2f60-7b21-9c39-1d2e3f4a5b6c";

describe("hasCodexThreadState", () => {
  let codexHome: string;

  beforeEach(async () => {
    codexHome = await mkdtemp(join(tmpdir(), "codex-home-"));
    vi.stubEnv("CODEX_HOME", codexHome);
  });

  afterEach(async () => {
    vi.unstubAllEnvs();
    await rm(codexHome, { recursive: true, force: true });
  });

  const writeRollout = async (threadId: string) => {
    const dir = join(codexHome, "sessions", "2026", "07", "07");
    await mkdir(dir, { recursive: true });
    await writeFile(
      join(dir, `rollout-2026-07-07T10-00-00-${threadId}.jsonl`),
      "",
    );
  };

  it.each([
    [true, "the persisted thread id", THREAD_ID],
    [false, "a different thread id", "11111111-2222-3333-4444-555555555555"],
    [false, "an empty thread id", ""],
  ])("returns %s querying %s", async (expected, _case, queriedId) => {
    await writeRollout(THREAD_ID);
    await expect(hasCodexThreadState(queriedId)).resolves.toBe(expected);
  });

  it("finds the recovered thread of a live original", async () => {
    const forkId = "0199a5c3-2f60-7b21-9c39-1d2e3f4a5b6d";
    await writeRollout(THREAD_ID);
    await writeRollout(forkId);
    await recordCodexSessionThread(undefined, THREAD_ID, forkId);
    await expect(hasCodexThreadState(THREAD_ID)).resolves.toBe(true);
  });

  it("returns false when there is no sessions directory", async () => {
    await expect(hasCodexThreadState(THREAD_ID)).resolves.toBe(false);
  });

  it("ignores files that are not rollouts", async () => {
    const dir = join(codexHome, "sessions", "2026", "07", "07");
    await mkdir(dir, { recursive: true });
    await writeFile(join(dir, `notes-${THREAD_ID}.jsonl`), "");
    await expect(hasCodexThreadState(THREAD_ID)).resolves.toBe(false);
  });

  it.each([
    ["finds the rollout within the budget", 100, true],
    ["gives up once the budget is spent", 3, false],
  ])("findCodexRollout %s", async (_case, entries, found) => {
    const dir = join(codexHome, "sessions", "2026", "07", "07");
    await mkdir(dir, { recursive: true });
    for (let index = 0; index < 5; index += 1) {
      await writeFile(join(dir, `notes-${index}.jsonl`), "");
    }
    await writeRollout(THREAD_ID);
    const search = findCodexRollout(join(codexHome, "sessions"), THREAD_ID, {
      entries,
    });

    if (found) {
      await expect(search).resolves.toBe(
        join(dir, `rollout-2026-07-07T10-00-00-${THREAD_ID}.jsonl`),
      );
    } else {
      await expect(search).rejects.toThrow("Too many session files to search");
    }
  });
});

describe("resolveCodexSessionThread", () => {
  let codexHome: string;

  beforeEach(async () => {
    codexHome = await mkdtemp(join(tmpdir(), "codex-home-"));
  });

  afterEach(async () => {
    await rm(codexHome, { recursive: true, force: true });
  });

  const writeRollout = async (folder: string, threadId: string) => {
    await mkdir(join(codexHome, folder), { recursive: true });
    await writeFile(
      join(codexHome, folder, `rollout-2026-07-07T10-00-00-${threadId}.jsonl`),
      "",
    );
  };

  it.each<{
    scenario: string;
    links: [string, string][];
    archived?: string[];
    deleted?: string[];
    expected: string;
  }>([
    { scenario: "no recovery", links: [], expected: "a" },
    { scenario: "one recovery", links: [["a", "b"]], expected: "b" },
    {
      scenario: "a recovery after resuming a fork",
      links: [
        ["a", "b"],
        ["b", "c"],
      ],
      expected: "c",
    },
    {
      scenario: "a cycle",
      links: [
        ["a", "b"],
        ["b", "a"],
      ],
      expected: "a",
    },
    {
      scenario: "an archived original",
      links: [["a", "b"]],
      archived: ["a"],
      expected: "a",
    },
    {
      scenario: "an archived recovery fork",
      links: [
        ["a", "b"],
        ["b", "c"],
      ],
      archived: ["b"],
      expected: "b",
    },
    {
      scenario: "an archived successor",
      links: [["a", "b"]],
      archived: ["b"],
      expected: "b",
    },
    {
      scenario: "a deleted original",
      links: [["a", "b"]],
      deleted: ["a"],
      expected: "a",
    },
    {
      scenario: "a deleted recovery fork",
      links: [
        ["a", "b"],
        ["b", "c"],
      ],
      deleted: ["b"],
      expected: "a",
    },
    {
      scenario: "a missing successor after a live fork",
      links: [
        ["a", "b"],
        ["b", "c"],
      ],
      deleted: ["c"],
      expected: "b",
    },
  ])(
    "resolves $scenario",
    async ({ links, archived = [], deleted = [], expected }) => {
      for (const thread of new Set(["a", ...links.flat()])) {
        if (deleted.includes(thread)) continue;
        await writeRollout(
          archived.includes(thread)
            ? "archived_sessions"
            : join("sessions", "2026", "07", "07"),
          thread,
        );
      }
      for (const [session, thread] of links) {
        await recordCodexSessionThread(codexHome, session, thread);
      }
      await expect(resolveCodexSessionThread(codexHome, "a")).resolves.toBe(
        expected,
      );
    },
  );

  it.each([
    ["the folder", ""],
    ["the record", "a"],
  ])(
    "ignores a successor index when %s is writable by others",
    async (_case, entry) => {
      await writeRollout("sessions", "a");
      await writeRollout("sessions", "b");
      await recordCodexSessionThread(codexHome, "a", "b");
      await chmod(
        join(codexHome, "sessions", "posthog-thread-successors", entry),
        entry ? 0o622 : 0o722,
      );
      await expect(resolveCodexSessionThread(codexHome, "a")).resolves.toBe(
        "a",
      );
    },
  );

  it.each([
    ["before it publishes", 0],
    ["while it publishes", 1],
  ])(
    "keeps the earlier record when the attempt loses ownership %s",
    async (_case, ownedChecks) => {
      await writeRollout("sessions", "a");
      await writeRollout("sessions", "b");
      await writeRollout("sessions", "c");
      await recordCodexSessionThread(codexHome, "a", "b");
      let checks = 0;

      await expect(
        recordCodexSessionThread(
          codexHome,
          "a",
          "c",
          () => checks++ < ownedChecks,
        ),
      ).resolves.toBe(false);

      await expect(resolveCodexSessionThread(codexHome, "a")).resolves.toBe(
        "b",
      );
      expect(
        await readdir(join(codexHome, "sessions", "posthog-thread-successors")),
      ).toEqual(["a"]);
    },
  );

  it.each(["darwin", "win32"])(
    "skips the index on %s, where modes do not cover ACLs",
    async (platform) => {
      await writeRollout("sessions", "a");
      await writeRollout("sessions", "b");
      await recordCodexSessionThread(codexHome, "a", "b");
      const actual = process.platform;
      Object.defineProperty(process, "platform", {
        value: platform,
        configurable: true,
      });
      onTestFinished(() => {
        Object.defineProperty(process, "platform", {
          value: actual,
          configurable: true,
        });
      });

      await expect(recordCodexSessionThread(codexHome, "c", "d")).resolves.toBe(
        true,
      );
      await expect(resolveCodexSessionThread(codexHome, "a")).resolves.toBe(
        "a",
      );
      await expect(
        access(join(codexHome, "sessions", "posthog-thread-successors", "c")),
      ).rejects.toThrow();
    },
  );

  it("stops at a successor entry that is not a regular file", async () => {
    await writeRollout("sessions", "a");
    await writeRollout("sessions", "b");
    await recordCodexSessionThread(codexHome, "a", "b");
    execFileSync("mkfifo", [
      join(codexHome, "sessions", "posthog-thread-successors", "b"),
    ]);
    await expect(resolveCodexSessionThread(codexHome, "a")).resolves.toBe("b");
  });

  it("keeps the successor index private to the owner", async () => {
    await recordCodexSessionThread(codexHome, "a", "b");
    const dir = join(codexHome, "sessions", "posthog-thread-successors");
    expect((await stat(dir)).mode & 0o077).toBe(0);
    expect((await stat(join(dir, "a"))).mode & 0o077).toBe(0);
  });

  it("ignores a successor folder that is a symlink", async () => {
    const elsewhere = join(codexHome, "elsewhere");
    await mkdir(elsewhere);
    await writeFile(join(elsewhere, "a"), "b");
    await mkdir(join(codexHome, "sessions"));
    await symlink(
      elsewhere,
      join(codexHome, "sessions", "posthog-thread-successors"),
    );
    await expect(resolveCodexSessionThread(codexHome, "a")).resolves.toBe("a");
    await expect(
      recordCodexSessionThread(codexHome, "c", "d"),
    ).rejects.toThrow();
    await expect(access(join(elsewhere, "c"))).rejects.toThrow();
  });

  it("never touches a path outside its folder", async () => {
    const outside = join(codexHome, "outside");
    await writeFile(outside, "b");
    await expect(
      recordCodexSessionThread(codexHome, "../../escaped", "b"),
    ).rejects.toThrow();
    await expect(
      resolveCodexSessionThread(codexHome, "../../outside"),
    ).resolves.toBe("../../outside");
    await expect(access(join(codexHome, "escaped"))).rejects.toThrow();
  });
});
