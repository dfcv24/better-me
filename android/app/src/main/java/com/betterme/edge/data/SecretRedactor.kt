package com.betterme.edge.data

/**
 * Deterministic off-device secret redaction matching `better_me_protocol/redact.py`.
 */
object SecretRedactor {
    private val patterns: List<Pair<Regex, String>> = listOf(
        Regex("-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\\s\\S]+?-----END [A-Z0-9 ]*PRIVATE KEY-----") to "[REDACTED_PRIVATE_KEY]",
        Regex("\\bbme_live_[A-Za-z0-9_-]{16,}\\b") to "[REDACTED_DEVICE_TOKEN]",
        Regex("\\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\\+srv)?|redis|amqp)://[^\\s\"'<>`]+", RegexOption.IGNORE_CASE) to "[REDACTED_CONN_URI]",
        Regex("\\bsk-(?:proj-|ant-api\\d+-|live-|test-)?[A-Za-z0-9_-]{16,}\\b") to "[REDACTED_API_KEY]",
        Regex("\\b(?:AIza[0-9A-Za-z_-]{20,}|xai-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{16,})\\b") to "[REDACTED_API_KEY]",
        Regex("\\bBearer\\s+[A-Za-z0-9._~+/=-]{20,}\\b") to "Bearer [REDACTED_TOKEN]",
        Regex("([?&](?:api[_-]?key|apikey|access[_-]?token|token|secret|key)=)([A-Za-z0-9._~+/=-]{16,})", RegexOption.IGNORE_CASE) to "$1[REDACTED_SECRET]",
        Regex("(\\b(?:api[_-]?key|app[_-]?secret|client[_-]?secret|secret[_-]?key|access[_-]?token|refresh[_-]?token|db[_-]?password|password|passwd|private[_-]?key)\\b\\s*[\"']?\\s*[:=]\\s*[\"']?)([^\\s\"',;}{]{8,})", RegexOption.IGNORE_CASE) to "$1[REDACTED_SECRET]",
    )

    fun redact(text: String): String {
        if (text.isBlank()) return text
        var out = text
        for ((regex, repl) in patterns) {
            out = regex.replace(out, repl)
        }
        return out
    }
}
