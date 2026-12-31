package com.betterme.edge.service

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import com.betterme.edge.data.EdgePrefs

/**
 * Restarts the lightweight SSE push service automatically after phone reboot when paired.
 */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_BOOT_COMPLETED) return
        val prefs = EdgePrefs(context)
        if (prefs.isPaired) {
            runCatching { BrainStreamService.start(context) }
        }
    }
}
