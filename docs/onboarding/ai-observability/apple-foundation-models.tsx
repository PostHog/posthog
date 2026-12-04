import { OnboardingComponentsContext, createInstallation } from 'scenes/onboarding/shared/OnboardingDocsContentWrapper'

import { StepDefinition } from '../steps'

export const getAppleFoundationModelsSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => {
    const { CodeBlock, CalloutBox, Markdown, dedent, snippets } = ctx

    const NotableGenerationProperties = snippets?.NotableGenerationProperties

    return [
        {
            title: 'Install dependencies',
            badge: 'required',
            content: (
                <>
                    <Markdown>
                        {dedent`
                            Add the PostHog iOS SDK with Swift Package Manager, and add its \`PostHogAI\` library to your
                            app target. \`PostHogAI\` works with Apple's Foundation Models framework, so it needs Xcode 27
                            and iOS, macOS, visionOS, or watchOS 27 or later.
                        `}
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'swift',
                                file: 'Package.swift',
                                code: dedent`
                                    dependencies: [
                                      .package(url: "https://github.com/PostHog/posthog-ios.git", from: "4.3.0")
                                    ],
                                    targets: [
                                      .target(
                                        name: "MyApp",
                                        dependencies: [
                                          .product(name: "PostHog", package: "posthog-ios"),
                                          .product(name: "PostHogAI", package: "posthog-ios"),
                                        ]
                                      )
                                    ]
                                `,
                            },
                        ]}
                    />
                    <Markdown>
                        {dedent`
                            In Xcode, add the package under **File > Add Package Dependencies**, then select both the
                            \`PostHog\` and \`PostHogAI\` libraries.
                        `}
                    </Markdown>
                </>
            ),
        },
        {
            title: 'Configure PostHog',
            badge: 'required',
            content: (
                <>
                    <Markdown>
                        {dedent`
                            Set up PostHog once when your app launches. You only need your project token – no AI provider
                            API key is involved, because Apple's on-device model runs on the device.
                        `}
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'swift',
                                file: 'Swift',
                                code: dedent`
                                    import PostHog

                                    let config = PostHogConfig(projectToken: "<ph_project_token>", host: "<ph_client_api_host>")
                                    PostHogSDK.shared.setup(config)
                                `,
                            },
                        ]}
                    />
                </>
            ),
        },
        {
            title: 'Capture model calls',
            badge: 'required',
            content: (
                <>
                    <Markdown>
                        {dedent`
                            Wrap each call on a \`LanguageModelSession\` in \`PostHogAI.capture\`. When the call finishes,
                            PostHog captures an \`$ai_generation\` event for the turn. The call's result and any error it
                            throws are passed through unchanged.
                        `}
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'swift',
                                file: 'Swift',
                                code: dedent`
                                    import FoundationModels
                                    import PostHogAI

                                    let session = LanguageModelSession()

                                    let reply = try await PostHogAI.capture(session, model: "apple-foundation-model", provider: "apple") {
                                        try await session.respond(to: "Suggest a name for my hiking playlist")
                                    }
                                `,
                            },
                        ]}
                    />
                    <Markdown>
                        {dedent`
                            Make exactly one call on the session inside the closure. To stream a response, create the stream
                            and read it inside the closure too:
                        `}
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'swift',
                                file: 'Swift',
                                code: dedent`
                                    var text = ""
                                    try await PostHogAI.capture(session, model: "apple-foundation-model", provider: "apple") {
                                        for try await partial in session.streamResponse(to: prompt) {
                                            text = partial.content
                                        }
                                    }
                                `,
                            },
                        ]}
                    />
                    <CalloutBox type="caution" icon="IconWarning" title="Don't overlap captures on a session">
                        <Markdown>
                            {dedent`
                                Each event counts what the session gained while the closure ran. If two captures run on the
                                same session at once, each one counts the other's tokens and messages.
                            `}
                        </Markdown>
                    </CalloutBox>
                    <Markdown>
                        {dedent`
                            Each event includes the turn's input, output, cached and reasoning tokens (including the model
                            calls the session makes while it uses tools), latency, the tools the session offers, the names
                            of the tools the turn called, the model parameters and, if the turn fails, the error.

                            Every turn of a session shares one \`$ai_trace_id\`, so a conversation shows up as one trace. To
                            group turns differently, or to add your own properties, pass \`properties\`:
                        `}
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'swift',
                                file: 'Swift',
                                code: dedent`
                                    let reply = try await PostHogAI.capture(
                                        session,
                                        model: "apple-foundation-model",
                                        provider: "apple",
                                        properties: ["$ai_trace_id": conversationId, "feature": "playlist-names"]
                                    ) {
                                        try await session.respond(to: prompt)
                                    }
                                `,
                            },
                        ]}
                    />
                    <Markdown>
                        {dedent`
                            PostHog sends these events to its AI endpoint with \`PostHogSDK.captureAi\`, and your
                            \`beforeSend\` hooks run on them like on any other event.
                        `}
                    </Markdown>
                    {NotableGenerationProperties && <NotableGenerationProperties />}
                </>
            ),
        },
        {
            title: 'Choose what to send',
            badge: 'optional',
            content: (
                <>
                    <Markdown>
                        {dedent`
                            Privacy mode is on by default. With it on, events don't include prompts or responses
                            (\`$ai_input\` and \`$ai_output_choices\`), and a failed turn's \`$ai_error\` names only the
                            error's type and case, such as \`GenerationError.exceededContextWindowSize\`, because an error's
                            description can contain the prompt. Token counts, latency, and tool names and definitions are
                            still sent – tool definitions come from your app's code, not from your users.

                            To send prompts, responses and full error descriptions, turn privacy mode off for the call:
                        `}
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'swift',
                                file: 'Swift',
                                code: dedent`
                                    let reply = try await PostHogAI.capture(session, model: "apple-foundation-model", provider: "apple", privacyMode: false) {
                                        try await session.respond(to: prompt)
                                    }
                                `,
                            },
                        ]}
                    />
                    <CalloutBox type="caution" icon="IconWarning" title="Get consent before sending content">
                        <Markdown>
                            {dedent`
                                With privacy mode off, whatever your users type and whatever the model replies is sent to
                                PostHog. Make sure your users have agreed to this, for example in your privacy policy or
                                an in-app setting.
                            `}
                        </Markdown>
                    </CalloutBox>
                </>
            ),
        },
    ]
}

export const AppleFoundationModelsInstallation = createInstallation(getAppleFoundationModelsSteps)
