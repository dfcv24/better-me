package com.betterme.edge

import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.widget.Toast
import androidx.activity.ComponentActivity
import com.betterme.edge.data.EdgePrefs
import com.betterme.edge.data.LocaleHelper
import com.betterme.edge.data.OfflineQueue
import com.betterme.edge.net.BrainClient
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch

/**
 * Transparent Share Intent receiver: lets users share text/links from WeChat, Chrome, etc. straight to Better Me Brain.
 * Finishes immediately after local SQLite enqueue so the host app is never blocked while Brain is unreachable.
 */
class ShareReceiverActivity : ComponentActivity() {
    override fun attachBaseContext(newBase: Context) {
        super.attachBaseContext(LocaleHelper.wrapContext(newBase))
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        if (savedInstanceState != null || intent?.action != Intent.ACTION_SEND) {
            finish()
            return
        }

        val sharedText = intent?.getStringExtra(Intent.EXTRA_TEXT)?.trim().orEmpty()
        val subject = intent?.getStringExtra(Intent.EXTRA_SUBJECT)?.trim().orEmpty()
        if (sharedText.isBlank()) {
            finish()
            return
        }

        val appCtx = applicationContext
        val prefs = EdgePrefs(appCtx)
        val queue = OfflineQueue.getInstance(appCtx)
        val client = BrainClient(appCtx, prefs)

        Toast.makeText(appCtx, getString(R.string.share_saving_toast), Toast.LENGTH_SHORT).show()
        finish()

        val defaultTitle = getString(R.string.share_default_title)
        shareScope.launch {
            client.enqueueAndFlushNote(
                queue = queue,
                source = "mobile:android_share",
                title = subject.ifBlank { defaultTitle },
                content = sharedText,
            )
        }
    }

    companion object {
        private val shareScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    }
}
