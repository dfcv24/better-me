package com.betterme.edge

import android.Manifest
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import com.betterme.edge.data.EdgePrefs
import com.betterme.edge.data.LocaleHelper
import com.betterme.edge.data.OfflineQueue
import com.betterme.edge.net.BrainClient
import com.betterme.edge.net.ReleaseCheckResult
import com.betterme.edge.service.BrainStreamService
import com.betterme.edge.service.EdgeLiveState
import com.betterme.edge.service.PushCard
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

private val DarkPalette = darkColorScheme(
    primary = Color(0xFF58A6FF),
    onPrimary = Color(0xFF0D1117),
    background = Color(0xFF0D1117),
    surface = Color(0xFF161B22),
    onBackground = Color(0xFFE6EDF3),
    onSurface = Color(0xFFE6EDF3),
)

private data class ChatBubble(val isUser: Boolean, val text: String)

private object ChatSessionHolder {
    val messages = mutableStateListOf<ChatBubble>()
}

class MainActivity : ComponentActivity() {
    override fun attachBaseContext(newBase: Context) {
        super.attachBaseContext(LocaleHelper.wrapContext(newBase))
    }

    private val incomingPairUri = mutableStateOf("")
    private val notifPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { _ -> }

    private fun handleIncomingIntent(intent: Intent?) {
        val data = intent?.data ?: return
        if (data.scheme == "bm" && data.host == "pair") {
            incomingPairUri.value = data.toString()
            intent.data = null
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIncomingIntent(intent)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (savedInstanceState == null) {
            handleIncomingIntent(intent)
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }

        val appCtx = applicationContext
        val prefs = EdgePrefs(appCtx)
        val queue = OfflineQueue.getInstance(appCtx)
        val client = BrainClient(appCtx, prefs)

        setContent {
            MaterialTheme(colorScheme = DarkPalette) {
                EdgeAppRoot(
                    prefs = prefs,
                    queue = queue,
                    client = client,
                    incomingPairUri = incomingPairUri.value,
                    onConsumeIncomingPairUri = { incomingPairUri.value = "" },
                )
            }
        }
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun EdgeAppRoot(
    prefs: EdgePrefs,
    queue: OfflineQueue,
    client: BrainClient,
    incomingPairUri: String = "",
    onConsumeIncomingPairUri: () -> Unit = {},
) {
    val context = LocalContext.current
    val live by EdgeLiveState.state.collectAsState()
    var selectedTab by rememberSaveable { mutableIntStateOf(if (incomingPairUri.isNotBlank()) 2 else 0) }
    var initializedTab by rememberSaveable { mutableStateOf(false) }

    LaunchedEffect(Unit) {
        val pairedNow = withContext(Dispatchers.IO) { prefs.isPaired }
        if (pairedNow) {
            runCatching { BrainStreamService.start(context) }
        }
        if (!initializedTab) {
            initializedTab = true
            if (!pairedNow || incomingPairUri.isNotBlank()) {
                selectedTab = 2
            }
        }
    }

    LaunchedEffect(incomingPairUri) {
        if (incomingPairUri.isNotBlank()) {
            selectedTab = 2
        }
    }

    val statusDotColor = when (live.status) {
        "connected" -> Color(0xFF3FB950)
        "connecting" -> Color(0xFFD29922)
        else -> Color(0xFFF85149)
    }

    Scaffold(
        modifier = Modifier.fillMaxSize().imePadding(),
        containerColor = MaterialTheme.colorScheme.background,
        topBar = {
            TopAppBar(
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = MaterialTheme.colorScheme.surface,
                    titleContentColor = MaterialTheme.colorScheme.onSurface,
                ),
                title = {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Box(
                            modifier = Modifier
                                .size(10.dp)
                                .clip(CircleShape)
                                .background(statusDotColor)
                        )
                        Spacer(Modifier.width(10.dp))
                        Column {
                            Text(stringResource(R.string.app_name), fontSize = 17.sp, fontWeight = FontWeight.SemiBold)
                            val sub = when (live.status) {
                                "connected" -> if (live.pocketCount > 0) {
                                    stringResource(R.string.status_online_pocket, live.pocketCount)
                                } else {
                                    stringResource(R.string.status_online_sse)
                                }
                                "connecting" -> stringResource(R.string.status_connecting)
                                "auth_error" -> stringResource(R.string.status_auth_error)
                                else -> stringResource(R.string.status_not_connected)
                            }
                            Text(sub, fontSize = 11.sp, color = Color(0xFF8B949E))
                        }
                    }
                }
            )
        },
        bottomBar = {
            NavigationBar(containerColor = MaterialTheme.colorScheme.surface) {
                NavigationBarItem(
                    selected = selectedTab == 0,
                    onClick = { selectedTab = 0 },
                    icon = { Text("💬", fontSize = 18.sp) },
                    label = { Text(stringResource(R.string.nav_chat)) }
                )
                NavigationBarItem(
                    selected = selectedTab == 1,
                    onClick = { selectedTab = 1 },
                    icon = { Text("📝", fontSize = 18.sp) },
                    label = { Text(stringResource(R.string.nav_note)) }
                )
                NavigationBarItem(
                    selected = selectedTab == 2,
                    onClick = { selectedTab = 2 },
                    icon = { Text("🔗", fontSize = 18.sp) },
                    label = { Text(stringResource(R.string.nav_brain)) }
                )
            }
        }
    ) { innerPadding ->
        Box(
            modifier = Modifier
                .fillMaxSize()
                .padding(innerPadding)
        ) {
            when (selectedTab) {
                0 -> ChatScreen(
                    client = client,
                    queue = queue,
                    pushes = live.pushes,
                    messages = ChatSessionHolder.messages,
                    onNeedPair = { selectedTab = 2 }
                )
                1 -> QuickNoteScreen(client = client, queue = queue)
                else -> BrainSettingsScreen(
                    prefs = prefs,
                    queue = queue,
                    client = client,
                    incomingPairUri = incomingPairUri,
                    onConsumeIncomingPairUri = onConsumeIncomingPairUri,
                )
            }
        }
    }
}

@Composable
private fun ChatScreen(
    client: BrainClient,
    queue: OfflineQueue,
    pushes: List<PushCard>,
    messages: MutableList<ChatBubble>,
    onNeedPair: () -> Unit,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var input by rememberSaveable { mutableStateOf("") }
    var sending by remember { mutableStateOf(false) }

    Column(modifier = Modifier.fillMaxSize().padding(12.dp)) {
        LazyColumn(
            modifier = Modifier.weight(1f).fillMaxWidth(),
            verticalArrangement = Arrangement.spacedBy(10.dp)
        ) {
            if (pushes.isNotEmpty()) {
                items(pushes, key = { "push_${it.itemId}" }) { card ->
                    Card(
                        colors = CardDefaults.cardColors(containerColor = Color(0xFF1C2738)),
                        shape = RoundedCornerShape(10.dp),
                        modifier = Modifier.fillMaxWidth()
                    ) {
                        Column(modifier = Modifier.padding(14.dp)) {
                            Text(card.title, fontWeight = FontWeight.SemiBold, color = Color(0xFF58A6FF), fontSize = 14.sp)
                            Spacer(Modifier.height(4.dp))
                            Text(card.body, fontSize = 13.sp, color = Color(0xFFE6EDF3))
                            Spacer(Modifier.height(10.dp))
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                Button(onClick = {
                                    EdgeLiveState.removePush(card.itemId)
                                    scope.launch {
                                        client.sendFeedback(card.itemId, "accept", "via Android app", fallbackQueue = queue)
                                    }
                                }) { Text(stringResource(R.string.action_approve)) }
                                OutlinedButton(onClick = {
                                    EdgeLiveState.removePush(card.itemId)
                                    scope.launch {
                                        client.sendFeedback(card.itemId, "dismiss", "via Android app", fallbackQueue = queue)
                                    }
                                }) { Text(stringResource(R.string.action_dismiss)) }
                            }
                        }
                    }
                }
            }

            if (messages.isEmpty() && pushes.isEmpty()) {
                item {
                    Card(
                        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
                        modifier = Modifier.fillMaxWidth()
                    ) {
                        Column(modifier = Modifier.padding(16.dp)) {
                            Text(stringResource(R.string.chat_empty_title), fontSize = 14.sp, fontWeight = FontWeight.Medium)
                            Spacer(Modifier.height(6.dp))
                            Text(
                                stringResource(R.string.chat_empty_desc),
                                fontSize = 12.sp,
                                color = Color(0xFF8B949E)
                            )
                        }
                    }
                }
            }

            items(messages) { msg ->
                val bg = if (msg.isUser) Color(0xFF1F6FEB) else MaterialTheme.colorScheme.surface
                val align = if (msg.isUser) Alignment.CenterEnd else Alignment.CenterStart
                Box(modifier = Modifier.fillMaxWidth(), contentAlignment = align) {
                    Card(
                        colors = CardDefaults.cardColors(containerColor = bg),
                        shape = RoundedCornerShape(12.dp),
                    ) {
                        Text(
                            text = msg.text,
                            modifier = Modifier.padding(horizontal = 14.dp, vertical = 10.dp),
                            color = Color.White,
                            fontSize = 14.sp
                        )
                    }
                }
            }
        }

        Spacer(Modifier.height(8.dp))
        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedTextField(
                value = input,
                onValueChange = { input = it },
                modifier = Modifier.weight(1f),
                placeholder = { Text(stringResource(R.string.chat_input_placeholder)) },
                maxLines = 4
            )
            Spacer(Modifier.width(8.dp))
            Button(
                enabled = !sending && input.isNotBlank(),
                onClick = {
                    val prompt = input.trim()
                    input = ""
                    messages.add(ChatBubble(true, prompt))
                    sending = true
                    scope.launch {
                        val res = client.chat(prompt)
                        sending = false
                        if (res.ok) {
                            messages.add(ChatBubble(false, res.reply.ifBlank { context.getString(R.string.chat_empty_reply) }))
                        } else {
                            messages.add(ChatBubble(false, context.getString(R.string.chat_error_prefix, res.error)))
                            if (res.needsPair) {
                                onNeedPair()
                            }
                        }
                    }
                }
            ) {
                Text(stringResource(if (sending) R.string.chat_sending else R.string.chat_send))
            }
        }
    }
}

@Composable
private fun QuickNoteScreen(client: BrainClient, queue: OfflineQueue) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var title by rememberSaveable { mutableStateOf("") }
    var content by rememberSaveable { mutableStateOf("") }
    var statusMsg by remember { mutableStateOf("") }
    var pending by remember { mutableIntStateOf(0) }

    LaunchedEffect(Unit) {
        pending = withContext(Dispatchers.IO) { queue.pendingCount() }
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp)
    ) {
        Text(stringResource(R.string.note_screen_title), fontSize = 16.sp, fontWeight = FontWeight.SemiBold)
        Text(
            stringResource(R.string.note_screen_desc),
            fontSize = 12.sp,
            color = Color(0xFF8B949E)
        )
        OutlinedTextField(
            value = title,
            onValueChange = { title = it },
            label = { Text(stringResource(R.string.note_title_label)) },
            modifier = Modifier.fillMaxWidth(),
            singleLine = true
        )
        OutlinedTextField(
            value = content,
            onValueChange = { content = it },
            label = { Text(stringResource(R.string.note_content_label)) },
            modifier = Modifier.fillMaxWidth().height(160.dp)
        )
        Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            Button(
                enabled = content.isNotBlank(),
                onClick = {
                    val t = title
                    val c = content
                    title = ""
                    content = ""
                    scope.launch {
                        val sentNow = client.enqueueAndFlushNote(queue, "mobile:android_note", t, c)
                        pending = withContext(Dispatchers.IO) { queue.pendingCount() }
                        statusMsg = if (sentNow) {
                            context.getString(R.string.note_status_sent)
                        } else {
                            context.getString(R.string.note_status_queued, pending)
                        }
                    }
                }
            ) { Text(stringResource(R.string.note_btn_send)) }

            OutlinedButton(onClick = {
                scope.launch {
                    val n = client.flushQueue(queue)
                    pending = withContext(Dispatchers.IO) { queue.pendingCount() }
                    statusMsg = context.getString(R.string.note_status_flushed, n, pending)
                }
            }) { Text(stringResource(R.string.note_btn_sync, pending)) }
        }
        if (statusMsg.isNotBlank()) {
            Text(statusMsg, fontSize = 13.sp, color = Color(0xFF3FB950))
        }
    }
}

@Composable
private fun BrainSettingsScreen(
    prefs: EdgePrefs,
    queue: OfflineQueue,
    client: BrainClient,
    incomingPairUri: String = "",
    onConsumeIncomingPairUri: () -> Unit = {},
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    var pairInput by rememberSaveable { mutableStateOf("") }
    var manualCode by rememberSaveable { mutableStateOf("") }
    var deviceName by rememberSaveable { mutableStateOf(prefs.deviceName) }
    var feedback by remember { mutableStateOf("") }
    var isPaired by remember { mutableStateOf(false) }
    var pairing by remember { mutableStateOf(false) }
    var pendingCount by remember { mutableIntStateOf(0) }
    var healthText by remember { mutableStateOf("") }
    var selectedLang by remember { mutableStateOf(prefs.appLanguage) }
    var checkingUpdate by remember { mutableStateOf(false) }
    var releaseResult by remember { mutableStateOf<ReleaseCheckResult?>(null) }
    var updateBrowserErr by remember { mutableStateOf("") }

    LaunchedEffect(Unit) {
        val (p, cnt) = withContext(Dispatchers.IO) { prefs.isPaired to queue.pendingCount() }
        isPaired = p
        pendingCount = cnt
    }

    LaunchedEffect(incomingPairUri) {
        if (incomingPairUri.isNotBlank()) {
            pairInput = incomingPairUri
            val parsedTarget = client.parsePairingUri(incomingPairUri)?.first
            feedback = if (parsedTarget != null) {
                context.getString(R.string.brain_pair_link_loaded_target, parsedTarget)
            } else {
                context.getString(R.string.brain_pair_link_loaded_generic)
            }
            onConsumeIncomingPairUri()
        }
    }

    LaunchedEffect(isPaired) {
        if (isPaired) {
            pendingCount = withContext(Dispatchers.IO) { queue.pendingCount() }
            val h = client.health()
            healthText = if (h.ok) {
                context.getString(R.string.brain_health_ok, h.latencyMs, h.brainVersion, h.inboxPending)
            } else {
                context.getString(R.string.brain_health_unreachable, h.error)
            }
        }
    }

    val decodedTargetUrl = remember(pairInput) {
        if (pairInput.trim().startsWith("bm://pair")) client.parsePairingUri(pairInput)?.first else null
    }

    Column(
        modifier = Modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp)
    ) {
        Card(
            colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
            modifier = Modifier.fillMaxWidth()
        ) {
            Column(modifier = Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Text(stringResource(R.string.brain_card_title), fontWeight = FontWeight.SemiBold, fontSize = 15.sp)
                Text(
                    if (isPaired) {
                        stringResource(R.string.brain_paired_info, prefs.brainUrl, prefs.deviceId, pendingCount)
                    } else {
                        stringResource(R.string.brain_not_paired_hint)
                    },
                    fontSize = 12.sp,
                    color = Color(0xFF8B949E)
                )
                if (healthText.isNotBlank()) {
                    Text(healthText, fontSize = 12.sp, color = Color(0xFF58A6FF))
                }
            }
        }

        OutlinedTextField(
            value = pairInput,
            onValueChange = { pairInput = it },
            label = { Text(stringResource(R.string.brain_pair_input_label)) },
            modifier = Modifier.fillMaxWidth(),
            maxLines = 3
        )
        if (!decodedTargetUrl.isNullOrBlank()) {
            val previewText = if (isPaired && decodedTargetUrl != prefs.brainUrl) {
                stringResource(R.string.brain_target_preview_replace, decodedTargetUrl, prefs.brainUrl)
            } else {
                stringResource(R.string.brain_target_preview, decodedTargetUrl)
            }
            Text(
                previewText,
                fontSize = 12.sp,
                color = Color(0xFFD29922)
            )
        }
        OutlinedTextField(
            value = manualCode,
            onValueChange = { manualCode = it },
            label = { Text(stringResource(R.string.brain_pair_code_label)) },
            modifier = Modifier.fillMaxWidth(),
            singleLine = true
        )
        OutlinedTextField(
            value = deviceName,
            onValueChange = { deviceName = it },
            label = { Text(stringResource(R.string.brain_device_name_label)) },
            modifier = Modifier.fillMaxWidth(),
            singleLine = true
        )

        Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            Button(
                enabled = !pairing && pairInput.isNotBlank(),
                onClick = {
                    pairing = true
                    prefs.deviceName = deviceName
                    scope.launch {
                        val res = client.pairFromUriOrManual(
                            pairInput,
                            manualCode,
                            queueToResetOnBrainChange = queue,
                        )
                        pairing = false
                        if (res.ok) {
                            isPaired = true
                            pairInput = ""
                            manualCode = ""
                            pendingCount = withContext(Dispatchers.IO) { queue.pendingCount() }
                            feedback = context.getString(R.string.brain_pair_success, res.deviceId)
                            runCatching { BrainStreamService.restart(context) }
                        } else {
                            feedback = context.getString(R.string.brain_pair_failed, res.error)
                        }
                    }
                }
            ) { Text(stringResource(if (pairing) R.string.brain_btn_pairing else R.string.brain_btn_pair)) }

            OutlinedButton(onClick = {
                scope.launch {
                    val h = client.health()
                    healthText = if (h.ok) {
                        context.getString(R.string.brain_health_ok_short, h.latencyMs, h.brainVersion)
                    } else {
                        context.getString(R.string.brain_health_failed, h.error)
                    }
                }
            }) { Text(stringResource(R.string.brain_btn_test_health)) }
        }

        Row(horizontalArrangement = Arrangement.spacedBy(10.dp)) {
            OutlinedButton(onClick = {
                runCatching { BrainStreamService.start(context) }
                feedback = context.getString(R.string.brain_push_started)
            }) { Text(stringResource(R.string.brain_btn_start_push)) }

            OutlinedButton(onClick = {
                val intent = Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                    data = Uri.fromParts("package", context.packageName, null)
                }
                context.startActivity(intent)
            }) { Text(stringResource(R.string.brain_btn_battery_settings)) }
        }

        if (isPaired) {
            OutlinedButton(onClick = {
                scope.launch {
                    runCatching { BrainStreamService.cancelAllPushNotifications(context) }
                    runCatching { BrainStreamService.stop(context) }
                    withContext(Dispatchers.IO) {
                        prefs.clearPairing()
                        queue.clearAll()
                    }
                    EdgeLiveState.reset()
                    ChatSessionHolder.messages.clear()
                    isPaired = false
                    pendingCount = 0
                    healthText = ""
                    feedback = context.getString(R.string.brain_unpaired_feedback)
                }
            }) { Text(stringResource(R.string.brain_btn_unpair), color = Color(0xFFF85149)) }
        }

        if (feedback.isNotBlank()) {
            Text(feedback, fontSize = 13.sp, color = Color(0xFF3FB950))
        }

        Card(
            colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
            modifier = Modifier.fillMaxWidth()
        ) {
            Column(modifier = Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(stringResource(R.string.lang_card_title), fontWeight = FontWeight.SemiBold, fontSize = 15.sp)
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    val langOptions = listOf(
                        LocaleHelper.LANG_SYSTEM to R.string.lang_system,
                        LocaleHelper.LANG_ZH to R.string.lang_zh,
                        LocaleHelper.LANG_EN to R.string.lang_en,
                    )
                    for ((code, labelRes) in langOptions) {
                        val onPick = {
                            if (selectedLang != code) {
                                selectedLang = code
                                prefs.appLanguage = code
                                if (isPaired) {
                                    runCatching { BrainStreamService.start(context) }
                                }
                                (context as? Activity)?.recreate()
                            }
                        }
                        if (selectedLang == code) {
                            Button(onClick = onPick) { Text(stringResource(labelRes)) }
                        } else {
                            OutlinedButton(onClick = onPick) { Text(stringResource(labelRes)) }
                        }
                    }
                }
            }
        }

        Card(
            colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface),
            modifier = Modifier.fillMaxWidth()
        ) {
            Column(modifier = Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(stringResource(R.string.update_card_title), fontWeight = FontWeight.SemiBold, fontSize = 15.sp)
                Text(
                    stringResource(R.string.update_current_version, BuildConfig.VERSION_NAME),
                    fontSize = 12.sp,
                    color = Color(0xFF8B949E)
                )
                OutlinedButton(
                    enabled = !checkingUpdate,
                    onClick = {
                        checkingUpdate = true
                        updateBrowserErr = ""
                        scope.launch {
                            val res = client.checkLatestRelease(forceRefresh = false)
                            checkingUpdate = false
                            releaseResult = res
                        }
                    }
                ) {
                    Text(stringResource(if (checkingUpdate) R.string.update_btn_checking else R.string.update_btn_check))
                }
                val rel = releaseResult
                if (rel != null) {
                    if (!rel.ok) {
                        Text(
                            stringResource(R.string.update_failed, rel.error),
                            fontSize = 12.sp,
                            color = Color(0xFFF85149)
                        )
                    } else {
                        val srcName = stringResource(
                            if (rel.source == "brain_proxy") R.string.update_source_brain else R.string.update_source_github
                        )
                        if (!rel.hasUpdate) {
                            Text(
                                stringResource(R.string.update_up_to_date, rel.currentVersion, srcName),
                                fontSize = 12.sp,
                                color = Color(0xFF3FB950)
                            )
                        } else {
                            Text(
                                stringResource(R.string.update_available, rel.latestVersion, srcName),
                                fontSize = 13.sp,
                                fontWeight = FontWeight.Medium,
                                color = Color(0xFFD29922)
                            )
                            if (rel.notes.isNotBlank()) {
                                Text(
                                    rel.notes.take(400),
                                    fontSize = 12.sp,
                                    color = Color(0xFF8B949E)
                                )
                            }
                            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                if (rel.apkUrl.isNotBlank()) {
                                    Button(onClick = {
                                        val ok = runCatching {
                                            context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(rel.apkUrl)))
                                            true
                                        }.getOrDefault(false)
                                        if (!ok) {
                                            updateBrowserErr = context.getString(R.string.update_no_browser)
                                        }
                                    }) { Text(stringResource(R.string.update_btn_download_apk)) }
                                }
                                if (rel.htmlUrl.isNotBlank()) {
                                    OutlinedButton(onClick = {
                                        val ok = runCatching {
                                            context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(rel.htmlUrl)))
                                            true
                                        }.getOrDefault(false)
                                        if (!ok) {
                                            updateBrowserErr = context.getString(R.string.update_no_browser)
                                        }
                                    }) { Text(stringResource(R.string.update_btn_release_page)) }
                                }
                            }
                        }
                    }
                }
                if (updateBrowserErr.isNotBlank()) {
                    Text(updateBrowserErr, fontSize = 12.sp, color = Color(0xFFF85149))
                }
            }
        }
    }
}
