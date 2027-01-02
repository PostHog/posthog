import { describe, expect, it } from "vitest";
import {
  promptAttachmentProperties,
  promptBlockAttachmentProperties,
} from "./promptAnalytics";
import { makeAttachmentUri } from "./promptContent";

describe("promptAnalytics", () => {
  it.each([
    [[], { attachment_count: 0, attachment_types: [] }],
    [
      ["/repo/shot.PNG", "/repo/report.pdf", "/repo/data.csv", "/repo/b.png"],
      { attachment_count: 4, attachment_types: ["csv", "image", "pdf"] },
    ],
    [
      ["/repo/notes.md", "/repo/archive.zip", "/repo/Makefile"],
      { attachment_count: 3, attachment_types: ["other", "text"] },
    ],
  ])("summarizes %j without file names", (paths, expected) => {
    expect(promptAttachmentProperties(paths)).toEqual(expected);
  });

  it("counts attachments in prompt blocks and ignores text", () => {
    expect(
      promptBlockAttachmentProperties([
        { type: "text", text: "look at secret-plan.pdf" },
        {
          type: "resource_link",
          uri: makeAttachmentUri("/tmp/secret-plan.pdf"),
          name: "secret-plan.pdf",
        },
        { type: "image", data: "aGk=", mimeType: "image/png" },
      ]),
    ).toEqual({ attachment_count: 2, attachment_types: ["image", "pdf"] });
  });
});
