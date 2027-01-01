package com.betterme.edge.data

import android.content.Context
import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import java.util.UUID
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Stores Brain pairing settings locally with Android Keystore AES-256-GCM encryption for the device token.
 */
class EdgePrefs(context: Context) {
    private val prefs = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    var brainUrl: String
        get() = prefs.getString(KEY_BRAIN_URL, "")?.trim()?.trimEnd('/') ?: ""
        set(value) = prefs.edit().putString(KEY_BRAIN_URL, value.trim().trimEnd('/')).apply()

    var deviceId: String
        get() = prefs.getString(KEY_DEVICE_ID, "")?.trim() ?: ""
        set(value) = prefs.edit().putString(KEY_DEVICE_ID, value.trim()).apply()

    var deviceName: String
        get() = prefs.getString(KEY_DEVICE_NAME, null)?.takeIf { it.isNotBlank() }
            ?: "${Build.MANUFACTURER} ${Build.MODEL}".trim()
        set(value) = prefs.edit().putString(KEY_DEVICE_NAME, value.trim()).apply()

    var lastSseEventId: String
        get() = prefs.getString(KEY_LAST_SSE_ID, "") ?: ""
        set(value) = prefs.edit().putString(KEY_LAST_SSE_ID, value).apply()

    var appLanguage: String
        get() = LocaleHelper.normalize(prefs.getString(KEY_APP_LANGUAGE, LocaleHelper.LANG_SYSTEM))
        set(value) {
            prefs.edit().putString(KEY_APP_LANGUAGE, LocaleHelper.normalize(value)).commit()
        }

    val clientFingerprint: String
        get() {
            val existing = prefs.getString(KEY_CLIENT_FP, null)
            if (!existing.isNullOrBlank()) return existing
            val created = UUID.randomUUID().toString()
            prefs.edit().putString(KEY_CLIENT_FP, created).apply()
            return created
        }

    var deviceToken: String
        get() {
            val enc = prefs.getString(KEY_TOKEN_ENC, null) ?: return ""
            return decryptString(enc) ?: ""
        }
        set(value) {
            if (value.isBlank()) {
                prefs.edit().remove(KEY_TOKEN_ENC).apply()
            } else {
                val enc = encryptString(value.trim())
                if (enc != null) {
                    prefs.edit().putString(KEY_TOKEN_ENC, enc).apply()
                }
            }
        }

    fun savePairing(url: String, devId: String, token: String): Boolean {
        val cleanUrl = url.trim().trimEnd('/')
        val cleanId = devId.trim()
        val cleanTok = token.trim()
        if (cleanUrl.isBlank() || cleanId.isBlank() || cleanTok.isBlank()) return false
        val enc = encryptString(cleanTok) ?: return false
        return prefs.edit()
            .putString(KEY_BRAIN_URL, cleanUrl)
            .putString(KEY_DEVICE_ID, cleanId)
            .putString(KEY_TOKEN_ENC, enc)
            .remove(KEY_LAST_SSE_ID)
            .commit()
    }

    val isPaired: Boolean
        get() = brainUrl.isNotBlank() && deviceToken.isNotBlank()

    fun clearPairing() {
        prefs.edit()
            .remove(KEY_BRAIN_URL)
            .remove(KEY_DEVICE_ID)
            .remove(KEY_TOKEN_ENC)
            .remove(KEY_LAST_SSE_ID)
            .commit()
    }

    private fun getOrCreateKey(): SecretKey = synchronized(KEYSTORE_LOCK) {
        val ks = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
        val existing = ks.getKey(KEY_ALIAS, null) as? SecretKey
        if (existing != null) return existing
        val keyGen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        keyGen.init(spec)
        keyGen.generateKey()
    }

    private fun encryptString(plain: String): String? = runCatching {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateKey())
        val iv = cipher.iv
        val ct = cipher.doFinal(plain.toByteArray(Charsets.UTF_8))
        val combined = ByteArray(1 + iv.size + ct.size)
        combined[0] = iv.size.toByte()
        System.arraycopy(iv, 0, combined, 1, iv.size)
        System.arraycopy(ct, 0, combined, 1 + iv.size, ct.size)
        Base64.encodeToString(combined, Base64.NO_WRAP)
    }.getOrNull()

    private fun decryptString(encoded: String): String? = runCatching {
        val combined = Base64.decode(encoded, Base64.NO_WRAP)
        val ivLen = combined[0].toInt() and 0xFF
        val iv = combined.copyOfRange(1, 1 + ivLen)
        val ct = combined.copyOfRange(1 + ivLen, combined.size)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, getOrCreateKey(), GCMParameterSpec(128, iv))
        String(cipher.doFinal(ct), Charsets.UTF_8)
    }.getOrNull()

    companion object {
        private val KEYSTORE_LOCK = Any()
        internal const val PREFS_NAME = "better_me_edge_prefs"
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val KEY_ALIAS = "better_me_edge_token_key"
        private const val KEY_BRAIN_URL = "brain_url"
        private const val KEY_DEVICE_ID = "device_id"
        private const val KEY_DEVICE_NAME = "device_name"
        private const val KEY_CLIENT_FP = "client_fingerprint"
        private const val KEY_TOKEN_ENC = "device_token_enc"
        private const val KEY_LAST_SSE_ID = "last_sse_event_id"
        internal const val KEY_APP_LANGUAGE = "app_language"
    }
}
