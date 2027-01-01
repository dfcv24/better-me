package com.betterme.edge.data

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper

data class QueuedEvent(
    val id: Long,
    val endpoint: String,
    val eventKey: String,
    val payloadJson: String,
    val attempts: Int,
)

/**
 * Lightweight native SQLite offline queue so notes/shared items survive subway/airplane drops.
 */
class OfflineQueue private constructor(context: Context) : SQLiteOpenHelper(context.applicationContext, DB_NAME, null, DB_VERSION) {
    override fun onConfigure(db: SQLiteDatabase) {
        super.onConfigure(db)
        db.enableWriteAheadLogging()
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS outbox_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                endpoint TEXT NOT NULL,
                event_key TEXT NOT NULL UNIQUE,
                payload_json TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_retry_ms INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                last_error TEXT NOT NULL DEFAULT ''
            )
            """.trimIndent()
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) = Unit

    @Synchronized
    fun enqueue(endpoint: String, eventKey: String, payloadJson: String): Boolean {
        val cv = ContentValues().apply {
            put("endpoint", endpoint)
            put("event_key", eventKey)
            put("payload_json", payloadJson)
            put("attempts", 0)
            put("next_retry_ms", 0L)
            put("status", "pending")
            put("last_error", "")
        }
        val rowId = writableDatabase.insertWithOnConflict(
            "outbox_queue",
            null,
            cv,
            SQLiteDatabase.CONFLICT_IGNORE
        )
        return rowId != -1L
    }

    @Synchronized
    fun dueItems(limit: Int = 20): List<QueuedEvent> {
        val now = System.currentTimeMillis()
        val list = mutableListOf<QueuedEvent>()
        readableDatabase.rawQuery(
            "SELECT id, endpoint, event_key, payload_json, attempts FROM outbox_queue WHERE status = 'pending' AND next_retry_ms <= ? ORDER BY id ASC LIMIT ?",
            arrayOf(now.toString(), limit.toString())
        ).use { c ->
            while (c.moveToNext()) {
                list.add(
                    QueuedEvent(
                        id = c.getLong(0),
                        endpoint = c.getString(1),
                        eventKey = c.getString(2),
                        payloadJson = c.getString(3),
                        attempts = c.getInt(4),
                    )
                )
            }
        }
        return list
    }

    @Synchronized
    fun markSent(id: Long) {
        writableDatabase.delete("outbox_queue", "id = ?", arrayOf(id.toString()))
    }

    @Synchronized
    fun markRetry(id: Long, currentAttempts: Int, error: String) {
        val nextAttempts = currentAttempts + 1
        val backoffSec = BACKOFF_STEPS.getOrElse(nextAttempts - 1) { BACKOFF_STEPS.last() }
        val cv = ContentValues().apply {
            put("attempts", nextAttempts)
            put("next_retry_ms", System.currentTimeMillis() + backoffSec * 1000L)
            put("last_error", error.take(300))
        }
        writableDatabase.update("outbox_queue", cv, "id = ?", arrayOf(id.toString()))
    }

    @Synchronized
    fun markDeadLetter(id: Long, error: String) {
        val cv = ContentValues().apply {
            put("status", "dead_letter")
            put("last_error", error.take(300))
        }
        writableDatabase.update("outbox_queue", cv, "id = ?", arrayOf(id.toString()))
    }

    @Synchronized
    fun clearAll() {
        writableDatabase.delete("outbox_queue", null, null)
    }

    @Synchronized
    fun pendingCount(): Int {
        readableDatabase.rawQuery("SELECT COUNT(*) FROM outbox_queue WHERE status = 'pending'", null).use { c ->
            return if (c.moveToFirst()) c.getInt(0) else 0
        }
    }

    companion object {
        private const val DB_NAME = "better_me_edge_queue.db"
        private const val DB_VERSION = 1
        private val BACKOFF_STEPS = longArrayOf(5, 15, 60, 300, 600)

        @Volatile
        private var instance: OfflineQueue? = null

        fun getInstance(context: Context): OfflineQueue =
            instance ?: synchronized(this) {
                instance ?: OfflineQueue(context.applicationContext).also { instance = it }
            }
    }
}
