package com.posthog.mobile.browser

import android.content.Intent
import android.net.Uri
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition

class SystemBrowserModule : Module() {
    override fun definition() = ModuleDefinition {
        Name("SystemBrowser")

        // A verified App Link resolves a plain https intent back to this app, and a Custom Tab without a session
        // hands the link back too. The selector resolves the intent with a host-less https URL. Only browsers match
        // that URL, because an App Link intent filter names its host. The browser then receives the real URL.
        AsyncFunction("open") { url: String ->
            val browserOnly = Intent(Intent.ACTION_VIEW, Uri.parse("https://")).addCategory(Intent.CATEGORY_BROWSABLE)
            val intent = Intent(Intent.ACTION_VIEW, Uri.parse(url)).apply {
                addCategory(Intent.CATEGORY_BROWSABLE)
                selector = browserOnly
            }
            appContext.throwingActivity.startActivity(intent)
        }
    }
}
