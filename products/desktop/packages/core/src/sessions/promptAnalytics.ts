import type { ContentBlock } from "@agentclientprotocol/sdk";
import { getFileName } from "@posthog/shared";
import type {
  PromptAttachmentType,
  PromptSentProperties,
} from "@posthog/shared/analytics-events";
import { extractPromptDisplayContent } from "./promptContent";

// Keep this vocabulary in sync with PostHog AI on the web
// (products/posthog_ai/frontend/utils/agentRunAnalytics.ts), so one insight covers both.
const IMAGE_EXTENSIONS = new Set([
  "bmp",
  "gif",
  "jpeg",
  "jpg",
  "png",
  "svg",
  "webp",
]);
const TEXT_EXTENSIONS = new Set([
  "c",
  "cc",
  "conf",
  "cpp",
  "css",
  "go",
  "h",
  "html",
  "ini",
  "java",
  "js",
  "json",
  "jsx",
  "log",
  "md",
  "py",
  "rb",
  "rs",
  "sh",
  "sql",
  "toml",
  "ts",
  "tsx",
  "txt",
  "xml",
  "yaml",
  "yml",
]);

export function getPromptAttachmentType(
  fileName: string,
): PromptAttachmentType {
  const parts = getFileName(fileName).split(".");
  const extension = parts.length > 1 ? (parts.at(-1)?.toLowerCase() ?? "") : "";
  if (IMAGE_EXTENSIONS.has(extension)) return "image";
  if (extension === "pdf") return "pdf";
  if (extension === "csv") return "csv";
  if (TEXT_EXTENSIONS.has(extension)) return "text";
  return "other";
}

export function promptAttachmentProperties(
  fileNames: readonly string[],
): Pick<PromptSentProperties, "attachment_count" | "attachment_types"> {
  return {
    attachment_count: fileNames.length,
    attachment_types: [
      ...new Set(fileNames.map(getPromptAttachmentType)),
    ].sort(),
  };
}

export function promptBlockAttachmentProperties(
  blocks: ContentBlock[],
): Pick<PromptSentProperties, "attachment_count" | "attachment_types"> {
  return promptAttachmentProperties(
    extractPromptDisplayContent(blocks).attachments.map(
      (attachment) => attachment.label,
    ),
  );
}
