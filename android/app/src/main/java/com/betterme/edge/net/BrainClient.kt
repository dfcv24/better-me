package com.betterme.edge.net

import android.content.Context
import android.net.Uri
import com.betterme.edge.BuildConfig
import com.betterme.edge.R
import com.betterme.edge.data.EdgePrefs
import com.betterme.edge.data.LocaleHelper
import com.betterme.edge.data.OfflineQueue
import com.betterme.edge.data.SecretRedactor
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import okhttp3.Call
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.InetAddress
import java.net.URLEncoder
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
    val needsPair: Boolean = false,
)

data class ReleaseCheckResult(
    val ok: Boolean,
    val currentVersion: String = BuildConfig.VERSION_NAME,
    val latestVersion: String = "",
    val tagName: String = "",
    val hasUpdate: Boolean = false,
    val source: String = "", // "github" | "brain_proxy"
    val htmlUrl: String = "",
    val apkUrl: String = "",
    val apkName: String = "",
    val notes: String = "",
    val error: String = "",
)

/**
 * Brain <-> Edge Protocol v1 HTTP + SSE client (OkHttp).
 * Uses shared OkHttpClient pools, disables automatic redirects, enforces OkHttp-level URL security,
 * and uses a 65s SSE read timeout matching Brain's 25s heartbeat to recover from half-open mobile sockets.
 */
class BrainClient(context: Context, private val prefs: EdgePrefs) {
    private val appCtx = context.applicationContext
    private fun lctx(): Context = LocaleHelper.wrapContext(appCtx)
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
        val clean = url.trim()
        if (clean.contains('\\')) return false
        val parsed = clean.toHttpUrlOrNull() ?: return false
        val host = parsed.host.lowercase()
        if (host.isBlank()) return false
        if (host == "localhost" || host == "127.0.0.1" || host == "::1" || host.endsWith(".local") || host.endsWith(".ts.net")) {
            return true
        }
        // Check literal IPv4 directly (no DNS lookup -> immune to DNS rebinding)
        val ipv4 = IPV4_LITERAL_RE.matchEntire(host)
        if (ipv4 != null) {
            val octets = (1..4).map { ipv4.groupValues[it].toIntOrNull() ?: return false }
            if (octets.any { it !in 0..255 }) return false
            val (b0, b1) = octets[0] to octets[1]
            return b0 == 127 ||
                b0 == 10 ||
                (b0 == 172 && b1 in 16..31) ||
                (b0 == 192 && b1 == 168) ||
                (b0 == 169 && b1 == 254) ||
                (b0 == 100 && b1 in 64..127) // CGNAT (Tailscale / EasyTier)
        }
        // Check literal IPv6 directly (contains ':' -> InetAddress parses without DNS)
        if (host.contains(':')) {
            val addr = runCatching { InetAddress.getByName(host) }.getOrNull() ?: return false
            if (addr.isLoopbackAddress || addr.isLinkLocalAddress || addr.isSiteLocalAddress) return true
            val bytes = addr.address
            if (bytes.size == 16 && (bytes[0].toInt() and 0xFE) == 0xFC) return true // IPv6 ULA fc00::/7 (Tailscale IPv6)
        }
        return false
    }

    fun validateUrlSecurity(url: String): String? {
        val clean = url.trim().trimEnd('/')
        if (clean.isBlank()) return lctx().getString(R.string.err_missing_brain_url)
        if (clean.contains('\\')) return lctx().getString(R.string.err_invalid_brain_url)
        val parsed = clean.toHttpUrlOrNull() ?: return lctx().getString(R.string.err_invalid_brain_url_detail)
        val scheme = parsed.scheme.lowercase()
        if (scheme != "http" && scheme != "https") return lctx().getString(R.string.err_url_scheme)
        if (scheme == "http" && !isPrivateOrLoopbackUrl(clean)) {
            return lctx().getString(R.string.err_plaintext_http)
        }
        return null
    }

    suspend fun pairFromUriOrManual(
        uriOrUrl: String,
        manualCode: String = "",
        queueToResetOnBrainChange: OfflineQueue? = null,
    ): PairResult =
        withContext(Dispatchers.IO) {
            val (brainUrl, code) = if (uriOrUrl.trim().startsWith("bm://pair")) {
                parsePairingUri(uriOrUrl) ?: return@withContext PairResult(false, error = lctx().getString(R.string.err_invalid_pair_uri))
            } else {
                uriOrUrl.trim().trimEnd('/') to manualCode.trim()
            }
            if (brainUrl.isBlank() || code.isBlank()) {
                return@withContext PairResult(false, error = lctx().getString(R.string.err_missing_pair_fields))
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

            runCatching {
                val req = Request.Builder()
                    .url("$brainUrl/v1/pair")
                    .header("X-BetterMe-Protocol", "1")
                    .post(bodyJson.toString().toRequestBody(JSON_MEDIA))
                    .build()
                http.newCall(req).execute().use { resp ->
                    val raw = resp.body?.string().orEmpty()
                    val obj = runCatching { JSONObject(raw) }.getOrNull()
                    if (!resp.isSuccessful || obj == null) {
                        return@withContext PairResult(false, error = obj?.optString("error")?.ifBlank { null } ?: "HTTP ${resp.code}")
                    }
                    val devId = obj.optString("device_id")
                    val token = obj.optString("device_token")
                    if (devId.isBlank() || token.isBlank()) {
                        return@withContext PairResult(false, error = lctx().getString(R.string.err_incomplete_pair_response))
                    }
                    val prevUrl = prefs.brainUrl
                    if (!prefs.savePairing(brainUrl, devId, token)) {
                        return@withContext PairResult(false, error = lctx().getString(R.string.err_keystore_save_failed))
                    }
                    if (prevUrl.isNotBlank() && prevUrl != brainUrl) {
                        queueToResetOnBrainChange?.clearAll()
                    }
                    PairResult(true, deviceId = devId)
                }
            }.getOrElse { exc ->
                PairResult(false, error = exc.message ?: lctx().getString(R.string.err_network))
            }
        }

    suspend fun health(): HealthResult = withContext(Dispatchers.IO) {
        if (!prefs.isPaired) return@withContext HealthResult(false, 0, error = lctx().getString(R.string.err_not_paired))
        val secErr = validateUrlSecurity(prefs.brainUrl)
        if (secErr != null) return@withContext HealthResult(false, 0, error = secErr)
        val t0 = System.currentTimeMillis()
        runCatching {
            val req = Request.Builder()
                .url("${prefs.brainUrl}/v1/health")
                .header("Authorization", "Bearer ${prefs.deviceToken}")
                .header("X-BetterMe-Protocol", "1")
                .get()
                .build()
            http.newCall(req).execute().use { resp ->
                val ms = System.currentTimeMillis() - t0
                val raw = resp.body?.string().orEmpty()
                val obj = runCatching { JSONObject(raw) }.getOrNull()
                if (resp.isSuccessful && obj?.optString("status") == "ok") {
                    if (obj.optString("device_id").isBlank()) {
                        HealthResult(false, ms, error = lctx().getString(R.string.err_token_invalid))
                    } else {
                        HealthResult(
                            ok = true,
                            latencyMs = ms,
                            brainVersion = obj.optString("brain_version"),
                            inboxPending = obj.optInt("inbox_pending", 0),
                        )
                    }
                } else {
                    HealthResult(false, ms, error = obj?.optString("error")?.ifBlank { null } ?: "HTTP ${resp.code}")
                }
            }
        }.getOrElse { exc ->
            HealthResult(false, System.currentTimeMillis() - t0, error = exc.message ?: lctx().getString(R.string.err_unreachable))
        }
    }

    suspend fun chat(text: String): ChatResult = withContext(Dispatchers.IO) {
        if (!prefs.isPaired) {
            return@withContext ChatResult(false, error = lctx().getString(R.string.err_pair_first), needsPair = true)
        }
        val secErr = validateUrlSecurity(prefs.brainUrl)
        if (secErr != null) return@withContext ChatResult(false, error = secErr)

        val payload = JSONObject().apply {
            put("text", text)
            put("session_hint", "android_edge")
        }
        runCatching {
            val req = Request.Builder()
                .url("${prefs.brainUrl}/v1/chat")
                .header("Authorization", "Bearer ${prefs.deviceToken}")
                .header("X-BetterMe-Protocol", "1")
                .post(payload.toString().toRequestBody(JSON_MEDIA))
                .build()
            chatHttp.newCall(req).execute().use { resp ->
                val raw = resp.body?.string().orEmpty()
                val obj = runCatching { JSONObject(raw) }.getOrNull()
                if (resp.isSuccessful && obj != null) {
                    ChatResult(true, reply = obj.optString("reply"))
                } else {
                    val authFailed = resp.code == 401 || resp.code == 403
                    ChatResult(
                        ok = false,
                        error = obj?.optString("error")?.ifBlank { null } ?: "HTTP ${resp.code}",
                        needsPair = authFailed,
                    )
                }
            }
        }.getOrElse { exc ->
            ChatResult(false, error = exc.message ?: lctx().getString(R.string.err_network))
        }
    }

    fun isSafeReleaseUrl(url: String): Boolean {
        val clean = url.trim()
        if (clean.isBlank() || clean.contains('\\')) return false
        val parsed = clean.toHttpUrlOrNull() ?: return false
        if (!parsed.scheme.equals("https", ignoreCase = true)) return false
        return parsed.host.lowercase() in ALLOWED_RELEASE_HOSTS
    }

    private fun splitVersion(raw: String): Pair<List<Int>, String> {
        var clean = raw.trim()
        if (clean.startsWith("v", ignoreCase = true)) clean = clean.substring(1).trim()
        clean = clean.substringBefore("+")
        val dashIdx = clean.indexOf('-')
        val core = if (dashIdx >= 0) clean.substring(0, dashIdx) else clean
        val pre = if (dashIdx >= 0) clean.substring(dashIdx + 1) else ""
        val nums = mutableListOf<Int>()
        for (part in core.split('.')) {
            val m = LEADING_INT_RE.find(part.trim()) ?: break
            nums.add(m.groupValues[1].toIntOrNull() ?: 0)
        }
        return (if (nums.isEmpty()) listOf(0) else nums) to pre
    }

    fun isNewerVersion(latest: String, current: String): Boolean {
        val (lNums, lPre) = splitVersion(latest)
        val (cNums, cPre) = splitVersion(current)
        val maxLen = maxOf(lNums.size, cNums.size)
        for (i in 0 until maxLen) {
            val lVal = lNums.getOrElse(i) { 0 }
            val cVal = cNums.getOrElse(i) { 0 }
            if (lVal != cVal) return lVal > cVal
        }
        if (lPre.isEmpty() != cPre.isEmpty()) {
            return lPre.isEmpty() && cPre.isNotEmpty()
        }
        return lPre > cPre
    }

    private fun parseDirectGithubRelease(obj: JSONObject): ReleaseCheckResult {
        val tag = obj.optString("tag_name").trim()
        val version = if (tag.startsWith("v", ignoreCase = true)) tag.substring(1).trim() else tag
        val rawHtml = obj.optString("html_url").trim()
        val htmlUrl = if (isSafeReleaseUrl(rawHtml)) rawHtml else ""
        val notes = obj.optString("body").trim().take(1500)
        var apkUrl = ""
        var apkName = ""
        val assets = obj.optJSONArray("assets")
        if (assets != null) {
            for (i in 0 until assets.length()) {
                val item = assets.optJSONObject(i) ?: continue
                val name = item.optString("name").trim()
                val dl = item.optString("browser_download_url").trim()
                if (name.lowercase().endsWith(".apk") && isSafeReleaseUrl(dl)) {
                    apkName = name
                    apkUrl = dl
                    break
                }
            }
        }
        return ReleaseCheckResult(
            ok = version.isNotBlank(),
            currentVersion = BuildConfig.VERSION_NAME,
            latestVersion = version,
            tagName = tag.ifBlank { if (version.isNotBlank()) "v$version" else "" },
            hasUpdate = version.isNotBlank() && isNewerVersion(version, BuildConfig.VERSION_NAME),
            source = "github",
            htmlUrl = htmlUrl,
            apkUrl = apkUrl,
            apkName = apkName,
            notes = notes,
        )
    }

    private fun parseBrainProxyRelease(obj: JSONObject): ReleaseCheckResult {
        val tag = obj.optString("tag_name").trim()
        val version = obj.optString("version").trim().ifBlank {
            if (tag.startsWith("v", ignoreCase = true)) tag.substring(1).trim() else tag
        }
        val rawHtml = obj.optString("html_url").trim()
        val htmlUrl = if (isSafeReleaseUrl(rawHtml)) rawHtml else ""
        val notes = obj.optString("notes").trim().take(1500)
        var apkUrl = ""
        var apkName = ""
        val androidAsset = obj.optJSONObject("assets")?.optJSONObject("android")
        if (androidAsset != null) {
            val dl = androidAsset.optString("url").trim()
            if (isSafeReleaseUrl(dl)) {
                apkUrl = dl
                apkName = androidAsset.optString("name").trim()
            }
        }
        return ReleaseCheckResult(
            ok = version.isNotBlank(),
            currentVersion = BuildConfig.VERSION_NAME,
            latestVersion = version,
            tagName = tag.ifBlank { if (version.isNotBlank()) "v$version" else "" },
            hasUpdate = version.isNotBlank() && isNewerVersion(version, BuildConfig.VERSION_NAME),
            source = "brain_proxy",
            htmlUrl = htmlUrl,
            apkUrl = apkUrl,
            apkName = apkName,
            notes = notes,
        )
    }

    private fun fetchDirectGithubReleaseViaRedirect(): ReleaseCheckResult {
        val req = Request.Builder()
            .url(GITHUB_LATEST_WEB_URL)
            .header("User-Agent", "better-me-edge-android/${BuildConfig.VERSION_NAME}")
            .head()
            .build()
        releaseHttp.newCall(req).execute().use { resp ->
            val loc = resp.header("Location")?.trim().orEmpty()
            if (resp.code !in 300..399 || loc.isBlank()) {
                throw IllegalStateException("HTTP ${resp.code}")
            }
            val fullLoc = if (loc.startsWith("/")) "https://github.com$loc" else loc
            if (!isSafeReleaseUrl(fullLoc)) {
                throw IllegalStateException("Invalid release redirect")
            }
            val path = fullLoc.toHttpUrlOrNull()?.encodedPath.orEmpty()
            val prefix = "/$GITHUB_RELEASE_REPO/releases/tag/"
            if (!path.startsWith(prefix, ignoreCase = true)) {
                throw IllegalStateException("Unexpected release redirect")
            }
            val tag = path.substring(prefix.length).trim().trim('/')
            if (tag.isBlank() || !RELEASE_TAG_RE.matches(tag)) {
                throw IllegalStateException("Invalid release tag")
            }
            val version = if (tag.startsWith("v", ignoreCase = true)) tag.substring(1).trim() else tag
            val htmlUrl = "https://github.com/$GITHUB_RELEASE_REPO/releases/tag/$tag"
            val apkName = "BetterMe-Edge-android.apk"
            val apkUrl = "https://github.com/$GITHUB_RELEASE_REPO/releases/download/$tag/$apkName"
            return ReleaseCheckResult(
                ok = version.isNotBlank(),
                currentVersion = BuildConfig.VERSION_NAME,
                latestVersion = version,
                tagName = tag,
                hasUpdate = version.isNotBlank() && isNewerVersion(version, BuildConfig.VERSION_NAME),
                source = "github",
                htmlUrl = htmlUrl,
                apkUrl = apkUrl,
                apkName = apkName,
                notes = "",
            )
        }
    }

    suspend fun checkLatestRelease(forceRefresh: Boolean = false): ReleaseCheckResult = withContext(Dispatchers.IO) {
        val directResult = runCatching {
            val req = Request.Builder()
                .url(GITHUB_LATEST_RELEASE_URL)
                .header("Accept", "application/vnd.github+json")
                .header("User-Agent", "better-me-edge-android/${BuildConfig.VERSION_NAME}")
                .get()
                .build()
            releaseHttp.newCall(req).execute().use { resp ->
                if (resp.code == 403 || resp.code == 429) {
                    return@use fetchDirectGithubReleaseViaRedirect()
                }
                val raw = resp.body?.string().orEmpty()
                val obj = runCatching { JSONObject(raw) }.getOrNull()
                if (!resp.isSuccessful || obj == null || obj.optString("tag_name").isBlank()) {
                    throw IllegalStateException("HTTP ${resp.code}")
                }
                parseDirectGithubRelease(obj)
            }
        }
        if (directResult.isSuccess) {
            val res = directResult.getOrThrow()
            if (res.ok) return@withContext res
        }

        val directErr = directResult.exceptionOrNull()?.message ?: lctx().getString(R.string.err_network)
        if (!prefs.isPaired || validateUrlSecurity(prefs.brainUrl) != null) {
            return@withContext ReleaseCheckResult(
                ok = false,
                error = lctx().getString(R.string.err_release_fetch_failed, directErr),
            )
        }

        val suffix = if (forceRefresh) "?refresh=1" else ""
        val proxyResult = runCatching {
            val req = Request.Builder()
                .url("${prefs.brainUrl}/v1/edge/latest-release$suffix")
                .header("Authorization", "Bearer ${prefs.deviceToken}")
                .header("X-BetterMe-Protocol", "1")
                .get()
                .build()
            releaseHttp.newCall(req).execute().use { resp ->
                val raw = resp.body?.string().orEmpty()
                val obj = runCatching { JSONObject(raw) }.getOrNull()
                if (!resp.isSuccessful || obj == null || !obj.optBoolean("ok", false)) {
                    val msg = obj?.optString("error")?.ifBlank { null } ?: "HTTP ${resp.code}"
                    throw IllegalStateException(msg)
                }
                parseBrainProxyRelease(obj)
            }
        }
        if (proxyResult.isSuccess) {
            val res = proxyResult.getOrThrow()
            if (res.ok) return@withContext res
        }

        val proxyErr = proxyResult.exceptionOrNull()?.message ?: lctx().getString(R.string.err_network)
        ReleaseCheckResult(
            ok = false,
            error = lctx().getString(R.string.err_release_both_failed, directErr, proxyErr),
        )
    }

    suspend fun sendFeedback(
        itemId: String,
        action: String,
        note: String = "",
        fallbackQueue: OfflineQueue? = null,
        shortTimeout: Boolean = false,
    ): Boolean =
        withContext(Dispatchers.IO) {
            val cleanId = itemId.trim()
            if (cleanId.isBlank() || cleanId.contains('/') || cleanId.contains("..")) return@withContext false
            val encodedId = URLEncoder.encode(cleanId, "UTF-8")
            val endpoint = "/v1/outbox/$encodedId/feedback"
            val payload = JSONObject().apply {
                put("action", action)
                put("note", note)
            }.toString()

            if (!prefs.isPaired || validateUrlSecurity(prefs.brainUrl) != null) {
                fallbackQueue?.enqueue(endpoint, "fb:$cleanId:$action", payload)
                return@withContext false
            }

            val clientToUse = if (shortTimeout) feedbackHttp else http
            val ok = runCatching {
                val req = Request.Builder()
                    .url("${prefs.brainUrl}$endpoint")
                    .header("Authorization", "Bearer ${prefs.deviceToken}")
                    .header("X-BetterMe-Protocol", "1")
                    .post(payload.toRequestBody(JSON_MEDIA))
                    .build()
                clientToUse.newCall(req).execute().use { it.isSuccessful }
            }.getOrDefault(false)

            if (!ok) {
                fallbackQueue?.enqueue(endpoint, "fb:$cleanId:$action", payload)
            }
            ok
        }

    fun buildEventPayload(source: String, title: String, content: String): Pair<String, String> {
        val cleanContent = SecretRedactor.redact(content.trim())
        val cleanTitle = SecretRedactor.redact(title.trim()).ifBlank { cleanContent.take(50) }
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
        val sentKeys = flushQueueReturningKeys(queue)
        eventId in sentKeys
    }

    suspend fun flushQueue(queue: OfflineQueue): Int = flushQueueReturningKeys(queue).size

    private suspend fun flushQueueReturningKeys(queue: OfflineQueue): Set<String> = withContext(Dispatchers.IO) {
        if (!prefs.isPaired) return@withContext emptySet()
        if (validateUrlSecurity(prefs.brainUrl) != null) return@withContext emptySet()
        flushMutex.withLock {
            val sentKeys = mutableSetOf<String>()
            for (item in queue.dueItems(20)) {
                val code = runCatching {
                    val req = Request.Builder()
                        .url("${prefs.brainUrl}${item.endpoint}")
                        .header("Authorization", "Bearer ${prefs.deviceToken}")
                        .header("X-BetterMe-Protocol", "1")
                        .post(item.payloadJson.toRequestBody(JSON_MEDIA))
                        .build()
                    http.newCall(req).execute().use { it.code }
                }.getOrDefault(0)

                when {
                    code in 200..299 -> {
                        queue.markSent(item.id)
                        sentKeys.add(item.eventKey)
                    }
                    code == 401 || code == 403 -> break
                    code in listOf(400, 413, 422) -> queue.markDeadLetter(item.id, "HTTP $code")
                    else -> queue.markRetry(item.id, item.attempts, "HTTP $code")
                }
            }
            sentKeys
        }
    }

    /**
     * Blocking outbound SSE stream loop. Invoke inside a background coroutine/thread.
     * Uses 65s read timeout (Brain pings every 25s) so half-open mobile sockets recover cleanly.
     */
    fun streamOnce(
        onCallCreated: (Call) -> Unit,
        onEvent: (id: String, eventName: String, data: JSONObject) -> Unit,
    ): Int {
        if (!prefs.isPaired) return 401
        if (validateUrlSecurity(prefs.brainUrl) != null) return 400

        val req = runCatching {
            val builder = Request.Builder()
                .url("${prefs.brainUrl}/v1/stream")
                .header("Authorization", "Bearer ${prefs.deviceToken}")
                .header("Accept", "text/event-stream")
                .header("X-BetterMe-Protocol", "1")
                .get()
            if (prefs.lastSseEventId.isNotBlank()) {
                builder.header("Last-Event-ID", prefs.lastSseEventId)
            }
            builder.build()
        }.getOrNull() ?: return 400

        val call = sseHttp.newCall(req)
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
                if (call.isCanceled()) break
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

    companion object {
        private const val GITHUB_RELEASE_REPO = "dfcv24/better-me"
        private const val GITHUB_LATEST_RELEASE_URL = "https://api.github.com/repos/$GITHUB_RELEASE_REPO/releases/latest"
        private const val GITHUB_LATEST_WEB_URL = "https://github.com/$GITHUB_RELEASE_REPO/releases/latest"
        private val RELEASE_TAG_RE = Regex("^[A-Za-z0-9._-]+$")
        private val ALLOWED_RELEASE_HOSTS = setOf(
            "github.com",
            "objects.githubusercontent.com",
            "release-assets.githubusercontent.com",
        )
        private val LEADING_INT_RE = Regex("^(\\d+)")
        private val JSON_MEDIA = "application/json; charset=utf-8".toMediaType()
        private val IPV4_LITERAL_RE = Regex("^(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})$")
        private val flushMutex = Mutex()

        private val http: OkHttpClient = OkHttpClient.Builder()
            .followRedirects(false)
            .followSslRedirects(false)
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(45, TimeUnit.SECONDS)
            .writeTimeout(20, TimeUnit.SECONDS)
            .build()

        private val releaseHttp: OkHttpClient = http.newBuilder()
            .connectTimeout(8, TimeUnit.SECONDS)
            .readTimeout(10, TimeUnit.SECONDS)
            .build()

        private val chatHttp: OkHttpClient = http.newBuilder()
            .readTimeout(120, TimeUnit.SECONDS)
            .build()

        private val feedbackHttp: OkHttpClient = http.newBuilder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(6, TimeUnit.SECONDS)
            .writeTimeout(5, TimeUnit.SECONDS)
            .build()

        private val sseHttp: OkHttpClient = http.newBuilder()
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(65, TimeUnit.SECONDS) // Brain emits ': ping' every 25s
            .build()
    }
}
