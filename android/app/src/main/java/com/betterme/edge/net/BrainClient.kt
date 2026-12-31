package com.betterme.edge.net

import android.net.Uri
import com.betterme.edge.BuildConfig
import com.betterme.edge.data.EdgePrefs
import com.betterme.edge.data.OfflineQueue
import com.betterme.edge.data.SecretRedactor
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.Call
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.InetAddress
import java.time.OffsetDateTime
import java.time.format.DateTimeFormatter
import java.util.UUID
import java.util.concurrent.TimeUnit

data class HealthResult(
    val ok: Boolean,
    val latencyMs: Long,
    val brainVersion: String = "",
    val inboxPending: Int = 0,
    val error: String = "",
)

data class PairResult(
    val ok: Boolean,
    val deviceId: String = "",
    val error: String = "",
)

data class ChatResult(
    val ok: Boolean,
    val reply: String = "",
    val error: String = "",
)

/**
 * Brain <-> Edge Protocol v1 HTTP + SSE client (OkHttp).
 */
class BrainClient(private val prefs: EdgePrefs) {
    private val jsonMedia = "application/json; charset=utf-8".toMediaType()

    private val http: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(45, TimeUnit.SECONDS)
        .writeTimeout(20, TimeUnit.SECONDS)
        .build()

    private val sseHttp: OkHttpClient = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS) // Long-lived SSE stream
        .build()

    fun parsePairingUri(uriStr: String): Pair<String, String>? {
        val trimmed = uriStr.trim()
        val parsed = runCatching { Uri.parse(trimmed) }.getOrNull() ?: return null
        if (parsed.scheme != "bm" || parsed.host != "pair") return null
        val url = parsed.getQueryParameter("url")?.trim()?.trimEnd('/') ?: return null
        val code = parsed.getQueryParameter("code")?.trim() ?: return null
        if (url.isBlank() || code.isBlank()) return null
        return url to code
    }

    fun isPrivateOrLoopbackUrl(url: String): Boolean {
        val parsed = runCatching { Uri.parse(url.trim()) }.getOrNull() ?: return false
        val host = parsed.host?.lowercase() ?: return false
        if (host == "localhost" || host == "127.0.0.1" || host == "::1" || host.endsWith(".local") || host.endsWith(".ts.net")) {
            return true
        }
        val addr = runCatching { InetAddress.getByName(host) }.getOrNull() ?: return false
        if (addr.isLoopbackAddress || addr.isSiteLocalAddress || addr.isLinkLocalAddress) return true
        val bytes = addr.address
        // CGNAT 100.64.0.0/10 (Tailscale / EasyTier)
        if (bytes.size == 4) {
            val b0 = bytes[0].toInt() and 0xFF
            val b1 = bytes[1].toInt() and 0xFF
            if (b0 == 100 && b1 in 64..127) return true
        }
        return false
    }

    fun validateUrlSecurity(url: String): String? {
        val clean = url.trim().trimEnd('/')
        val parsed = runCatching { Uri.parse(clean) }.getOrNull() ?: return "Invalid Brain URL"
        val scheme = parsed.scheme?.lowercase() ?: return "Missing URL scheme"
        if (scheme != "http" && scheme != "https") return "URL must start with http:// or https://"
        if (scheme == "http" && !isPrivateOrLoopbackUrl(clean)) {
            return "Plaintext HTTP is only allowed for private LAN / Tailscale / EasyTier hosts. Use HTTPS for public domains."
        }
        return null
    }

    suspend fun pairFromUriOrManual(uriOrUrl: String, manualCode: String = ""): PairResult =
        withContext(Dispatchers.IO) {
            val (brainUrl, code) = if (uriOrUrl.trim().startsWith("bm://pair")) {
                parsePairingUri(uriOrUrl) ?: return@withContext PairResult(false, error = "Invalid bm://pair URI")
            } else {
                uriOrUrl.trim().trimEnd('/') to manualCode.trim()
            }
            if (brainUrl.isBlank() || code.isBlank()) {
                return@withContext PairResult(false, error = "Please provide a bm://pair URI or both Brain URL and Pair Code")
            }
            val secErr = validateUrlSecurity(brainUrl)
            if (secErr != null) return@withContext PairResult(false, error = secErr)

            val bodyJson = JSONObject().apply {
                put("pair_code", code)
                put("client_fingerprint", prefs.clientFingerprint)
                put("device_name", prefs.deviceName)
                put("platform", "android")
                put("edge_version", BuildConfig.VERSION_NAME)
                put("capabilities", JSONArray(listOf("mobile:note", "mobile:share", "notify:android")))
            }

            val req = Request.Builder()
                .url("$brainUrl/v1/pair")
                .header("X-BetterMe-Protocol", "1")
                .post(bodyJson.toString().toRequestBody(jsonMedia))
                .build()

            runCatching {
                http.newCall(req).execute().use { resp ->
                    val raw = resp.body?.string().orEmpty()
                    val obj = runCatching { JSONObject(raw) }.getOrNull()
                    if (!resp.isSuccessful || obj == null) {
                        return@withContext PairResult(false, error = obj?.optString("error")?.ifBlank { null } ?: "HTTP ${resp.code}")
                    }
                    val devId = obj.optString("device_id")
                    val token = obj.optString("device_token")
                    if (devId.isBlank() || token.isBlank()) {
                        return@withContext PairResult(false, error = "Brain returned incomplete pairing response")
                    }
                    prefs.brainUrl = brainUrl
                    prefs.deviceId = devId
                    prefs.deviceToken = token
                    PairResult(true, deviceId = devId)
                }
            }.getOrElse { exc ->
                PairResult(false, error = exc.message ?: "Network error")
            }
        }

    suspend fun health(): HealthResult = withContext(Dispatchers.IO) {
        if (!prefs.isPaired) return@withContext HealthResult(false, 0, error = "Not paired")
        val secErr = validateUrlSecurity(prefs.brainUrl)
        if (secErr != null) return@withContext HealthResult(false, 0, error = secErr)
        val t0 = System.currentTimeMillis()
        val req = Request.Builder()
            .url("${prefs.brainUrl}/v1/health")
            .header("Authorization", "Bearer ${prefs.deviceToken}")
            .header("X-BetterMe-Protocol", "1")
            .get()
            .build()
        runCatching {
            http.newCall(req).execute().use { resp ->
                val ms = System.currentTimeMillis() - t0
                val raw = resp.body?.string().orEmpty()
                val obj = runCatching { JSONObject(raw) }.getOrNull()
                if (resp.isSuccessful && obj?.optString("status") == "ok") {
                    HealthResult(
                        ok = true,
                        latencyMs = ms,
                        brainVersion = obj.optString("brain_version"),
                        inboxPending = obj.optInt("inbox_pending", 0),
                    )
                } else {
                    HealthResult(false, ms, error = obj?.optString("error")?.ifBlank { null } ?: "HTTP ${resp.code}")
                }
            }
        }.getOrElse { exc ->
            HealthResult(false, System.currentTimeMillis() - t0, error = exc.message ?: "Unreachable")
        }
    }

    suspend fun chat(text: String): ChatResult = withContext(Dispatchers.IO) {
        if (!prefs.isPaired) return@withContext ChatResult(false, error = "Please pair with your Brain first.")
        val secErr = validateUrlSecurity(prefs.brainUrl)
        if (secErr != null) return@withContext ChatResult(false, error = secErr)

        val payload = JSONObject().apply {
            put("text", text)
            put("session_hint", "android_edge")
        }
        val req = Request.Builder()
            .url("${prefs.brainUrl}/v1/chat")
            .header("Authorization", "Bearer ${prefs.deviceToken}")
            .header("X-BetterMe-Protocol", "1")
            .post(payload.toString().toRequestBody(jsonMedia))
            .build()
        runCatching {
            http.newCall(req).execute().use { resp ->
                val raw = resp.body?.string().orEmpty()
                val obj = runCatching { JSONObject(raw) }.getOrNull()
                if (resp.isSuccessful && obj != null) {
                    ChatResult(true, reply = obj.optString("reply"))
                } else {
                    ChatResult(false, error = obj?.optString("error")?.ifBlank { null } ?: "HTTP ${resp.code}")
                }
            }
        }.getOrElse { exc ->
            ChatResult(false, error = exc.message ?: "Network error")
        }
    }

    suspend fun sendFeedback(itemId: String, action: String, note: String = ""): Boolean =
        withContext(Dispatchers.IO) {
            if (!prefs.isPaired) return@withContext false
            if (validateUrlSecurity(prefs.brainUrl) != null) return@withContext false
            val payload = JSONObject().apply {
                put("action", action)
                put("note", note)
            }
            val req = Request.Builder()
                .url("${prefs.brainUrl}/v1/outbox/$itemId/feedback")
                .header("Authorization", "Bearer ${prefs.deviceToken}")
                .header("X-BetterMe-Protocol", "1")
                .post(payload.toString().toRequestBody(jsonMedia))
                .build()
            runCatching {
                http.newCall(req).execute().use { it.isSuccessful }
            }.getOrDefault(false)
        }

    fun buildEventPayload(source: String, title: String, content: String): Pair<String, String> {
        val cleanContent = SecretRedactor.redact(content.trim())
        val cleanTitle = SecretRedactor.redact(title.trim().ifBlank { cleanContent.take(50) })
        val eventId = "evt_android_${UUID.randomUUID().toString().replace("-", "").take(12)}"
        val nowIso = OffsetDateTime.now().format(DateTimeFormatter.ISO_OFFSET_DATE_TIME)
        val evt = JSONObject().apply {
            put("event_id", eventId)
            put("kind", "note")
            put("source", source)
            put("actor", "user")
            put("timestamp", nowIso)
            put("title", cleanTitle)
            put("sensitivity", "normal")
            put("tags", JSONArray(listOf("android", source)))
            put("content", cleanContent)
        }
        val wrapper = JSONObject().apply {
            put("events", JSONArray().put(evt))
        }
        return eventId to wrapper.toString()
    }

    suspend fun enqueueAndFlushNote(
        queue: OfflineQueue,
        source: String,
        title: String,
        content: String,
    ): Boolean = withContext(Dispatchers.IO) {
        val (eventId, payloadJson) = buildEventPayload(source, title, content)
        queue.enqueue("/v1/ingest/events", eventId, payloadJson)
        flushQueue(queue) > 0
    }

    suspend fun flushQueue(queue: OfflineQueue): Int = withContext(Dispatchers.IO) {
        if (!prefs.isPaired) return@withContext 0
        if (validateUrlSecurity(prefs.brainUrl) != null) return@withContext 0
        var sent = 0
        for (item in queue.dueItems(20)) {
            val req = Request.Builder()
                .url("${prefs.brainUrl}${item.endpoint}")
                .header("Authorization", "Bearer ${prefs.deviceToken}")
                .header("X-BetterMe-Protocol", "1")
                .post(item.payloadJson.toRequestBody(jsonMedia))
                .build()
            val code = runCatching {
                http.newCall(req).execute().use { it.code }
            }.getOrDefault(0)

            when {
                code in 200..299 -> {
                    queue.markSent(item.id)
                    sent++
                }
                code == 401 || code == 403 -> break
                code in listOf(400, 413, 422) -> queue.markDeadLetter(item.id, "HTTP $code")
                else -> queue.markRetry(item.id, item.attempts, "HTTP $code")
            }
        }
        sent
    }

    /**
     * Blocking outbound SSE stream loop. Invoke inside a background coroutine/thread.
     */
    fun streamOnce(
        onCallCreated: (Call) -> Unit,
        onEvent: (id: String, eventName: String, data: JSONObject) -> Unit,
    ): Int {
        if (!prefs.isPaired) return 401
        if (validateUrlSecurity(prefs.brainUrl) != null) return 400

        val builder = Request.Builder()
            .url("${prefs.brainUrl}/v1/stream")
            .header("Authorization", "Bearer ${prefs.deviceToken}")
            .header("Accept", "text/event-stream")
            .header("X-BetterMe-Protocol", "1")
            .get()
        if (prefs.lastSseEventId.isNotBlank()) {
            builder.header("Last-Event-ID", prefs.lastSseEventId)
        }

        val call = sseHttp.newCall(builder.build())
        onCallCreated(call)
        call.execute().use { resp ->
            if (!resp.isSuccessful) return resp.code
            val stream = resp.body?.byteStream() ?: return 500
            val reader = BufferedReader(InputStreamReader(stream, Charsets.UTF_8))

            var curId = ""
            var curEvent = "message"
            val dataBuf = StringBuilder()

            while (true) {
                val line = reader.readLine() ?: break
                if (line.isEmpty()) {
                    if (dataBuf.isNotEmpty()) {
                        val raw = dataBuf.toString().trim()
                        val obj = runCatching { JSONObject(raw) }.getOrNull() ?: JSONObject().put("raw", raw)
                        if (curId.isNotBlank() && !curId.startsWith("init_")) {
                            prefs.lastSseEventId = curId
                        }
                        onEvent(curId, curEvent, obj)
                    }
                    curId = ""
                    curEvent = "message"
                    dataBuf.setLength(0)
                    continue
                }
                if (line.startsWith(":")) continue
                when {
                    line.startsWith("id:") -> curId = line.substring(3).trim()
                    line.startsWith("event:") -> curEvent = line.substring(6).trim()
                    line.startsWith("data:") -> {
                        if (dataBuf.isNotEmpty()) dataBuf.append('\n')
                        dataBuf.append(line.substring(5).trimStart())
                    }
                }
            }
            return 200
        }
    }
}
