package com.betterme.edge.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.betterme.edge.MainActivity
import com.betterme.edge.R
import com.betterme.edge.data.EdgePrefs
import com.betterme.edge.data.OfflineQueue
import com.betterme.edge.net.BrainClient
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import okhttp3.Call
import org.json.JSONObject

/**
 * Lightweight Foreground Service maintaining an outbound SSE stream (`GET /v1/stream`) to Better Me Brain.
 * Zero FCM / vendor cloud push dependencies — works globally and in China behind private LAN / Tailscale / EasyTier / HTTPS.
 */
class BrainStreamService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var streamJob: Job? = null
    @Volatile
    private var activeCall: Call? = null

    private lateinit var prefs: EdgePrefs
    private lateinit var queue: OfflineQueue
    private lateinit var client: BrainClient

    override fun onCreate() {
        super.onCreate()
        prefs = EdgePrefs(this)
        queue = OfflineQueue(this)
        client = BrainClient(prefs)
        ensureChannels()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopSelf()
            return START_NOT_STICKY
        }
        val notif = buildForegroundNotification("Connecting to Brain...")
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ServiceCompat.startForeground(
                this,
                FG_NOTIFICATION_ID,
                notif,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            )
        } else {
            startForeground(FG_NOTIFICATION_ID, notif)
        }

        if (streamJob == null || streamJob?.isActive != true) {
            startStreamLoop()
        }
        return START_STICKY
    }

    override fun onDestroy() {
        activeCall?.cancel()
        scope.cancel()
        EdgeLiveState.setStatus("disconnected")
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun startStreamLoop() {
        streamJob = scope.launch {
            var backoffMs = 2_000L
            while (isActive) {
                if (!prefs.isPaired) {
                    EdgeLiveState.setStatus("disconnected")
                    updateForegroundNotification("Not paired yet")
                    delay(10_000L)
                    continue
                }
                EdgeLiveState.setStatus("connecting")
                updateForegroundNotification("Connecting...")

                // Flush any offline queued notes/shares whenever reconnecting
                runCatching { client.flushQueue(queue) }

                val code = runCatching {
                    client.streamOnce(
                        onCallCreated = { call -> activeCall = call },
                        onEvent = { _, eventName, data ->
                            backoffMs = 2_000L
                            EdgeLiveState.setStatus("connected")
                            updateForegroundNotification("Connected to Brain")
                            handleSseEvent(eventName, data)
                        }
                    )
                }.getOrElse { 0 }

                if (code == 401 || code == 403) {
                    EdgeLiveState.setStatus("auth_error")
                    updateForegroundNotification("Device token revoked — please re-pair")
                    delay(30_000L)
                } else {
                    EdgeLiveState.setStatus("connecting")
                    delay(backoffMs)
                    backoffMs = (backoffMs * 2).coerceAtMost(60_000L)
                }
            }
        }
    }

    private fun handleSseEvent(eventName: String, data: JSONObject) {
        when (eventName) {
            "outbox_push" -> {
                val itemId = data.optString("item_id")
                val title = data.optString("title").ifBlank { "Better Me" }
                val body = data.optString("body")
                val kind = data.optString("kind", "reminder")
                val deliveredAt = data.optString("delivered_at")
                if (itemId.isNotBlank()) {
                    EdgeLiveState.addPush(PushCard(itemId, kind, title, body, deliveredAt))
                    showPushNotification(itemId, title, body)
                }
            }
            "outbox_resolved" -> {
                val itemId = data.optString("item_id")
                if (itemId.isNotBlank()) {
                    EdgeLiveState.removePush(itemId)
                    cancelPushNotification(itemId)
                }
            }
            "pocket_update" -> {
                EdgeLiveState.setPocketCount(data.optInt("on_next_chat_count", 0))
            }
        }
    }

    private fun ensureChannels() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val fgChannel = NotificationChannel(
            CHANNEL_CONNECTION,
            "Brain Connection Status",
            NotificationManager.IMPORTANCE_MIN
        ).apply {
            description = "Silent persistent indicator keeping Better Me push stream alive"
            setShowBadge(false)
        }
        val pushChannel = NotificationChannel(
            CHANNEL_PUSH,
            "Better Me Alerts",
            NotificationManager.IMPORTANCE_HIGH
        ).apply {
            description = "High-signal proactive reminders and approval drafts from Better Me Brain"
        }
        nm.createNotificationChannel(fgChannel)
        nm.createNotificationChannel(pushChannel)
    }

    private fun buildForegroundNotification(statusText: String): Notification {
        val openIntent = PendingIntent.getActivity(
            this,
            0,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        return NotificationCompat.Builder(this, CHANNEL_CONNECTION)
            .setSmallIcon(R.drawable.ic_brain)
            .setContentTitle("Better Me Edge")
            .setContentText(statusText)
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(openIntent)
            .build()
    }

    private fun updateForegroundNotification(statusText: String) {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.notify(FG_NOTIFICATION_ID, buildForegroundNotification(statusText))
    }

    private fun showPushNotification(itemId: String, title: String, body: String) {
        val notifId = notifIdFor(itemId)
        val openIntent = PendingIntent.getActivity(
            this,
            notifId,
            Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )

        val acceptPi = PendingIntent.getBroadcast(
            this,
            notifId xor 0x11,
            Intent(this, FeedbackReceiver::class.java).apply {
                action = FeedbackReceiver.ACTION_FEEDBACK
                putExtra(FeedbackReceiver.EXTRA_ITEM_ID, itemId)
                putExtra(FeedbackReceiver.EXTRA_ACTION, "accept")
            },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        val dismissPi = PendingIntent.getBroadcast(
            this,
            notifId xor 0x22,
            Intent(this, FeedbackReceiver::class.java).apply {
                action = FeedbackReceiver.ACTION_FEEDBACK
                putExtra(FeedbackReceiver.EXTRA_ITEM_ID, itemId)
                putExtra(FeedbackReceiver.EXTRA_ACTION, "dismiss")
            },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )

        val notif = NotificationCompat.Builder(this, CHANNEL_PUSH)
            .setSmallIcon(R.drawable.ic_brain)
            .setContentTitle(title)
            .setContentText(body.take(120))
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(openIntent)
            .addAction(0, "Approve / 确认", acceptPi)
            .addAction(0, "Dismiss / 忽略", dismissPi)
            .build()

        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.notify(notifId, notif)
    }

    private fun cancelPushNotification(itemId: String) {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.cancel(notifIdFor(itemId))
    }

    companion object {
        const val CHANNEL_CONNECTION = "better_me_connection"
        const val CHANNEL_PUSH = "better_me_push"
        const val FG_NOTIFICATION_ID = 1001
        const val ACTION_STOP = "com.betterme.edge.ACTION_STOP"

        fun notifIdFor(itemId: String): Int = 2000 + (itemId.hashCode() and 0x7FFF)

        fun start(context: Context) {
            val intent = Intent(context, BrainStreamService::class.java)
            context.startForegroundService(intent)
        }

        fun stop(context: Context) {
            val intent = Intent(context, BrainStreamService::class.java).apply { action = ACTION_STOP }
            context.startService(intent)
        }
    }
}
