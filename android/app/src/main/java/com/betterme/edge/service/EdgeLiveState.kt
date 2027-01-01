package com.betterme.edge.service

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update

data class PushCard(
    val itemId: String,
    val kind: String,
    val title: String,
    val body: String,
    val deliveredAt: String,
)

data class LiveStreamSnapshot(
    val status: String = "disconnected", // disconnected | connecting | connected | auth_error
    val pocketCount: Int = 0,
    val pushes: List<PushCard> = emptyList(),
)

object EdgeLiveState {
    private val _state = MutableStateFlow(LiveStreamSnapshot())
    val state: StateFlow<LiveStreamSnapshot> = _state.asStateFlow()

    fun setStatus(status: String) {
        _state.update { it.copy(status = status) }
    }

    fun setPocketCount(count: Int) {
        _state.update { it.copy(pocketCount = count.coerceAtLeast(0)) }
    }

    fun addPush(card: PushCard) {
        _state.update { cur ->
            val filtered = cur.pushes.filterNot { it.itemId == card.itemId }
            cur.copy(pushes = (listOf(card) + filtered).take(30))
        }
    }

    fun removePush(itemId: String) {
        _state.update { cur ->
            cur.copy(pushes = cur.pushes.filterNot { it.itemId == itemId })
        }
    }

    fun reset() {
        _state.value = LiveStreamSnapshot()
    }
}
