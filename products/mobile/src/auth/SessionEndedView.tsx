import { type ReactElement, useEffect, useState } from 'react'
import { ActivityIndicator, Text, View } from 'react-native'

import { AccountActionButton } from '@/features/accounts/AccountActionButton'
import { AccountIdentity } from '@/features/accounts/AccountIdentity'
import { accountLabel, nextAccountAfterSignOut } from '@/features/accounts/accountLabel'
import { postAccountNotice } from '@/features/accounts/accountNotices'
import { useAccountSwitch } from '@/features/accounts/useAccountSwitch'
import { SignOutConfirm } from '@/features/settings/SignOutConfirm'
import { track } from '@/lib/analytics'
import { toError } from '@/lib/errors'
import { useAsyncAction } from '@/lib/useAsyncAction'
import { ChevronRightIcon } from '@/ui/icons/ChevronRightIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { radii, type } from '@/ui/tokens'

import { AccountNeedsSignInError, AccountUnavailableError, type StoredAccount, useAuthStore } from './authStore'
import { SignInFrame } from './SignInFrame'

interface SessionEndedViewProps {
    /** The account whose session expired. It stays on the phone until a new sign-in or a sign out. */
    account: StoredAccount
    /** Opens the form for `target`: this account, or another one that needs a new sign-in. */
    onSignInAgain: (target: StoredAccount) => void
}

/** The sign-in screen after an expiry: names the account, and offers its sign-in, the other accounts, or a sign out. */
export function SessionEndedView({ account, onSignInAgain }: SessionEndedViewProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const accounts = useAuthStore((state) => state.accounts)
    // An account that needs a sign-in stays listed, so a switch the server refuses leaves it with Sign in again.
    const others = accounts.filter((candidate) => candidate.key !== account.key)
    const usable = others.filter((candidate) => !candidate.needsSignIn)
    const accountSwitch = useAccountSwitch('sign_in')
    const [confirming, setConfirming] = useState(false)
    const [signOutError, setSignOutError] = useState<string | null>(null)
    const busy = accountSwitch.pending !== null

    // biome-ignore lint/correctness/useExhaustiveDependencies: one event per expired account shown.
    useEffect(() => {
        track('mobile_session_ended_shown', { account_count: accounts.length, other_accounts: others.length })
    }, [account.key])

    // The store removes only this account, and while signed out no account is active. This switches to the next one
    // first: removing the account ends this screen, so a failed switch could not show its error here afterwards.
    const signOut = useAsyncAction(async () => {
        setSignOutError(null)
        const left = accountLabel(account, accounts)
        try {
            const tried = new Set([account.key])
            let next = nextAccountAfterSignOut(useAuthStore.getState().accounts, account.key)
            let switched = false
            while (next && !tried.has(next.key)) {
                tried.add(next.key)
                try {
                    await useAuthStore.getState().switchAccount(next.key, { from: 'sign_out' })
                    switched = true
                    break
                } catch (error) {
                    if (!(error instanceof AccountNeedsSignInError || error instanceof AccountUnavailableError)) {
                        throw error
                    }
                    // That account cannot be used now, so the next candidate is another account.
                    next = nextAccountAfterSignOut(
                        useAuthStore.getState().accounts.filter((candidate) => !tried.has(candidate.key)),
                        account.key
                    )
                }
            }
            await useAuthStore.getState().signOutAccount(account.key)
            const { activeAccountKey, status } = useAuthStore.getState()
            if (switched && next && activeAccountKey === next.key && status === 'signed_in') {
                postAccountNotice({ kind: 'signed_out', left })
            }
        } catch (error) {
            setSignOutError(toError(error).message)
        }
    })

    const signInAgain = (): void => {
        track('mobile_session_ended_action', { action: 'sign_in_again' })
        onSignInAgain(account)
    }
    const signInOther = (other: StoredAccount): void => {
        track('mobile_session_ended_action', { action: 'sign_in_other' })
        onSignInAgain(other)
    }
    const switchTo = (key: string): void => {
        track('mobile_session_ended_action', { action: 'switch' })
        void accountSwitch.run({ key })
    }

    return (
        <SignInFrame ribbonHost={account.host} testID="session-ended-screen">
            <View style={styles.card}>
                <View style={styles.identity}>
                    <AccountIdentity account={account} size="large" />
                </View>
                <Text style={styles.heading} accessibilityRole="header">
                    Your session ended
                </Text>
                <Text style={styles.body}>
                    {usable.length > 0
                        ? 'Sign in again to keep using this account. Your other accounts stay signed in.'
                        : 'Sign in again to keep using this account.'}
                </Text>
                <View style={styles.primary}>
                    <Pressable44
                        onPress={signInAgain}
                        disabled={busy || signOut.pending}
                        pressedBackground={colors.accentHover}
                        style={styles.primaryPressable}
                        testID="session-ended-sign-in"
                    >
                        <Text style={styles.primaryText}>Sign in again</Text>
                    </Pressable44>
                </View>
                {others.length > 0 ? (
                    <>
                        <View style={styles.divider} />
                        <Text style={[type.eyebrow, styles.eyebrow]}>OR SWITCH TO</Text>
                        {others.map((other) => {
                            const switching = accountSwitch.pending?.key === other.key
                            if (other.needsSignIn) {
                                return (
                                    <View
                                        key={other.key}
                                        style={styles.row}
                                        testID={`session-ended-expired-${other.key}`}
                                    >
                                        <AccountIdentity account={other} size="regular" />
                                        <AccountActionButton
                                            label="Sign in again"
                                            onPress={() => signInOther(other)}
                                            disabled={busy || signOut.pending}
                                            accessibilityLabel={`Sign in again to ${accountLabel(other, accounts)}`}
                                            testID={`session-ended-sign-in-${other.key}`}
                                        />
                                    </View>
                                )
                            }
                            return (
                                <View key={other.key}>
                                    <Pressable44
                                        onPress={() => switchTo(other.key)}
                                        disabled={busy || signOut.pending}
                                        accessibilityLabel={`Switch to ${accountLabel(other, accounts)}`}
                                        accessibilityState={{ busy: switching, disabled: busy || signOut.pending }}
                                        pressedBackground={colors.background}
                                        style={styles.row}
                                        testID={`session-ended-switch-${other.key}`}
                                    >
                                        <AccountIdentity account={other} size="regular" />
                                        {switching ? (
                                            <ActivityIndicator color={colors.ink} accessibilityLabel="Switching" />
                                        ) : (
                                            <ChevronRightIcon size={15} color={colors.tertiary} />
                                        )}
                                    </Pressable44>
                                    {accountSwitch.failed?.key === other.key ? (
                                        <View style={styles.failure} accessibilityRole="alert">
                                            <Text style={styles.failureText}>
                                                Couldn't switch to {accountLabel(other, accounts)}.
                                            </Text>
                                            <AccountActionButton
                                                label="Try again"
                                                onPress={() => switchTo(other.key)}
                                                disabled={busy || signOut.pending}
                                                testID={`session-ended-retry-${other.key}`}
                                            />
                                        </View>
                                    ) : null}
                                </View>
                            )
                        })}
                    </>
                ) : null}
                {confirming ? (
                    <SignOutConfirm
                        from="session_ended"
                        target={account.key}
                        pending={signOut.pending}
                        error={signOutError}
                        onCancel={() => {
                            setSignOutError(null)
                            setConfirming(false)
                        }}
                        onConfirm={() => void signOut.run()}
                        style={styles.confirm}
                        testIDPrefix="session-ended"
                    />
                ) : (
                    <Pressable44
                        onPress={() => {
                            track('mobile_session_ended_action', { action: 'sign_out' })
                            setConfirming(true)
                        }}
                        disabled={busy}
                        pressedStyle={styles.linkPressed}
                        style={styles.link}
                        testID="session-ended-sign-out"
                    >
                        <Text style={styles.linkText}>Sign out of this account</Text>
                    </Pressable44>
                )}
            </View>
        </SignInFrame>
    )
}

const useStyles = createStyles(({ colors }) => ({
    card: {
        backgroundColor: colors.surface,
        borderRadius: radii.softCard,
        borderWidth: 1,
        borderColor: colors.hairline,
        padding: 24,
    },
    identity: {
        flexDirection: 'row',
        paddingBottom: 20,
        marginBottom: 20,
        borderBottomWidth: 1,
        borderBottomColor: colors.hairline,
    },
    heading: {
        ...type.headline,
        color: colors.ink,
    },
    body: {
        ...type.body,
        color: colors.muted,
        marginTop: 8,
    },
    primary: {
        marginTop: 20,
        height: 52,
        borderRadius: radii.card,
        backgroundColor: colors.accent,
        overflow: 'hidden',
    },
    primaryPressable: {
        flex: 1,
        alignItems: 'center',
        justifyContent: 'center',
    },
    primaryText: {
        ...type.button,
        color: colors.onAccent,
    },
    divider: {
        marginVertical: 20,
        borderTopWidth: 1,
        borderStyle: 'dashed',
        borderColor: colors.border,
    },
    eyebrow: {
        color: colors.tertiary,
        paddingHorizontal: 4,
        marginBottom: 4,
    },
    row: {
        minHeight: 60,
        flexDirection: 'row',
        alignItems: 'center',
        gap: 12,
        paddingVertical: 8,
        paddingHorizontal: 4,
        borderRadius: radii.card,
    },
    failure: {
        flexDirection: 'row',
        alignItems: 'center',
        gap: 12,
        paddingHorizontal: 4,
        paddingBottom: 8,
    },
    failureText: {
        ...type.metaSmall,
        color: colors.muted,
        flex: 1,
    },
    confirm: {
        marginTop: 16,
    },
    link: {
        height: 44,
        marginTop: 6,
        alignSelf: 'center',
        alignItems: 'center',
        justifyContent: 'center',
    },
    linkPressed: {
        opacity: 0.6,
    },
    linkText: {
        ...type.buttonSmall,
        color: colors.secondary,
    },
}))
