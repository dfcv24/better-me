package com.betterme.edge.service

import android.app.NotificationManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import com.betterme.edge.data.EdgePrefs
import com.betterme.edge.data.OfflineQueue
import com.betterme.edge.net.BrainClient
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch

/**
 * Handles Approve / Dismiss action clicks directly from Android notifications.
 * Uses short broadcast-safe timeouts and falls back to OfflineQueue so feedback is never lost offline or causes ANR.
 */
class FeedbackReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != ACTION_FEEDBACK) return
        val itemId = intent.getStringExtra(EXTRA_ITEM_ID)?.trim().orEmpty()
        val fbAction = intent.getStringExtra(EXTRA_ACTION)?.trim().orEmpty()
        if (itemId.isBlank() || fbAction.isBlank()) return

        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.cancel(BrainStreamService.notifIdFor(itemId))
        EdgeLiveState.removePush(itemId)

        val appCtx = context.applicationContext
        val pendingResult = goAsync()
        CoroutineScope(Dispatchers.IO).launch {
            try {
                val client = BrainClient(appCtx, EdgePrefs(appCtx))
                client.sendFeedback(
                    itemId = itemId,
                    action = fbAction,
                    note = "via Android notification ($fbAction)",
                    fallbackQueue = OfflineQueue.getInstance(appCtx),
                    shortTimeout = true,
                )
            } finally {
                pendingResult.finish()
            }
        }
    }

    companion object {
        const val ACTION_FEEDBACK = "com.betterme.edge.ACTION_OUTBOX_FEEDBACK"
        const val EXTRA_ITEM_ID = "item_id"
        const val EXTRA_ACTION = "fb_action"
    }
}
