import {
    OnboardingComponentsContext,
    createInstallation,
} from 'scenes/settings/environment/OnboardingDocsContentWrapper'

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
            title: 'Create a tracked session',
            badge: 'required',
            content: (
                <>
                    <Markdown>
                        {dedent`
                            Import \`PostHogAI\` and add \`postHog:\` to the \`LanguageModelSession\` initializer you
                            already use. Then use the session as usual – \`respond\` and \`streamResponse\` don't change.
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

                                    let session = LanguageModelSession(tools: [WeatherTool()], instructions: "Be brief.", postHog: .shared)

                                    let reply = try await session.respond(to: "What's the weather in Lisbon?")

                                    var text = ""
                                    for try await partial in session.streamResponse(to: "And tomorrow?") {
                                        text = partial.content
                                    }
                                `,
                            },
                        ]}
                    />
                    <Markdown>
                        {dedent`
                            \`postHog:\` works with each of Apple's initializers: instructions as \`Instructions\` or a
                            \`String\`, instructions built in a closure (the PostHog options come before the closure), or a
                            saved \`Transcript\`. When you continue a saved transcript, its earlier turns don't produce
                            events of their own. With privacy mode off, though, each turn's \`$ai_input\` holds the whole
                            conversation the model sees, so the next turn sends the saved history too. Turn privacy mode
                            on, or start a fresh session, if that history shouldn't be sent.

                            Each turn – from a prompt to the model's answer – is captured as an \`$ai_generation\` event
                            with its tokens (across every model call in a tool loop, including cached and reasoning
                            tokens), latency, time to first token, the tools the session offers, the names of the tools it
                            called, the model parameters and, if a model call fails, the error. Each tool call is also
                            captured as an \`$ai_span\` event in the same trace as its turn, with its latency, and it's
                            marked as an error if the tool fails. The tool's own error is thrown to your app, not sent to
                            PostHog. Each turn is its own trace, and all of a session's events share one
                            \`$ai_session_id\`, so a conversation shows up as one session.

                            Events are captured shortly after each turn ends. PostHog sends them to its AI endpoint with
                            \`PostHogSDK.captureAi\`, and your \`beforeSend\` hooks run on them like on any other event.

                            If you call \`reset()\` or \`optOut()\` while a turn is running, that turn's events aren't
                            sent, so they can't be attributed to the wrong user. With \`reuseAnonymousId\` on, \`reset()\`
                            keeps the anonymous ID, so a turn a guest started is sent under the next user who logs in,
                            like any other event from that ID. If an anonymous user logs in with
                            \`identify()\` mid-turn, the turn is still sent, under their identified user. Calling
                            \`optOut()\` and then \`optIn()\` within the same turn isn't noticed, so that turn is sent.

                            Wait for a response to finish before sending the next prompt. Foundation Models rejects a
                            prompt sent while the session is still responding, and that rejected prompt isn't captured.
                        `}
                    </Markdown>
                    {NotableGenerationProperties && <NotableGenerationProperties />}
                </>
            ),
        },
        {
            title: 'Set options',
            badge: 'optional',
            content: (
                <>
                    <Markdown>
                        {dedent`
                            Every option after \`postHog:\` is optional:

                            - \`postHogPrivacyMode\` – leaves content out of events. Defaults to \`false\`. See the next step.
                            - \`postHogProperties\` – properties to add to every event from the session, such as
                              \`["feature": "chat"]\`. They override the built-in properties and are sent even in privacy mode,
                              so only add values you intend to send to PostHog.
                            - \`postHogSessionId\` – the \`$ai_session_id\` that groups the session's turns. Defaults to a
                              new ID for each session. Pass the same ID to several sessions, such as one restored from a
                              transcript, to show them as one conversation.
                            - \`postHogModelOverride\` and \`postHogProviderOverride\` – the model and provider to report.
                              They default to \`"apple-foundation-model"\` and \`"apple"\` for Apple's on-device model, and
                              \`"apple-private-cloud-compute"\` for Private Cloud Compute. Set them when you use another
                              model, so PostHog can look up its pricing.
                        `}
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'swift',
                                file: 'Swift',
                                code: dedent`
                                    let session = LanguageModelSession(
                                        instructions: "Suggest playlist names.",
                                        postHog: .shared,
                                        postHogProperties: ["feature": "playlist-names"],
                                        postHogSessionId: conversationId
                                    )
                                `,
                            },
                        ]}
                    />
                    <CalloutBox type="fyi" icon="IconInfo" title="Sessions you don't create">
                        <Markdown>
                            {dedent`
                                Only sessions created with \`postHog:\` are captured. Sessions that a third-party package
                                creates inside its own code can't be tracked.
                            `}
                        </Markdown>
                    </CalloutBox>
                </>
            ),
        },
        {
            title: 'Use other models',
            badge: 'optional',
            content: (
                <>
                    <Markdown>
                        {dedent`
                            Tracking works with any model that runs through \`LanguageModelSession\`. On iOS 27, any type
                            that conforms to Apple's \`LanguageModel\` protocol can back a session – pass it as \`model:\`,
                            and set \`postHogModelOverride\` and \`postHogProviderOverride\`:
                        `}
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'swift',
                                file: 'Swift',
                                code: dedent`
                                    let session = LanguageModelSession(
                                        model: MyProviderModel(),
                                        postHog: .shared,
                                        postHogModelOverride: "gpt-5",
                                        postHogProviderOverride: "openai"
                                    )
                                `,
                            },
                        ]}
                    />
                    <Markdown>
                        {dedent`
                            - Without the overrides, the model is reported by its Swift type name with no provider, so
                              PostHog can't calculate its cost.
                            - Token counts appear only if the model reports its usage.
                            - Tool spans need a model that supports tool calling.

                            Models you call outside \`LanguageModelSession\`, such as through a provider's own SDK, aren't
                            captured automatically. Send those events yourself with
                            [\`captureAi\`](https://posthog.com/docs/ai-observability/large-events).
                        `}
                    </Markdown>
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
                            By default, events include the conversation: prompts and responses (\`$ai_input\` and
                            \`$ai_output_choices\`), tool arguments and results, and full error descriptions. Tool
                            arguments and results are sent as the model sees them – strings as they are and
                            \`@Generable\` values as JSON. Results of other types are left out.

                            To leave content out, turn privacy mode on for the session. Events then don't include prompts,
                            responses, or tool arguments and results, and an error is reported without its message, which
                            can contain the prompt: a Swift error by its type and case, such as
                            \`GenerationError.exceededContextWindowSize\`, and an \`NSError\` – for example when the model
                            fails to load – by its domain and code plus those of its innermost underlying error. Token
                            counts, latency, and tool names and definitions (\`$ai_tools\`) are still sent. Keep user data
                            out of tool descriptions and argument schemas, or remove \`$ai_tools\` in \`beforeSend\`.
                        `}
                    </Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'swift',
                                file: 'Swift',
                                code: dedent`
                                    let session = LanguageModelSession(instructions: "Be brief.", postHog: .shared, postHogPrivacyMode: true)
                                `,
                            },
                        ]}
                    />
                    <CalloutBox type="caution" icon="IconWarning" title="Get consent before sending content">
                        <Markdown>
                            {dedent`
                                Unless you turn privacy mode on, whatever your users type and whatever the model replies is
                                sent to PostHog. Make sure your users have agreed to this, for example in your privacy
                                policy or an in-app setting. A turn's \`$ai_input\` includes the session's earlier turns, so
                                if a user opts in after chatting with capture off, start a fresh \`LanguageModelSession\`
                                without the previous transcript.
                            `}
                        </Markdown>
                    </CalloutBox>
                </>
            ),
        },
    ]
}

export const AppleFoundationModelsInstallation = createInstallation(getAppleFoundationModelsSteps)
