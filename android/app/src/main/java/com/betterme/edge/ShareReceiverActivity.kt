package com.betterme.edge

import android.content.Intent
import android.os.Bundle
import android.widget.Toast
import androidx.activity.ComponentActivity
import com.betterme.edge.data.EdgePrefs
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
        val client = BrainClient(prefs)

        Toast.makeText(appCtx, "Saving to Better Me Brain...", Toast.LENGTH_SHORT).show()
        finish()

        shareScope.launch {
            client.enqueueAndFlushNote(
                queue = queue,
                source = "mobile:android_share",
                title = subject.ifBlank { "Shared from Android" },
                content = sharedText,
            )
        }
    }

    companion object {
        private val shareScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    }
}
