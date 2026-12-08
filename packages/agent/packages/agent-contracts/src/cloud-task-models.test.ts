import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  adapterForModelId,
  applyAllowedModels,
  buildCloudTaskConfigOptions,
  buildProviderModelGroups,
  compareModelsForPicker,
  formatGatewayModelName,
  GATEWAY_LISTING_META_KEY,
  type GatewayModel,
  gatewayModelRowsFromTaskModels,
  getClaudeModelRecency,
  getCloudTaskGatewayUrl,
  isAnthropicModel,
  isBasetenModel,
  isClaudeAdapterModel,
  isClaudeAdapterModelId,
  isCloudflareModel,
  isCodexAdapterModel,
  isDeepseekModelId,
  isModalModel,
  isModalModelId,
  isServedModelId,
  normalizeGatewayModelsResponse,
  pickAllowedModel,
  rememberGatewayListingFrom,
} from "./cloud-task-models";
import { configureCustomCloud } from "./custom-cloud";
import { forgetGatewayModels, knownGatewayModels } from "./model-catalog";
import { isCustomModelOption } from "./models";
import { getReasoningEffortOptions } from "./reasoning-effort";
import { rememberSavedGatewayListing } from "./testing/saved-gateway-listing";

const model = (
  id: string,
  owned_by = "anthropic",
  allowed = true,
  api_shapes?: string[],
): GatewayModel => ({
  id,
  owned_by,
  context_window: 128000,
  supports_streaming: true,
  supports_vision: false,
  allowed,
  ...(api_shapes ? { api_shapes } : {}),
});

describe("formatGatewayModelName", () => {
  it.each([
    [model("claude-opus-4-8"), "Claude Opus 4.8"],
    [model("GPT-5.5", "openai"), "GPT-5.5"],
    [model("openai/gpt-5.6-sol", "openai"), "GPT-5.6 Sol"],
    [model("moonshotai/kimi-k3.1-pro", "modal"), "Kimi K3.1 Pro"],
    [model("@cf/zai-org/glm-5.2", "cloudflare"), "GLM-5.2"],
    [model("zai-org/glm-5.3", "baseten"), "GLM-5.3"],
    [model("zai-org/glm-5.3-flash", "baseten"), "GLM-5.3 Flash"],
    [
      model("deepseek-ai/deepseek-v4-flash-0731", "baseten"),
      "DeepSeek V4 Flash",
    ],
    [
      model("deepseek-ai/deepseek-v4.1-flash-1017-fast", "baseten"),
      "DeepSeek V4.1 Flash Fast",
    ],
    [
      model("@cf/meta/llama-3.1-8b-instruct", "cloudflare"),
      "Llama 3.1.8b Instruct",
    ],
    [
      { ...model("claude-haiku-4-5"), name: "Claude Haiku 4.5 (latest)" },
      "Claude Haiku 4.5",
    ],
    [{ ...model("gpt-9-nova", "openai"), name: "Nova" }, "Nova"],
  ])("formats $id", (gatewayModel, expected) => {
    expect(formatGatewayModelName(gatewayModel)).toBe(expected);
  });
});

describe("normalizeGatewayModelsResponse", () => {
  beforeEach(() => {
    forgetGatewayModels();
  });

  it("passes through the gateway's advertised context window unmodified", () => {
    const models = normalizeGatewayModelsResponse([
      model("zai-org/glm-5.3", "baseten"),
    ]);

    expect(models[0]?.context_window).toBe(128000);
  });

  it("does not override any model's context window", () => {
    const models = normalizeGatewayModelsResponse([
      { ...model("zai-org/glm-5.3", "baseten"), context_window: 256000 },
    ]);

    expect(models[0]?.context_window).toBe(256000);
  });
});

describe("gatewayModelRowsFromTaskModels", () => {
  beforeEach(() => {
    forgetGatewayModels();
  });

  it.each([
    ["claude", "claude-opus-5-5", true, "claude", true, "anthropic"],
    ["codex", "gpt-6-sol", true, "codex", true, "openai"],
    ["claude", "zai-org/glm-5.3", true, "claude", true, "posthog"],
    ["claude", "claude-opus-5-5", false, "claude", false, "anthropic"],
  ])(
    "offers a %s model %s (allowed=%s) on the %s picker",
    (runtimeAdapter, id, allowed, adapter, expectedAllowed, owner) => {
      const models = normalizeGatewayModelsResponse(
        gatewayModelRowsFromTaskModels({
          models: [
            {
              runtime_adapter: runtimeAdapter,
              model: id,
              display_name: "Listed name",
              supported_efforts: ["low", "high"],
              context_window: 1000000,
              allowed,
            },
          ],
        }),
      );

      const filter =
        adapter === "codex" ? isCodexAdapterModel : isClaudeAdapterModel;
      expect(models.filter(filter)).toMatchObject([
        {
          id,
          owned_by: owner,
          context_window: 1000000,
          allowed: expectedAllowed,
          name: "Listed name",
          reasoning_efforts: ["low", "high"],
        },
      ]);
    },
  );
});

describe("getClaudeModelRecency", () => {
  it.each([
    ["claude-haiku-4-5", 4005],
    ["claude-sonnet-4-6", 4006],
    ["claude-opus-4-7", 4007],
    ["claude-opus-4-8", 4008],
    ["claude-sonnet-5", 5000],
  ])("ranks %s", (modelId, expected) => {
    expect(getClaudeModelRecency(modelId)).toBe(expected);
  });

  it("ignores trailing dates and ranks unknown versions newest", () => {
    expect(getClaudeModelRecency("claude-haiku-4-5-20251001")).toBe(4005);
    expect(getClaudeModelRecency("claude-mystery")).toBe(
      Number.MAX_SAFE_INTEGER,
    );
  });
});

describe("compareModelsForPicker", () => {
  it("groups by capability and sorts newest first", () => {
    const displayed = [
      "claude-fable-5",
      "claude-opus-4-7",
      "claude-mystery",
      "claude-sonnet-5",
      "claude-haiku-4-5",
      "claude-sonnet-4-6",
      "claude-opus-4-8",
    ].sort(compareModelsForPicker);

    expect(displayed).toEqual([
      "claude-fable-5",
      "claude-opus-4-8",
      "claude-opus-4-7",
      "claude-sonnet-5",
      "claude-sonnet-4-6",
      "claude-haiku-4-5",
      "claude-mystery",
    ]);
  });
});

describe("model classification", () => {
  it("keeps Cloudflare models distinct from Anthropic", () => {
    const gatewayModel = model("@cf/openai/gpt-oss", "openai");
    expect(isCloudflareModel(gatewayModel)).toBe(true);
    expect(isAnthropicModel(gatewayModel)).toBe(false);
  });

  it.each(["moonshotai/kimi-k3", "moonshotai/kimi-k3.1-pro"])(
    "recognizes Modal model %s",
    (id) => {
      const gatewayModel = model(id, "modal");
      expect(isModalModel(gatewayModel)).toBe(true);
      expect(isModalModelId(gatewayModel.id)).toBe(true);
    },
  );

  it("classifies by the gateway's advertised api shapes when present", () => {
    const messages = ["anthropic-messages", "openai-chat-completions"];
    expect(
      isClaudeAdapterModel(model("zai-org/glm-5.3", "posthog", true, messages)),
    ).toBe(true);
    expect(
      isCodexAdapterModel(model("zai-org/glm-5.3", "posthog", true, messages)),
    ).toBe(false);
    expect(
      isClaudeAdapterModel(
        model("zai-org/glm-5.3", "posthog", true, ["openai-chat-completions"]),
      ),
    ).toBe(false);
    expect(
      isCodexAdapterModel(
        model("gpt-5.4", "openai", true, ["openai-responses"]),
      ),
    ).toBe(true);
    expect(
      isClaudeAdapterModel(
        model("claude-opus-4-8", "anthropic", true, [
          "openai-chat-completions",
        ]),
      ),
    ).toBe(false);
  });

  it("puts a row that speaks both shapes on the Claude adapter, as the backend does", () => {
    const everyShape = [
      "openai-chat-completions",
      "openai-responses",
      "anthropic-messages",
    ];
    expect(
      isCodexAdapterModel(
        model("zai-org/glm-5.3", "posthog", true, everyShape),
      ),
    ).toBe(false);
    expect(
      isClaudeAdapterModel(
        model("zai-org/glm-5.3", "posthog", true, everyShape),
      ),
    ).toBe(true);
    expect(
      isCodexAdapterModel(
        model("vendor/new-model", "vendor", true, ["openai-responses"]),
      ),
    ).toBe(true);
  });

  it("classifies a row without api shapes by its owner", () => {
    expect(isCodexAdapterModel(model("gpt-5.4", "openai"))).toBe(true);
    expect(isClaudeAdapterModel(model("gpt-5.4", "posthog"))).toBe(false);
    expect(isClaudeAdapterModel(model("zai-org/glm-5.3", "baseten"))).toBe(
      true,
    );
  });

  it("recognizes served models by the adapter the listing gives them", () => {
    rememberSavedGatewayListing();
    expect(isClaudeAdapterModelId("zai-org/glm-5.3-flash")).toBe(true);
    expect(isClaudeAdapterModelId("gpt-5.4")).toBe(false);
    expect(isServedModelId("zai-org/glm-5.3")).toBe(true);
    expect(isServedModelId("moonshotai/kimi-k3.1-pro")).toBe(true);
    expect(isServedModelId("@cf/zai-org/glm-5.2")).toBe(false);
    expect(isServedModelId("anthropic/claude-sonnet-5")).toBe(false);
    expect(isServedModelId("claude-opus-4-8")).toBe(false);
  });

  it("recognizes Baseten models by owner and id", () => {
    const gatewayModel = model("deepseek-ai/deepseek-v4-flash-0731", "baseten");
    expect(isBasetenModel(gatewayModel)).toBe(true);
    expect(isDeepseekModelId(gatewayModel.id)).toBe(true);
    expect(isAnthropicModel(gatewayModel)).toBe(false);
    expect(isBasetenModel(model("claude-opus-4-8"))).toBe(false);
  });
});

describe("pickAllowedModel", () => {
  const entry = (id: string, allowed: boolean) => ({ id, allowed });

  it.each([
    [[entry("claude-opus-4-8", true)], "claude-opus-4-8", "claude-opus-4-8"],
    [[entry("claude-opus-4-8", true)], "claude-sonnet-5", "claude-sonnet-5"],
    [
      [
        entry("claude-opus-4-8", false),
        entry("claude-sonnet-4-6", true),
        entry("@cf/zai-org/glm-5.2", true),
      ],
      "claude-opus-4-8",
      "@cf/zai-org/glm-5.2",
    ],
    [[entry("claude-opus-4-8", false)], "claude-opus-4-8", "claude-opus-4-8"],
    [[], "claude-opus-4-8", "claude-opus-4-8"],
  ] as const)("selects an allowed default", (models, preferred, expected) => {
    expect(pickAllowedModel(models, preferred)).toBe(expected);
  });
});

describe("buildCloudTaskConfigOptions", () => {
  beforeEach(() => {
    rememberSavedGatewayListing();
  });

  it("builds Claude options with restrictions and reasoning policy", () => {
    const options = buildCloudTaskConfigOptions(
      [
        model("gpt-5.5", "openai"),
        model("claude-opus-4-7", "anthropic"),
        model("claude-opus-5-5", "anthropic", false),
        model("zai-org/glm-5.3", "baseten"),
      ],
      "claude",
    );

    expect(options).toMatchObject([
      { id: "mode", currentValue: "plan" },
      {
        id: "model",
        currentValue: "zai-org/glm-5.3",
        options: [
          { value: "claude-opus-4-7" },
          { value: "zai-org/glm-5.3" },
          {
            value: "claude-opus-5-5",
            _meta: { "posthog.code/restrictedModel": true },
          },
        ],
      },
      {
        id: "effort",
        currentValue: "high",
        options: [{ value: "low" }, { value: "high" }, { value: "max" }],
      },
    ]);
    expect(options.map((option) => option.id)).toEqual([
      "mode",
      "model",
      "effort",
    ]);
  });

  it("builds Codex options with the shared default and reasoning levels", () => {
    const options = buildCloudTaskConfigOptions(
      [
        model("claude-opus-4-8"),
        model("gpt-5.6", "openai"),
        model("gpt-6.2-sol", "openai"),
      ],
      "codex",
    );

    expect(options).toMatchObject([
      { id: "mode", currentValue: "auto" },
      {
        id: "model",
        currentValue: "gpt-6.2-sol",
        options: [{ value: "gpt-5.6" }, { value: "gpt-6.2-sol" }],
      },
      {
        id: "reasoning_effort",
        currentValue: "high",
        options: [
          { value: "low" },
          { value: "medium" },
          { value: "high" },
          { value: "xhigh" },
          { value: "max" },
        ],
      },
    ]);
  });

  it("offers Modal models to Claude sessions", () => {
    const options = buildCloudTaskConfigOptions(
      [model("moonshotai/kimi-k3.1-pro", "modal")],
      "claude",
    );

    expect(options.find((option) => option.id === "model")?.options).toEqual([
      expect.objectContaining({
        value: "moonshotai/kimi-k3.1-pro",
        name: "Kimi K3.1 Pro",
      }),
    ]);
  });

  it("offers gateway-owned GLM models to Claude sessions but not Codex", () => {
    const models = [
      model("zai-org/glm-5.3", "posthog", true, [
        "openai-chat-completions",
        "openai-responses",
        "anthropic-messages",
      ]),
    ];

    const claudeModelOptions = buildCloudTaskConfigOptions(
      models,
      "claude",
    ).find((option) => option.id === "model")?.options;
    expect(claudeModelOptions).toEqual([
      expect.objectContaining({ value: "zai-org/glm-5.3", name: "GLM-5.3" }),
    ]);

    const codexModelOptions = buildCloudTaskConfigOptions(models, "codex").find(
      (option) => option.id === "model",
    )?.options;
    expect(codexModelOptions).not.toContainEqual(
      expect.objectContaining({ value: "zai-org/glm-5.3" }),
    );
  });

  it("offers Baseten models to Claude sessions but not Codex", () => {
    const models = [model("deepseek-ai/deepseek-v4-flash-0731", "baseten")];

    const claudeModelOptions = buildCloudTaskConfigOptions(
      models,
      "claude",
    ).find((option) => option.id === "model")?.options;
    expect(claudeModelOptions).toEqual([
      expect.objectContaining({
        value: "deepseek-ai/deepseek-v4-flash-0731",
        name: "DeepSeek V4 Flash",
      }),
    ]);

    const codexModelOptions = buildCloudTaskConfigOptions(models, "codex").find(
      (option) => option.id === "model",
    )?.options;
    expect(codexModelOptions).not.toContainEqual(
      expect.objectContaining({ value: "deepseek-ai/deepseek-v4-flash-0731" }),
    );
  });
});

describe("rememberGatewayListingFrom", () => {
  it("hands the listing to another process through the model option", () => {
    const models = rememberSavedGatewayListing();
    const options = buildCloudTaskConfigOptions(models, "claude");
    forgetGatewayModels();

    rememberGatewayListingFrom(options);

    expect(
      getReasoningEffortOptions("claude", "claude-opus-5-5")?.length,
    ).toBeGreaterThan(0);
  });

  it("skips a row that is not a model", () => {
    forgetGatewayModels();

    rememberGatewayListingFrom([
      {
        category: "model",
        _meta: {
          [GATEWAY_LISTING_META_KEY]: [{ id: 7 }, model("claude-opus-5-5")],
        },
      },
    ]);

    expect(knownGatewayModels().map((listed) => listed.id)).toEqual([
      "claude-opus-5-5",
    ]);
  });
});

describe("adapterForModelId", () => {
  it.each([
    ["gpt-5.6-sol", "codex"],
    ["openai/gpt-5.5", "codex"],
    ["claude-opus-5", "claude"],
    ["@cf/zai-org/glm-5.2", "claude"],
    ["moonshotai/kimi-k3.1-pro", "claude"],
    ["deepseek-ai/deepseek-v4-flash-0731", "claude"],
  ])("maps %s to the %s harness", (modelId, adapter) => {
    expect(adapterForModelId(modelId)).toBe(adapter);
  });
});

describe("buildProviderModelGroups", () => {
  const catalog = [
    model("gpt-5.6-sol", "openai"),
    model("claude-opus-5", "anthropic"),
    model("claude-opus-4-8", "anthropic", false),
    model("moonshotai/kimi-k3.1-pro", "modal"),
  ];

  it.each(["claude", "codex"] as const)(
    "keeps the same groups in the same order on the %s harness",
    (adapter) => {
      const groups = buildProviderModelGroups(catalog, adapter);
      expect(groups.map((group) => group.group)).toEqual([
        "anthropic",
        "openai",
        "moonshotai",
      ]);
    },
  );

  it("groups models by vendor and stamps each option with its harness", () => {
    const groups = buildProviderModelGroups(catalog, "claude");

    expect(groups).toMatchObject([
      {
        group: "anthropic",
        name: "Anthropic",
        options: [
          { value: "claude-opus-5" },
          {
            value: "claude-opus-4-8",
            _meta: {
              "posthog.code/modelHarness": "claude",
              "posthog.code/restrictedModel": true,
            },
          },
        ],
      },
      {
        group: "openai",
        name: "OpenAI",
        options: [
          {
            value: "gpt-5.6-sol",
            _meta: { "posthog.code/modelHarness": "codex" },
          },
        ],
      },
      {
        group: "moonshotai",
        name: "Moonshot AI",
        options: [
          {
            value: "moonshotai/kimi-k3.1-pro",
            _meta: { "posthog.code/modelHarness": "claude" },
          },
        ],
      },
    ]);
  });

  it("keeps a current model missing from the catalog as a custom entry", () => {
    const groups = buildProviderModelGroups(catalog, "claude", "my-custom");
    expect(groups.at(-1)).toMatchObject({
      options: [{ value: "my-custom", description: "Custom model" }],
    });
    expect(isCustomModelOption(groups.at(-1)?.options[0]?._meta)).toBe(true);
  });

  // A gateway blip answers with an empty or one-sided catalog. The picker must
  // still offer the model the task will run on, under its own vendor.
  it.each([
    { label: "an empty catalog", models: [] },
    {
      label: "a catalog holding only another vendor",
      models: [model("gpt-5.6-sol", "openai")],
    },
  ])(
    "keeps the current model under its own vendor with $label",
    ({ models }) => {
      const groups = buildProviderModelGroups(
        models,
        "claude",
        "claude-opus-5",
      );

      expect(groups[0]).toMatchObject({
        group: "anthropic",
        name: "Anthropic",
        options: [
          {
            value: "claude-opus-5",
            description: "Custom model",
            _meta: { "posthog.code/modelHarness": "claude" },
          },
        ],
      });
      expect(isCustomModelOption(groups[0]?.options[0]?._meta)).toBe(true);
    },
  );
});

describe("getCloudTaskGatewayUrl with a custom cloud", () => {
  afterEach(() => {
    configureCustomCloud(null);
  });

  it("uses the gateway of the custom cloud for its own host only", () => {
    configureCustomCloud({
      url: "https://posthog.example.com",
      oauthClientId: "client-id",
      gatewayUrl: "https://gateway.example.com",
    });
    expect(getCloudTaskGatewayUrl("https://posthog.example.com")).toBe(
      "https://gateway.example.com",
    );
    expect(getCloudTaskGatewayUrl("https://us.posthog.com")).toBe(
      "https://ai-gateway.us.posthog.com",
    );
  });

  it("keeps the derived gateway when the custom cloud has none", () => {
    configureCustomCloud({ url: "https://posthog.example.com" });
    expect(getCloudTaskGatewayUrl("https://posthog.example.com")).toBe(
      "https://ai-gateway.us.posthog.com",
    );
  });

  it("refuses a built-in host as the target, so its gateway never moves", () => {
    configureCustomCloud({
      url: "https://us.posthog.com",
      gatewayUrl: "https://gateway.example.com",
    });
    expect(getCloudTaskGatewayUrl("https://us.posthog.com")).toBe(
      "https://ai-gateway.us.posthog.com",
    );
  });
});

describe("applyAllowedModels", () => {
  const goBody = {
    object: "list",
    data: [
      { id: "claude-opus-5", owned_by: "anthropic" },
      { id: "gpt-6-sol", owned_by: "openai" },
      { id: "internal-only", owned_by: "anthropic" },
      { id: "glm", aliases: ["@cf/zai-org/glm-5.2"], owned_by: "cloudflare" },
    ],
  };

  it("keeps product models and marks the ones outside the pin", () => {
    const result = applyAllowedModels(goBody, {
      productModels: ["claude-opus-5", "gpt-6-sol", "@cf/zai-org/glm-5.2"],
      allowedModels: ["@cf/zai-org/glm-5.2"],
    }) as { object: string; data: Array<Record<string, unknown>> };

    expect(result.object).toBe("list");
    expect(
      result.data.map((m) => [m.id, m.allowed, m.restriction_reason]),
    ).toEqual([
      ["claude-opus-5", false, "paid_plan_required"],
      ["gpt-6-sol", false, "paid_plan_required"],
      ["glm", true, null],
    ]);
  });

  it("matches a pin echoed in canonical spelling", () => {
    const result = applyAllowedModels(
      {
        data: [
          { id: "claude-opus-5-5", canonical: "anthropic/claude-opus-5.5" },
          { id: "gpt-6-sol", canonical: "openai/gpt-6-sol" },
        ],
      },
      {
        productModels: ["claude-opus-5-5", "gpt-6-sol"],
        allowedModels: ["anthropic/claude-opus-5.5"],
      },
    ) as { data: Array<Record<string, unknown>> };

    expect(result.data.map((m) => [m.id, m.allowed])).toEqual([
      ["claude-opus-5-5", true],
      ["gpt-6-sol", false],
    ]);
  });

  it("marks every kept entry allowed only when the pin is null", () => {
    const result = applyAllowedModels(goBody, {
      productModels: [],
      allowedModels: null,
    }) as { data: Array<Record<string, unknown>> };
    expect(result.data).toHaveLength(4);
    expect(result.data.every((m) => m.allowed === true)).toBe(true);
  });

  it("marks no entry allowed when the pin is empty", () => {
    const result = applyAllowedModels(goBody, {
      productModels: [],
      allowedModels: [],
    }) as { data: Array<Record<string, unknown>> };
    expect(result.data).toHaveLength(4);
    expect(result.data.every((m) => m.allowed === false)).toBe(true);
  });

  it("feeds normalizeGatewayModelsResponse the marks it reads", () => {
    const models = normalizeGatewayModelsResponse(
      applyAllowedModels(goBody, {
        productModels: ["claude-opus-5"],
        allowedModels: ["gpt-6-sol"],
      }),
    );
    expect(models).toEqual([
      expect.objectContaining({
        id: "claude-opus-5",
        allowed: false,
        restriction_reason: "paid_plan_required",
      }),
    ]);
  });

  it("handles bare arrays and leaves unknown shapes alone", () => {
    expect(
      applyAllowedModels([{ id: "a" }, { id: "b" }, "junk"], {
        productModels: ["a"],
        allowedModels: ["a"],
      }),
    ).toEqual([{ id: "a", allowed: true, restriction_reason: null }]);
    expect(
      applyAllowedModels(
        { error: "x" },
        { productModels: [], allowedModels: [] },
      ),
    ).toEqual({
      error: "x",
    });
  });
});
