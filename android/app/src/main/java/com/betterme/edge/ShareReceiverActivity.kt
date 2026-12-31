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
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * Transparent Share Intent receiver: lets users share text/links from WeChat, Chrome, etc. straight to Better Me Brain.
 */
class ShareReceiverActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val sharedText = intent?.getStringExtra(Intent.EXTRA_TEXT)?.trim().orEmpty()
        val subject = intent?.getStringExtra(Intent.EXTRA_SUBJECT)?.trim().orEmpty()
        if (sharedText.isBlank()) {
            finish()
            return
        }

        val prefs = EdgePrefs(this)
        val queue = OfflineQueue(this)
        val client = BrainClient(prefs)

        CoroutineScope(Dispatchers.IO).launch {
            val sent = client.enqueueAndFlushNote(
                queue = queue,
                source = "mobile:android_share",
                title = subject.ifBlank { "Shared from Android" },
                content = sharedText,
            )
            withContext(Dispatchers.Main) {
                val msg = if (sent) "Sent to Better Me Brain" else "Queued offline for Better Me Brain"
                Toast.makeText(applicationContext, msg, Toast.LENGTH_SHORT).show()
                finish()
            }
        }
    }
}
