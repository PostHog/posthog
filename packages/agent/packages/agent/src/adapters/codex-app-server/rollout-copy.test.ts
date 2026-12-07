import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { describe, expect, it } from "vitest";
import { openRollout, writeRolloutWithoutReasoning } from "./rollout-copy";

const ANCESTOR_ID = "0190a000-0000-7000-8000-00000000000a";
const PARENT_ID = "0190a000-0000-7000-8000-00000000000b";
const COPY_ID = "0190a000-0000-7000-8000-00000000000c";

let ordinal = 0;
const line = (type: string, payload: Record<string, unknown>) =>
  `${JSON.stringify({
    timestamp: "2026-01-01T00:00:00.000Z",
    ordinal: ordinal++,
    type,
    payload,
  })}\n`;

const message = (role: string, text: string) =>
  line("response_item", {
    type: "message",
    role,
    content: [{ type: role === "user" ? "input_text" : "output_text", text }],
  });

const reasoning = (id: string) =>
  line("response_item", {
    type: "reasoning",
    id,
    summary: [],
    encrypted_content: "opaque",
  });

function writeChain(ancestor: "file" | "fifo" | "missing" | "symlink") {
  ordinal = 0;
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "codex-home-"));
  const day = path.join(dir, "sessions", "2026", "01", "01");
  fs.mkdirSync(day, { recursive: true });
  const inherited =
    line("session_meta", { id: ANCESTOR_ID, session_id: ANCESTOR_ID }) +
    message("user", "ancestor question") +
    reasoning("rs_ancestor") +
    message("assistant", "ancestor answer");
  const ancestorPath = path.join(
    day,
    `rollout-2026-01-01T00-00-00-${ANCESTOR_ID}.jsonl`,
  );
  if (ancestor === "file") {
    fs.writeFileSync(
      ancestorPath,
      `${inherited}${message("user", "after the fork point")}`,
    );
  }
  if (ancestor === "fifo") execFileSync("mkfifo", [ancestorPath]);
  if (ancestor === "symlink") {
    const outside = path.join(dir, "outside.jsonl");
    fs.writeFileSync(outside, inherited);
    fs.symlinkSync(outside, ancestorPath);
  }
  const parent = path.join(
    day,
    `rollout-2026-01-01T00-00-01-${PARENT_ID}.jsonl`,
  );
  ordinal = 4;
  fs.writeFileSync(
    parent,
    line("session_meta", {
      id: PARENT_ID,
      session_id: PARENT_ID,
      forked_from_id: ANCESTOR_ID,
      forked_from_ordinal_exclusive: 4,
      history_base: {
        thread_id: ANCESTOR_ID,
        end_ordinal_exclusive: 4,
        end_byte_offset: Buffer.byteLength(inherited),
      },
    }) +
      message("user", "parent question") +
      reasoning("rs_parent"),
  );
  return { parent, copy: path.join(day, `rollout-copy-${COPY_ID}.jsonl`) };
}

describe("writeRolloutWithoutReasoning", () => {
  it("inlines inherited history up to the fork point without reasoning", async () => {
    const { parent, copy } = writeChain("file");

    await writeRolloutWithoutReasoning(
      parent,
      copy,
      PARENT_ID,
      COPY_ID,
      new AbortController().signal,
    );

    const entries = fs
      .readFileSync(copy, "utf8")
      .trim()
      .split("\n")
      .map((record) => JSON.parse(record));
    expect(entries[0]).toMatchObject({
      type: "session_meta",
      payload: { id: COPY_ID, session_id: COPY_ID },
    });
    expect(entries[0].payload).not.toHaveProperty("history_base");
    expect(entries[0].payload).not.toHaveProperty("forked_from_id");
    expect(
      entries.slice(1).map((entry) => entry.payload.content[0].text),
    ).toEqual(["ancestor question", "ancestor answer", "parent question"]);
    expect(entries.map((entry) => entry.ordinal)).toEqual([0, 1, 2, 3]);
  });

  it.each([
    ["missing", "Inherited rollout is missing"],
    ["fifo", "Inherited rollout is missing"],
    ["symlink", "Inherited rollout is missing"],
  ] as const)(
    "refuses an inherited rollout that is %s",
    async (ancestor, error) => {
      const { parent, copy } = writeChain(ancestor);

      await expect(
        writeRolloutWithoutReasoning(
          parent,
          copy,
          PARENT_ID,
          COPY_ID,
          new AbortController().signal,
        ),
      ).rejects.toThrow(error);
    },
  );

  it("refuses a source rollout that is not a regular file", async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "codex-home-"));
    const source = path.join(dir, `rollout-${PARENT_ID}.jsonl`);
    execFileSync("mkfifo", [source]);

    await expect(
      writeRolloutWithoutReasoning(
        source,
        path.join(dir, `rollout-${COPY_ID}.jsonl`),
        PARENT_ID,
        COPY_ID,
        new AbortController().signal,
      ),
    ).rejects.toThrow("Rollout is not a regular file");
  });

  it.each([
    ["opens a rollout inside the sessions folder", "day", true],
    ["refuses a rollout reached through a symlinked folder", "linked", false],
  ])("%s", async (_case, folder, opens) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "codex-home-"));
    const sessions = path.join(dir, "sessions");
    const outside = path.join(dir, "outside");
    fs.mkdirSync(path.join(sessions, "day"), { recursive: true });
    fs.mkdirSync(outside);
    fs.symlinkSync(outside, path.join(sessions, "linked"));
    for (const target of [path.join(sessions, "day"), outside]) {
      fs.writeFileSync(path.join(target, `rollout-${ANCESTOR_ID}.jsonl`), "");
    }
    const open = openRollout(
      path.join(sessions, folder, `rollout-${ANCESTOR_ID}.jsonl`),
      fs.realpathSync(sessions),
    );

    if (opens) {
      await (await open).close();
    } else {
      await expect(open).rejects.toThrow(
        "Inherited rollout is outside the sessions folder",
      );
    }
  });
});
