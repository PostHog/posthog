import {
    OnboardingComponentsContext,
    createInstallation,
} from 'scenes/settings/environment/OnboardingDocsContentWrapper'

import { StepDefinition } from '../steps'

export const getManualSteps = (ctx: OnboardingComponentsContext): StepDefinition[] => {
    const { Markdown, Tab, CodeBlock, snippets, dedent } = ctx

    const GenerationEvent = snippets?.GenerationEvent
    const TraceEvent = snippets?.TraceEvent
    const SpanEvent = snippets?.SpanEvent
    const EmbeddingEvent = snippets?.EmbeddingEvent

    const languages = [
        { key: 'API', label: 'API' },
        { key: 'Node.js', label: 'Node.js' },
        { key: 'Python', label: 'Python' },
        { key: 'Go', label: 'Go' },
        { key: 'Ruby', label: 'Ruby' },
        { key: 'PHP', label: 'PHP' },
        { key: 'Android', label: 'Android' },
        { key: 'iOS', label: 'iOS' },
        { key: 'Flutter', label: 'Flutter' },
        { key: 'React Native', label: 'React Native' },
    ]

    return [
        {
            title: 'Capture LLM events manually',
            content: (
                <>
                    <Markdown>
                        {dedent`
                            If you use a different server-side SDK or a mobile SDK, or prefer to use the API, capture the
                            data manually. Call your SDK's AI capture method: \`captureAi\` in Node.js, Android, iOS,
                            Flutter, and React Native, \`capture_ai\` in Python, or \`EnqueueAI\` in Go. Ruby and PHP use
                            \`capture\`. You can also use the [capture API](https://posthog.com/docs/api/capture).

                            \`$ai_trace_id\` groups the events of one LLM interaction into a trace.
                            \`$ai_session_id\` is optional and groups related traces into a session, which is what the
                            Sessions tab reads. Set it if your product has multi-turn conversations. Workloads that
                            finish in a single trace, like batch jobs or one-shot generation, do not need it. Send it
                            as \`null\` on those to say so explicitly, which tells the instrumentation checklist the
                            workload is complete rather than missing a session id.
                        `}
                    </Markdown>

                    <Tab.Group tabs={languages.map((l) => l.label)}>
                        <Tab.List>
                            {languages.map((l) => (
                                <Tab key={l.key}>{l.label}</Tab>
                            ))}
                        </Tab.List>
                        <Tab.Panels>
                            {languages.map((l) => (
                                <Tab.Panel key={l.key}>
                                    <>
                                        {l.key === 'Node.js' && (
                                            <>
                                                <Markdown>### 1. Install</Markdown>
                                                <CodeBlock language="bash" code="npm install posthog-node@6" />

                                                <Markdown>### 2. Initialize PostHog</Markdown>
                                                <CodeBlock
                                                    language="javascript"
                                                    code={dedent`
                                                        import { PostHog } from 'posthog-node'

                                                        const client = new PostHog('<ph_project_token>', {
                                                            host: '<ph_client_api_host>'
                                                        })
                                                    `}
                                                />

                                                <Markdown>### 3. Capture Event</Markdown>
                                                <CodeBlock
                                                    language="javascript"
                                                    code={dedent`
                                                        // After your LLM call
                                                        client.captureAi({
                                                            distinctId: 'user_123',
                                                            event: '$ai_generation',
                                                            properties: {
                                                                $ai_trace_id: 'trace_id_here',
                                                                $ai_session_id: 'conversation-abc', // optional: groups traces into one session
                                                                $ai_model: 'gpt-5-mini',
                                                                $ai_provider: 'openai',
                                                                $ai_input: [{ role: 'user', content: 'Tell me a fun fact about hedgehogs' }],
                                                                $ai_input_tokens: 10,
                                                                $ai_output_choices: [{ role: 'assistant', content: 'Hedgehogs have around 5,000 to 7,000 spines on their backs!' }],
                                                                $ai_output_tokens: 20,
                                                                $ai_latency: 1.5,
                                                                // For streaming responses, also include:
                                                                // $ai_stream: true,
                                                                // $ai_time_to_first_token: 0.25
                                                            }
                                                        })

                                                        client.shutdown()
                                                    `}
                                                />
                                            </>
                                        )}

                                        {l.key === 'Python' && (
                                            <>
                                                <Markdown>### 1. Install</Markdown>
                                                <CodeBlock language="bash" code="pip install posthog~=8.0" />

                                                <Markdown>### 2. Initialize PostHog</Markdown>
                                                <CodeBlock
                                                    language="python"
                                                    code={dedent`
                                                        from posthog import Posthog

                                                        posthog = Posthog("<ph_project_token>", host="<ph_client_api_host>")
                                                    `}
                                                />

                                                <Markdown>### 3. Capture Event</Markdown>
                                                <CodeBlock
                                                    language="python"
                                                    code={dedent`
                                                        # After your LLM call
                                                        posthog.capture_ai(
                                                            distinct_id='user_123',
                                                            event='$ai_generation',
                                                            properties={
                                                                '$ai_trace_id': 'trace_id_here',
                                                                '$ai_session_id': 'conversation-abc',  # optional: groups traces into one session
                                                                '$ai_model': 'gpt-5-mini',
                                                                '$ai_provider': 'openai',
                                                                '$ai_input': [{'role': 'user', 'content': 'Tell me a fun fact about hedgehogs'}],
                                                                '$ai_input_tokens': 10,
                                                                '$ai_output_choices': [{'role': 'assistant', 'content': 'Hedgehogs have around 5,000 to 7,000 spines on their backs!'}],
                                                                '$ai_output_tokens': 20,
                                                                '$ai_latency': 1.5,
                                                                # For streaming responses, also include:
                                                                # '$ai_stream': True,
                                                                # '$ai_time_to_first_token': 0.25
                                                            }
                                                        )
                                                    `}
                                                />
                                            </>
                                        )}

                                        {l.key === 'Go' && (
                                            <>
                                                <Markdown>### 1. Install</Markdown>
                                                <CodeBlock
                                                    language="bash"
                                                    code="go get github.com/posthog/posthog-go/v2"
                                                />

                                                <Markdown>### 2. Initialize PostHog</Markdown>
                                                <CodeBlock
                                                    language="go"
                                                    code={dedent`
                                                        import "github.com/posthog/posthog-go/v2"

                                                        client, _ := posthog.NewWithConfig("<ph_project_token>", posthog.Config{
                                                            Endpoint: "<ph_client_api_host>",
                                                        })
                                                        defer client.Close()
                                                    `}
                                                />

                                                <Markdown>### 3. Capture Event</Markdown>
                                                <CodeBlock
                                                    language="go"
                                                    code={dedent`
                                                        // After your LLM call
                                                        client.EnqueueAI(posthog.Capture{
                                                            DistinctId: "user_123",
                                                            Event:      "$ai_generation",
                                                            Properties: map[string]interface{}{
                                                                "$ai_trace_id":        "trace_id_here",
                                                                // $ai_session_id is optional: it groups traces into one session
                                                                "$ai_session_id":      "conversation-abc",
                                                                "$ai_model":           "gpt-5-mini",
                                                                "$ai_provider":        "openai",
                                                                "$ai_input_tokens":    10,
                                                                "$ai_output_tokens":   20,
                                                                "$ai_latency":         1.5,
                                                                // For streaming responses, also include:
                                                                // "$ai_stream":              true,
                                                                // "$ai_time_to_first_token": 0.25,
                                                            },
                                                        })
                                                    `}
                                                />
                                            </>
                                        )}

                                        {l.key === 'Ruby' && (
                                            <>
                                                <Markdown>### 1. Install</Markdown>
                                                <CodeBlock
                                                    language="bash"
                                                    code="gem install posthog-ruby -v '~> 3.0'"
                                                />

                                                <Markdown>### 2. Initialize PostHog</Markdown>
                                                <CodeBlock
                                                    language="ruby"
                                                    code={dedent`
                                                        require 'posthog'

                                                        posthog = PostHog::Client.new({
                                                            api_key: '<ph_project_token>',
                                                            host: '<ph_client_api_host>'
                                                        })
                                                    `}
                                                />

                                                <Markdown>### 3. Capture Event</Markdown>
                                                <CodeBlock
                                                    language="ruby"
                                                    code={dedent`
                                                        # After your LLM call
                                                        posthog.capture({
                                                            distinct_id: 'user_123',
                                                            event: '$ai_generation',
                                                            properties: {
                                                            '$ai_trace_id' => 'trace_id_here',
                                                            '$ai_session_id' => 'conversation-abc', # optional: groups traces into one session
                                                            '$ai_model' => 'gpt-5-mini',
                                                            '$ai_provider' => 'openai',
                                                            '$ai_input_tokens' => 10,
                                                            '$ai_output_tokens' => 20,
                                                            '$ai_latency' => 1.5
                                                            # For streaming responses, also include:
                                                            # '$ai_stream' => true,
                                                            # '$ai_time_to_first_token' => 0.25
                                                            }
                                                        })
                                                    `}
                                                />
                                            </>
                                        )}

                                        {l.key === 'PHP' && (
                                            <>
                                                <Markdown>### 1. Install</Markdown>
                                                <CodeBlock
                                                    language="bash"
                                                    code='composer require "posthog/posthog-php:^4.0"'
                                                />

                                                <Markdown>### 2. Initialize PostHog</Markdown>
                                                <CodeBlock
                                                    language="php"
                                                    code={dedent`
                                                        <?php
                                                        require_once __DIR__ . '/vendor/autoload.php';
                                                        use PostHog\\PostHog;

                                                        PostHog::init('<ph_project_token>', [
                                                            'host' => '<ph_client_api_host>'
                                                        ]);
                                                    `}
                                                />

                                                <Markdown>### 3. Capture Event</Markdown>
                                                <CodeBlock
                                                    language="php"
                                                    code={dedent`
                                                        // After your LLM call
                                                        PostHog::capture([
                                                            'distinctId' => 'user_123',
                                                            'event' => '$ai_generation',
                                                            'properties' => [
                                                                '$ai_trace_id' => 'trace_id_here',
                                                                '$ai_session_id' => 'conversation-abc', // optional: groups traces into one session
                                                                '$ai_model' => 'gpt-5-mini',
                                                                '$ai_provider' => 'openai',
                                                                '$ai_input_tokens' => 10,
                                                                '$ai_output_tokens' => 20,
                                                                '$ai_latency' => 1.5
                                                                // For streaming responses, also include:
                                                                // '$ai_stream' => true,
                                                                // '$ai_time_to_first_token' => 0.25
                                                            ]
                                                        ]);
                                                    `}
                                                />
                                            </>
                                        )}

                                        {l.key === 'Android' && (
                                            <>
                                                <Markdown>
                                                    {dedent`
                                                        Requires posthog-android 4.0 or later. \`captureAi\` sends events to
                                                        PostHog's AI endpoint, which accepts much larger events than
                                                        \`capture\`. The SDK doesn't redact prompts or outputs, so use
                                                        \`beforeSend\` to remove anything you don't want to send.
                                                    `}
                                                </Markdown>

                                                <Markdown>### 1. Install</Markdown>
                                                <CodeBlock
                                                    language="kotlin"
                                                    code={dedent`
                                                        dependencies {
                                                            implementation("com.posthog:posthog-android:4.+")
                                                        }
                                                    `}
                                                />

                                                <Markdown>### 2. Initialize PostHog</Markdown>
                                                <CodeBlock
                                                    language="kotlin"
                                                    code={dedent`
                                                        // In your Application's onCreate()
                                                        val config = PostHogAndroidConfig(
                                                            projectToken = "<ph_project_token>",
                                                            host = "<ph_client_api_host>"
                                                        )
                                                        PostHogAndroid.setup(this, config)
                                                    `}
                                                />

                                                <Markdown>### 3. Capture Event</Markdown>
                                                <CodeBlock
                                                    language="kotlin"
                                                    code={dedent`
                                                        // After your LLM call. Returns the event's uuid, or null if it wasn't queued
                                                        // (for example, the user opted out).
                                                        val eventId = PostHog.captureAi(
                                                            "\\$ai_generation",
                                                            properties = mapOf(
                                                                "\\$ai_trace_id" to "trace_id_here",
                                                                "\\$ai_session_id" to "conversation-abc", // optional: groups traces into one session
                                                                "\\$ai_model" to "gpt-5-mini",
                                                                "\\$ai_provider" to "openai",
                                                                "\\$ai_input" to listOf(mapOf("role" to "user", "content" to "Tell me a fun fact about hedgehogs")),
                                                                "\\$ai_input_tokens" to 10,
                                                                "\\$ai_output_choices" to listOf(mapOf("role" to "assistant", "content" to "Hedgehogs have around 5,000 to 7,000 spines on their backs!")),
                                                                "\\$ai_output_tokens" to 20,
                                                                "\\$ai_latency" to 1.5,
                                                                // For streaming responses, also include:
                                                                // "\\$ai_stream" to true,
                                                                // "\\$ai_time_to_first_token" to 0.25,
                                                            ),
                                                        )
                                                    `}
                                                />
                                            </>
                                        )}

                                        {l.key === 'iOS' && (
                                            <>
                                                <Markdown>
                                                    {dedent`
                                                        Requires posthog-ios 4.0 or later. \`captureAi\` sends events to
                                                        PostHog's AI endpoint, which accepts much larger events than
                                                        \`capture\`. The SDK doesn't redact prompts or outputs, so use
                                                        \`beforeSend\` to remove anything you don't want to send.
                                                    `}
                                                </Markdown>

                                                <Markdown>### 1. Install</Markdown>
                                                <CodeBlock
                                                    language="swift"
                                                    code={dedent`
                                                        dependencies: [
                                                          .package(url: "https://github.com/PostHog/posthog-ios.git", from: "4.0.0")
                                                        ]
                                                    `}
                                                />

                                                <Markdown>### 2. Initialize PostHog</Markdown>
                                                <CodeBlock
                                                    language="swift"
                                                    code={dedent`
                                                        let config = PostHogConfig(
                                                            projectToken: "<ph_project_token>",
                                                            host: "<ph_client_api_host>"
                                                        )
                                                        PostHogSDK.shared.setup(config)
                                                    `}
                                                />

                                                <Markdown>### 3. Capture Event</Markdown>
                                                <CodeBlock
                                                    language="swift"
                                                    code={dedent`
                                                        // After your LLM call. Returns the event's UUID, or nil if it wasn't queued
                                                        // (for example, the user opted out).
                                                        let eventId = PostHogSDK.shared.captureAi(
                                                            "$ai_generation",
                                                            properties: [
                                                                "$ai_trace_id": "trace_id_here",
                                                                "$ai_session_id": "conversation-abc", // optional: groups traces into one session
                                                                "$ai_model": "gpt-5-mini",
                                                                "$ai_provider": "openai",
                                                                "$ai_input": [["role": "user", "content": "Tell me a fun fact about hedgehogs"]],
                                                                "$ai_input_tokens": 10,
                                                                "$ai_output_choices": [["role": "assistant", "content": "Hedgehogs have around 5,000 to 7,000 spines on their backs!"]],
                                                                "$ai_output_tokens": 20,
                                                                "$ai_latency": 1.5,
                                                                // For streaming responses, also include:
                                                                // "$ai_stream": true,
                                                                // "$ai_time_to_first_token": 0.25,
                                                            ]
                                                        )
                                                    `}
                                                />
                                            </>
                                        )}

                                        {l.key === 'Flutter' && (
                                            <>
                                                <Markdown>
                                                    {dedent`
                                                        Requires posthog_flutter 6.0 or later. \`captureAi\` sends events to
                                                        PostHog's AI endpoint, which accepts much larger events than
                                                        \`capture\`. The SDK doesn't redact prompts or outputs, so use
                                                        \`beforeSend\` to remove anything you don't want to send. On web,
                                                        \`captureAi\` sends nothing and returns \`null\`.
                                                    `}
                                                </Markdown>

                                                <Markdown>### 1. Install</Markdown>
                                                <CodeBlock
                                                    language="yaml"
                                                    code={dedent`
                                                        dependencies:
                                                          posthog_flutter: ^6.0.0
                                                    `}
                                                />

                                                <Markdown>### 2. Initialize PostHog</Markdown>
                                                <CodeBlock
                                                    language="dart"
                                                    code={dedent`
                                                        final config = PostHogConfig('<ph_project_token>')
                                                          ..host = '<ph_client_api_host>';
                                                        await Posthog().setup(config);
                                                    `}
                                                />

                                                <Markdown>### 3. Capture Event</Markdown>
                                                <CodeBlock
                                                    language="dart"
                                                    code={dedent`
                                                        // After your LLM call. Returns the event's UUID, or null if it wasn't queued
                                                        // (for example, the user opted out).
                                                        final eventId = await Posthog().captureAi(
                                                          eventName: r'$ai_generation',
                                                          properties: {
                                                            r'$ai_trace_id': 'trace_id_here',
                                                            r'$ai_session_id': 'conversation-abc', // optional: groups traces into one session
                                                            r'$ai_model': 'gpt-5-mini',
                                                            r'$ai_provider': 'openai',
                                                            r'$ai_input': [
                                                              {'role': 'user', 'content': 'Tell me a fun fact about hedgehogs'},
                                                            ],
                                                            r'$ai_input_tokens': 10,
                                                            r'$ai_output_choices': [
                                                              {'role': 'assistant', 'content': 'Hedgehogs have around 5,000 to 7,000 spines on their backs!'},
                                                            ],
                                                            r'$ai_output_tokens': 20,
                                                            r'$ai_latency': 1.5,
                                                            // For streaming responses, also include:
                                                            // r'$ai_stream': true,
                                                            // r'$ai_time_to_first_token': 0.25,
                                                          },
                                                        );
                                                    `}
                                                />
                                            </>
                                        )}

                                        {l.key === 'React Native' && (
                                            <>
                                                <Markdown>
                                                    {dedent`
                                                        Requires posthog-react-native 5.0 or later. \`captureAi\` sends events to
                                                        PostHog's AI endpoint, which accepts much larger events than
                                                        \`capture\`. The SDK doesn't redact prompts or outputs, so use
                                                        \`before_send\` to remove anything you don't want to send.
                                                    `}
                                                </Markdown>

                                                <Markdown>### 1. Install</Markdown>
                                                <CodeBlock
                                                    language="bash"
                                                    code={dedent`
                                                        npx expo install posthog-react-native@5 expo-file-system expo-application expo-device expo-localization
                                                    `}
                                                />

                                                <Markdown>### 2. Initialize PostHog</Markdown>
                                                <CodeBlock
                                                    language="javascript"
                                                    code={dedent`
                                                        import PostHog from 'posthog-react-native'

                                                        export const posthog = new PostHog('<ph_project_token>', {
                                                            host: '<ph_client_api_host>'
                                                        })
                                                    `}
                                                />

                                                <Markdown>### 3. Capture Event</Markdown>
                                                <CodeBlock
                                                    language="javascript"
                                                    code={dedent`
                                                        // After your LLM call. Returns the event's UUID, or undefined if it wasn't queued
                                                        // (for example, the user opted out).
                                                        const eventId = posthog.captureAi('$ai_generation', {
                                                            $ai_trace_id: 'trace_id_here',
                                                            $ai_session_id: 'conversation-abc', // optional: groups traces into one session
                                                            $ai_model: 'gpt-5-mini',
                                                            $ai_provider: 'openai',
                                                            $ai_input: [{ role: 'user', content: 'Tell me a fun fact about hedgehogs' }],
                                                            $ai_input_tokens: 10,
                                                            $ai_output_choices: [{ role: 'assistant', content: 'Hedgehogs have around 5,000 to 7,000 spines on their backs!' }],
                                                            $ai_output_tokens: 20,
                                                            $ai_latency: 1.5,
                                                            // For streaming responses, also include:
                                                            // $ai_stream: true,
                                                            // $ai_time_to_first_token: 0.25,
                                                        })
                                                    `}
                                                />
                                            </>
                                        )}

                                        {l.key === 'API' && (
                                            <>
                                                <Markdown>### Capture via API</Markdown>
                                                <CodeBlock
                                                    language="bash"
                                                    code={dedent`
                                                        curl -X POST "<ph_client_api_host>/i/v0/e/" \\
                                                                -H "Content-Type: application/json" \\
                                                                -d '{
                                                                    "api_key": "<ph_project_token>",
                                                                    "event": "$ai_generation",
                                                                    "properties": {
                                                                        "distinct_id": "user_123",
                                                                        "$ai_trace_id": "trace_id_here",
                                                                        "$ai_session_id": "conversation-abc",
                                                                        "$ai_model": "gpt-5-mini",
                                                                        "$ai_provider": "openai",
                                                                        "$ai_input": [{"role": "user", "content": "Tell me a fun fact about hedgehogs"}],
                                                                        "$ai_input_tokens": 10,
                                                                        "$ai_output_choices": [{"role": "assistant", "content": "Hedgehogs have around 5,000 to 7,000 spines on their backs!"}],
                                                                        "$ai_output_tokens": 20,
                                                                        "$ai_latency": 1.5,
                                                                        "$ai_stream": true,
                                                                        "$ai_time_to_first_token": 0.25
                                                                    }
                                                                }'
                                                    `}
                                                />
                                            </>
                                        )}
                                    </>
                                </Tab.Panel>
                            ))}
                        </Tab.Panels>
                    </Tab.Group>
                </>
            ),
        },
        {
            title: 'Event properties',
            content: (
                <>
                    <Markdown>
                        Each event type has specific properties. See the tabs below for detailed property documentation
                        for each event type.
                    </Markdown>

                    <Tab.Group tabs={['Generation', 'Trace', 'Span', 'Embedding']}>
                        <Tab.List>
                            <Tab>Generation</Tab>
                            <Tab>Trace</Tab>
                            <Tab>Span</Tab>
                            <Tab>Embedding</Tab>
                        </Tab.List>
                        <Tab.Panels>
                            <Tab.Panel>{GenerationEvent && <GenerationEvent />}</Tab.Panel>
                            <Tab.Panel>{TraceEvent && <TraceEvent />}</Tab.Panel>
                            <Tab.Panel>{SpanEvent && <SpanEvent />}</Tab.Panel>
                            <Tab.Panel>{EmbeddingEvent && <EmbeddingEvent />}</Tab.Panel>
                        </Tab.Panels>
                    </Tab.Group>
                </>
            ),
        },
    ]
}

export const ManualInstallation = createInstallation(getManualSteps)
