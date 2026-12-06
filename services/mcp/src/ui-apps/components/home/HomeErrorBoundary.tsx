import { Component, type ReactNode } from 'react'

import { AppErrorState } from '../AppErrorState'
import type { HomeTrack } from './track'

export class HomeErrorBoundary extends Component<{ track: HomeTrack; children: ReactNode }, { failed: boolean }> {
    state = { failed: false }

    static getDerivedStateFromError(): { failed: boolean } {
        return { failed: true }
    }

    componentDidCatch(error: Error): void {
        this.props.track('mcp_ui_app_home_render_failed', { error_name: error.name })
    }

    render(): ReactNode {
        if (this.state.failed) {
            return (
                <AppErrorState message="Couldn't show your PostHog home. You can still ask about your data in the chat." />
            )
        }
        return this.props.children
    }
}
