package be.hellehond.kobosync

import be.hellehond.kobosync.data.KoboApi
import be.hellehond.kobosync.data.ReadingPosition
import be.hellehond.kobosync.data.Status
import be.hellehond.kobosync.data.mergePosition
import be.hellehond.kobosync.data.positionWithStatus
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class StatusTest {
    private val reading = ReadingPosition(
        status = Status.READING, progressPercent = 40.0, chapterPercent = 12.0,
        source = "OEBPS/ch4.xhtml", value = "kobo.12.3", type = "KoboSpan", modified = 1_000, timesStarted = 2,
    )

    @Test fun finishedCountsAsReadToTheEnd() {
        val p = positionWithStatus(reading, Status.FINISHED, 5_000)
        assertEquals(Status.FINISHED, p.status)
        assertEquals(100.0, p.progressPercent!!, 0.0)
        assertEquals("kobo.12.3", p.value)  // the place is kept
        assertEquals(2, p.timesStarted)
        assertTrue(p.dirty)
        assertEquals(5_000, p.modified)
    }

    @Test fun unreadForgetsThePlace() {
        val p = positionWithStatus(reading, Status.UNREAD, 5_000)
        assertEquals(Status.UNREAD, p.status)
        assertNull(p.progressPercent)
        assertNull(p.value)
        assertEquals(0, p.timesStarted)
        assertTrue(p.dirty)
    }

    @Test fun anUnopenedBookCanBeMarkedReading() {
        val p = positionWithStatus(null, Status.READING, 5_000)
        assertEquals(Status.READING, p.status)
        assertEquals(1, p.timesStarted)
    }

    @Test fun theChangeBeatsAnOlderServerStateButNotANewerOne() {
        val mine = positionWithStatus(reading, Status.FINISHED, 5_000)
        assertEquals(Status.FINISHED, mergePosition(mine, reading).status)
        val newerFromServer = reading.copy(modified = 9_000)
        assertEquals(Status.READING, mergePosition(mine, newerFromServer).status)
        assertFalse(mergePosition(mine, newerFromServer).dirty)
    }

    @Test fun theChangeIsSentAsStatusAndBookmark() {
        val payload = KoboApi.positionPayload("b1", positionWithStatus(reading, Status.FINISHED, 5_000))
        val state = payload["ReadingStates"]!!.jsonArray[0].jsonObject
        assertEquals("Finished", state["StatusInfo"]!!.jsonObject["Status"]!!.jsonPrimitive.content)
        assertEquals("100", state["CurrentBookmark"]!!.jsonObject["ProgressPercent"]!!.jsonPrimitive.content)
        val unread = KoboApi.positionPayload("b1", positionWithStatus(reading, Status.UNREAD, 6_000))
        val bookmark = unread["ReadingStates"]!!.jsonArray[0].jsonObject["CurrentBookmark"]!!.jsonObject
        assertFalse("Location" in bookmark)
        assertFalse("ProgressPercent" in bookmark)
    }
}
