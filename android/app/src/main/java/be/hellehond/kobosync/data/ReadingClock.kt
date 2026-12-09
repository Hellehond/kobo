package be.hellehond.kobosync.data

/**
 * Counts the time spent reading. Every page turn, and every return to the
 * book, is a sign of life: the time since the previous one counts, but never
 * more than [idleLimitMillis], so a phone left open on a page does not read.
 */
class ReadingClock(private val idleLimitMillis: Long = 3 * 60_000L) {
    private var last: Long? = null
    private var carryMillis = 0L

    /** The reader is active at [now]. */
    fun touch(now: Long) {
        last?.let { carryMillis += (now - it).coerceIn(0, idleLimitMillis) }
        last = now
    }

    /** The reader leaves the book at [now]; nothing counts until the next [touch]. */
    fun pause(now: Long) {
        touch(now)
        last = null
    }

    /**
     * The whole minutes counted since the last call. With [roundUp] a rest of
     * half a minute or more counts as one more, and nothing is carried over.
     */
    fun takeMinutes(roundUp: Boolean = false): Int {
        if (roundUp) {
            val minutes = ((carryMillis + 30_000) / 60_000).toInt()
            carryMillis = 0
            return minutes
        }
        val minutes = (carryMillis / 60_000).toInt()
        carryMillis -= minutes * 60_000L
        return minutes
    }
}
