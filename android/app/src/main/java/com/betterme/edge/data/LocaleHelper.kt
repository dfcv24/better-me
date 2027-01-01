package com.betterme.edge.data

import android.content.Context
import android.content.res.Configuration
import java.util.Locale

/**
 * Lightweight per-app locale helper supporting System default, Simplified Chinese, and English
 * without requiring AppCompat dependencies (works cleanly on Android 8.0+ / API 26+).
 */
object LocaleHelper {
    const val LANG_SYSTEM = "system"
    const val LANG_ZH = "zh"
    const val LANG_EN = "en"

    fun normalize(raw: String?): String = when (raw?.trim()?.lowercase()) {
        LANG_ZH -> LANG_ZH
        LANG_EN -> LANG_EN
        else -> LANG_SYSTEM
    }

    fun getSavedLanguage(context: Context): String = runCatching {
        val prefs = context.getSharedPreferences(EdgePrefs.PREFS_NAME, Context.MODE_PRIVATE)
        normalize(prefs.getString(EdgePrefs.KEY_APP_LANGUAGE, LANG_SYSTEM))
    }.getOrDefault(LANG_SYSTEM)

    fun wrapContext(base: Context): Context {
        val lang = getSavedLanguage(base)
        if (lang == LANG_SYSTEM) return base
        val locale = if (lang == LANG_ZH) Locale.SIMPLIFIED_CHINESE else Locale.ENGLISH
        val config = Configuration(base.resources.configuration)
        config.setLocale(locale)
        return base.createConfigurationContext(config)
    }
}
