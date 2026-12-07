import {
    OnboardingComponentsContext,
    createInstallation,
} from 'scenes/settings/environment/OnboardingDocsContentWrapper'

import { StepDefinition } from '../steps'
import { DEFAULT_SNIPPET_METHODS, snippetFunctions } from './_snippets/js-snippet-builder'
import { SDK_DEFAULTS_DATE } from './_snippets/sdkDefaults'

const DEFAULT_FLUTTER_SDK_VERSION = '6.0.0'

export const getFlutterInstallSteps = (
    ctx: OnboardingComponentsContext,
    options?: { minVersion?: string }
): StepDefinition[] => {
    const { CodeBlock, Markdown, Tab, dedent } = ctx
    const flutterSdkVersion = options?.minVersion ?? DEFAULT_FLUTTER_SDK_VERSION

    return [
        {
            title: 'Install the package',
            badge: 'required',
            content: (
                <>
                    <Markdown>Add the PostHog Flutter SDK to your `pubspec.yaml`:</Markdown>
                    <CodeBlock
                        blocks={[
                            {
                                language: 'yaml',
                                file: 'pubspec.yaml',
                                code: dedent`
                                    posthog_flutter: ^${flutterSdkVersion}
                                `,
                            },
                        ]}
                    />
                    <Markdown>`posthog_flutter 6.0` requires Flutter 3.41 or later on every platform.</Markdown>
                    <Markdown>
                        If you embed Flutter in an iOS app as a module (`flutter create -t module`), use Flutter 3.50 or
                        later and build it with `flutter build swift-package`. Earlier Flutter versions install module
                        plugins with CocoaPods, and `posthog_flutter` 6.0 has no podspec, so stay on `posthog_flutter`
                        5.x there.
                    </Markdown>
                </>
            ),
        },
        {
            title: 'Platform setup',
            badge: 'required',
            content: (
                <Tab.Group tabs={['Android', 'iOS/macOS', 'Web']}>
                    <Tab.Panels>
                        <Tab.Panel>
                            <Markdown>Add these values to your `AndroidManifest.xml`:</Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'xml',
                                        file: 'android/app/src/main/AndroidManifest.xml',
                                        code: dedent`
                                          <application>
                                            <activity>
                                              [...]
                                            </activity>
                                            <meta-data android:name="com.posthog.posthog.PROJECT_TOKEN" android:value="<ph_project_token>" />
                                            <meta-data android:name="com.posthog.posthog.POSTHOG_HOST" android:value="<ph_client_api_host>" />
                                            <meta-data android:name="com.posthog.posthog.CAPTURE_APPLICATION_LIFECYCLE_EVENTS" android:value="true" />
                                            <meta-data android:name="com.posthog.posthog.DEBUG" android:value="true" />
                                          </application>
                                        `,
                                    },
                                ]}
                            />
                            <Markdown>
                                posthog_flutter needs a minimum Android SDK version of **23** or higher. New Flutter
                                projects default to 24, so change `android/app/build.gradle` only if your app sets a
                                lower value:
                            </Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'groovy',
                                        file: 'android/app/build.gradle',
                                        code: dedent`
                                          defaultConfig {
                                            minSdkVersion 23
                                            // rest of your config
                                          }
                                        `,
                                    },
                                ]}
                            />
                        </Tab.Panel>
                        <Tab.Panel>
                            <Markdown>Add these values to your `Info.plist`:</Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'xml',
                                        file: 'ios/Runner/Info.plist',
                                        code: dedent`
                                          <dict>
                                            [...]
                                            <key>com.posthog.posthog.PROJECT_TOKEN</key>
                                            <string><ph_project_token></string>
                                            <key>com.posthog.posthog.POSTHOG_HOST</key>
                                            <string><ph_client_api_host></string>
                                            <key>com.posthog.posthog.CAPTURE_APPLICATION_LIFECYCLE_EVENTS</key>
                                            <true/>
                                            <key>com.posthog.posthog.DEBUG</key>
                                            <true/>
                                          </dict>
                                        `,
                                    },
                                ]}
                            />
                            <Markdown>
                                {dedent`
                                    iOS and macOS builds require Xcode 26 or later. Set the minimum deployment target to iOS 15.0, or macOS 12.0 for a macOS app, in Xcode (**Runner > General > Minimum Deployments**). PostHog installs through Swift Package Manager, which is on by default from Flutter 3.44. On Flutter 3.41 to 3.43, or if you turned it off, run \`flutter config --enable-swift-package-manager\`. If you keep a \`Podfile\` for other plugins, set \`platform :ios, '15.0'\` there too (\`platform :osx, '12.0'\` in \`macos/Podfile\`), then run \`flutter build ios --config-only\` (or \`flutter build macos --config-only\`).
                                `}
                            </Markdown>
                        </Tab.Panel>
                        <Tab.Panel>
                            <Markdown>Add these values in `index.html`:</Markdown>
                            <CodeBlock
                                blocks={[
                                    {
                                        language: 'html',
                                        file: 'web/index.html',
                                        code: dedent`
                                          <!DOCTYPE html>
                                          <html>
                                            <head>
                                              ...
                                              <script>
                                                ${snippetFunctions(DEFAULT_SNIPPET_METHODS)}
                                                posthog.init('<ph_project_token>', {
                                                    api_host: '<ph_client_api_host>',
                                                    defaults: '${SDK_DEFAULTS_DATE}',
                                                })
                                              </script>
                                            </head>
                                            <body>
                                              ...
                                            </body>
                                          </html>
                                        `,
                                    },
                                ]}
                            />
                        </Tab.Panel>
                    </Tab.Panels>
                </Tab.Group>
            ),
        },
    ]
}

export const getFlutterEventStep = (ctx: OnboardingComponentsContext): StepDefinition => {
    const { CodeBlock, Markdown, dedent } = ctx

    return {
        title: 'Send events',
        badge: 'recommended',
        content: (
            <>
                <Markdown>
                    Once installed, PostHog will automatically start capturing events. You can also manually send events
                    to test your integration:
                </Markdown>
                <CodeBlock
                    blocks={[
                        {
                            language: 'dart',
                            file: 'Dart',
                            code: dedent`
                                    import 'package:posthog_flutter/posthog_flutter.dart';

                                    await Posthog().capture(
                                        eventName: 'button_clicked',
                                        properties: {
                                          'button_name': 'signup'
                                        }
                                    );
                                `,
                        },
                    ]}
                />
            </>
        ),
    }
}

export const getFlutterSteps = (
    ctx: OnboardingComponentsContext,
    options?: { minVersion?: string }
): StepDefinition[] => [...getFlutterInstallSteps(ctx, options), getFlutterEventStep(ctx)]

export const FlutterInstallation = createInstallation(getFlutterSteps)
