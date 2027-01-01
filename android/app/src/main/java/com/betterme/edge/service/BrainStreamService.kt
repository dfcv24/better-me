package com.betterme.edge.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.Uri
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import com.betterme.edge.MainActivity
import com.betterme.edge.R
import com.betterme.edge.data.EdgePrefs
import com.betterme.edge.data.LocaleHelper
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
    @Volatile
    private var isDestroyedFlag: Boolean = false

    private lateinit var prefs: EdgePrefs
    private lateinit var queue: OfflineQueue
    private lateinit var client: BrainClient

    private fun locStr(resId: Int): String = LocaleHelper.wrapContext(this).getString(resId)

    override fun onCreate() {
        super.onCreate()
        isDestroyedFlag = false
        prefs = EdgePrefs(this)
        queue = OfflineQueue.getInstance(this)
        client = BrainClient(this, prefs)
        ensureChannels()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action
        if (action == ACTION_STOP) {
            stopSelf()
            return START_NOT_STICKY
        }

        ensureChannels()
        val initialLabel = when (EdgeLiveState.state.value.status) {
            "connected" -> locStr(R.string.fg_status_connected)
            "auth_error" -> locStr(R.string.fg_status_auth_error)
            else -> locStr(R.string.fg_status_connecting_brain)
        }
        val notif = buildForegroundNotification(initialLabel)
        val startedFg = runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                ServiceCompat.startForeground(
                    this,
                    FG_NOTIFICATION_ID,
                    notif,
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_REMOTE_MESSAGING
                )
            } else {
                startForeground(FG_NOTIFICATION_ID, notif)
            }
            true
        }.getOrDefault(false)

        if (!startedFg) {
            stopSelf()
            return START_NOT_STICKY
        }

        if (action == ACTION_RESTART) {
            restartStreamLoop()
        } else if (streamJob == null || streamJob?.isActive != true) {
            startStreamLoop()
        }
        return START_STICKY
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        // Android 15 safety guard: stop cleanly instead of throwing RemoteServiceException
        stopSelf(startId)
    }

    override fun onDestroy() {
        isDestroyedFlag = true
        activeCall?.cancel()
        activeCall = null
        scope.cancel()
        EdgeLiveState.setStatus("disconnected")
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun restartStreamLoop() {
        activeCall?.cancel()
        activeCall = null
        streamJob?.cancel()
        streamJob = null
        startStreamLoop()
    }

    private fun startStreamLoop() {
        streamJob = scope.launch {
            var backoffMs = 2_000L
            while (isActive && !isDestroyedFlag) {
                if (!prefs.isPaired) {
                    EdgeLiveState.setStatus("disconnected")
                    updateForegroundNotification(locStr(R.string.fg_status_not_paired))
                    delay(10_000L)
                    continue
                }
                EdgeLiveState.setStatus("connecting")
                updateForegroundNotification(locStr(R.string.fg_status_connecting))

                // Flush any offline queued notes/shares/feedback whenever reconnecting
                runCatching { client.flushQueue(queue) }
                if (!isActive || isDestroyedFlag) break

                val code = runCatching {
                    client.streamOnce(
                        onCallCreated = { call ->
                            activeCall = call
                            if (isDestroyedFlag || !isActive) {
                                call.cancel()
                            }
                        },
                        onEvent = { _, eventName, data ->
                            if (!isDestroyedFlag && isActive) {
                                backoffMs = 2_000L
                                EdgeLiveState.setStatus("connected")
                                updateForegroundNotification(locStr(R.string.fg_status_connected))
                                handleSseEvent(eventName, data)
                            }
                        }
                    )
                }.getOrElse { 0 }

                if (!isActive || isDestroyedFlag) break

                if (code == 401 || code == 403) {
                    EdgeLiveState.setStatus("auth_error")
                    updateForegroundNotification(locStr(R.string.fg_status_auth_error))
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
            locStr(R.string.channel_connection_name),
            NotificationManager.IMPORTANCE_MIN
        ).apply {
            description = locStr(R.string.channel_connection_desc)
            setShowBadge(false)
        }
        val pushChannel = NotificationChannel(
            CHANNEL_PUSH,
            locStr(R.string.channel_push_name),
            NotificationManager.IMPORTANCE_HIGH
        ).apply {
            description = locStr(R.string.channel_push_desc)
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
            .setContentTitle(locStr(R.string.app_name))
            .setContentText(statusText)
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(openIntent)
            .build()
    }

    private fun updateForegroundNotification(statusText: String) {
        if (isDestroyedFlag) return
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

        val encodedItem = Uri.encode(itemId)
        val acceptPi = PendingIntent.getBroadcast(
            this,
            notifId * 2,
            Intent(this, FeedbackReceiver::class.java).apply {
                action = FeedbackReceiver.ACTION_FEEDBACK
                data = Uri.parse("betterme://feedback/$encodedItem/accept")
                putExtra(FeedbackReceiver.EXTRA_ITEM_ID, itemId)
                putExtra(FeedbackReceiver.EXTRA_ACTION, "accept")
            },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        val dismissPi = PendingIntent.getBroadcast(
            this,
            notifId * 2 + 1,
            Intent(this, FeedbackReceiver::class.java).apply {
                action = FeedbackReceiver.ACTION_FEEDBACK
                data = Uri.parse("betterme://feedback/$encodedItem/dismiss")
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
            .addAction(0, locStr(R.string.action_approve), acceptPi)
            .addAction(0, locStr(R.string.action_dismiss), dismissPi)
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
        const val ACTION_RESTART = "com.betterme.edge.ACTION_RESTART"

        fun notifIdFor(itemId: String): Int = 2000 + (itemId.hashCode() and 0x7FFF)

        fun start(context: Context) {
            val intent = Intent(context, BrainStreamService::class.java)
            context.startForegroundService(intent)
        }

        fun restart(context: Context) {
            val intent = Intent(context, BrainStreamService::class.java).apply { action = ACTION_RESTART }
            context.startForegroundService(intent)
        }

        fun stop(context: Context) {
            val intent = Intent(context, BrainStreamService::class.java).apply { action = ACTION_STOP }
            context.startService(intent)
        }

        fun cancelAllPushNotifications(context: Context) {
            val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            for (card in EdgeLiveState.state.value.pushes) {
                nm.cancel(notifIdFor(card.itemId))
            }
        }
    }
}
