package be.hellehond.kobosync

import be.hellehond.kobosync.data.KoboApi
import be.hellehond.kobosync.data.Library
import be.hellehond.kobosync.data.LibraryData
import be.hellehond.kobosync.data.ReadingClock
import be.hellehond.kobosync.data.ReadingPosition
import be.hellehond.kobosync.data.Status
import be.hellehond.kobosync.data.applySync
import be.hellehond.kobosync.data.minutesLeft
import java.io.File
import kotlinx.coroutines.runBlocking
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import mockwebserver3.MockResponse
import mockwebserver3.MockWebServer
import okhttp3.OkHttpClient
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class ReadingClockTest {
    private val minute = 60_000L

    @Test fun pageTurnsAddUpTheTimeBetweenThem() {
        val clock = ReadingClock()
        clock.touch(0)
        clock.touch(minute)
        clock.touch(3 * minute)
        assertEquals(3, clock.takeMinutes())
        assertEquals(0, clock.takeMinutes())
    }

    @Test fun aLongPauseOnOnePageCountsOnlyUpToTheIdleLimit() {
        val clock = ReadingClock(idleLimitMillis = 3 * minute)
        clock.touch(0)
        clock.touch(30 * minute)
        assertEquals(3, clock.takeMinutes())
    }

    @Test fun timeOutsideTheBookDoesNotCount() {
        val clock = ReadingClock()
        clock.touch(0)
        clock.pause(2 * minute)
        clock.touch(60 * minute)  // back in the app: the start of a new stretch
        clock.touch(61 * minute)
        assertEquals(3, clock.takeMinutes())
    }

    @Test fun partOfAMinuteIsKeptForNextTime() {
        val clock = ReadingClock()
        clock.touch(0)
        clock.touch(90_000)
        assertEquals(1, clock.takeMinutes())
        clock.touch(150_000)
        assertEquals(1, clock.takeMinutes())  // 30 s kept + 60 s
    }

    @Test fun leavingTheBookRoundsToTheNearestMinute() {
        val clock = ReadingClock()
        clock.touch(0)
        clock.pause(40_000)
        assertEquals(1, clock.takeMinutes(roundUp = true))
        assertEquals(0, clock.takeMinutes(roundUp = true))
        clock.touch(0)
        clock.pause(20_000)
        assertEquals(0, clock.takeMinutes(roundUp = true))
    }
}

class ReadingTimeSyncTest {
    @get:Rule val folder = TemporaryFolder()
    private lateinit var server: MockWebServer
    private lateinit var library: Library
    private val position = ReadingPosition(Status.READING, 40.0, 10.0, "OEBPS/ch4.xhtml", "kobo.12.3", "KoboSpan",
        modified = 1_793_707_200_000, dirty = true)

    // The state as the server returns it, with 30 minutes read so far (on a Kobo, say).
    private val state = """[{"EntitlementId": "b1", "LastModified": "2026-11-03T12:00:00Z",
        "StatusInfo": {"Status": "Reading", "TimesStartedReading": 1},
        "Statistics": {"SpentReadingMinutes": 30},
        "CurrentBookmark": {"ProgressPercent": 37}}]"""

    @Before fun setUp() {
        server = MockWebServer()
        server.start()
        val api = KoboApi(OkHttpClient(), server.url("/kobo/tok/").toString(), "dev-1", "test")
        library = Library(folder.newFolder()) { api }
    }

    @After fun tearDown() = server.close()

    private fun sentState(body: String) =
        KoboApi.json.parseToJsonElement(body).jsonObject["ReadingStates"]!!.jsonArray[0].jsonObject

    @Test fun theStatisticsAreParsed() {
        val parsed = KoboApi.parsePosition(KoboApi.json.parseToJsonElement(state).jsonArray[0].jsonObject)
        assertEquals(30, parsed.spentMinutes)
        assertNull(KoboApi.parsePosition(KoboApi.json.parseToJsonElement("""{"StatusInfo": {}}""").jsonObject).spentMinutes)
    }

    @Test fun minutesAreAddedToTheTotalOnTheServer() = runBlocking {
        library.setPosition("b1", position)
        library.addReadingMinutes("b1", 5)
        server.enqueue(MockResponse.Builder().body(state).build())
        server.enqueue(MockResponse.Builder().body("""{"RequestResult":"Success"}""").build())

        assertTrue(library.pushPosition("b1"))

        assertEquals("GET", server.takeRequest().method)
        val put = server.takeRequest()
        assertEquals("PUT", put.method)
        val sent = sentState(put.body!!.utf8())
        assertEquals("35", sent["Statistics"]!!.jsonObject["SpentReadingMinutes"]!!.jsonPrimitive.content)
        assertEquals("kobo.12.3", sent["CurrentBookmark"]!!.jsonObject["Location"]!!.jsonObject["Value"]!!.jsonPrimitive.content)
        val data = library.data.value
        assertTrue(data.pendingMinutes.isEmpty())
        assertFalse(data.positions.getValue("b1").dirty)
    }

    @Test fun minutesAloneLeaveThePositionOnTheServerAlone() = runBlocking {
        library.setPosition("b1", position.copy(dirty = false))
        library.addReadingMinutes("b1", 2)
        server.enqueue(MockResponse.Builder().body(state).build())
        server.enqueue(MockResponse.Builder().body("""{"RequestResult":"Success"}""").build())

        assertTrue(library.pushPosition("b1"))

        server.takeRequest()
        val sent = sentState(server.takeRequest().body!!.utf8())
        assertEquals("32", sent["Statistics"]!!.jsonObject["SpentReadingMinutes"]!!.jsonPrimitive.content)
        assertNull(sent["CurrentBookmark"])
        assertNull(sent["StatusInfo"])
        assertTrue(library.data.value.pendingMinutes.isEmpty())
    }

    @Test fun withoutTheServersTotalTheMinutesWait() = runBlocking {
        library.setPosition("b1", position)
        library.addReadingMinutes("b1", 5)
        server.enqueue(MockResponse.Builder().code(500).build())
        server.enqueue(MockResponse.Builder().body("""{"RequestResult":"Success"}""").build())

        assertTrue(library.pushPosition("b1"))

        server.takeRequest()
        val sent = sentState(server.takeRequest().body!!.utf8())
        assertNull(sent["Statistics"])  // never a total made up from our own minutes alone
        assertNotNullBookmark(sent)
        assertEquals(5, library.data.value.pendingMinutes["b1"])
    }

    @Test fun minutesWaitWhenNothingCanBeSent() = runBlocking {
        library.setPosition("b1", position.copy(dirty = false))
        library.addReadingMinutes("b1", 5)
        server.enqueue(MockResponse.Builder().code(500).build())

        assertFalse(library.pushPosition("b1"))

        assertEquals(1, server.requestCount)
        assertEquals(5, library.data.value.pendingMinutes["b1"])
    }

    @Test fun minutesReadWhileSendingAreNotLost() {
        val left = minutesLeft(mapOf("b1" to 7, "b2" to 1), "b1", 5)
        assertEquals(mapOf("b1" to 2, "b2" to 1), left)
        assertEquals(mapOf("b2" to 1), minutesLeft(left, "b1", 2))
    }

    @Test fun removedBooksLoseTheirPendingMinutes() {
        val data = LibraryData(pendingMinutes = mapOf("b1" to 3, "b2" to 4))
        val gone = KoboApi.parseItem(KoboApi.json.parseToJsonElement(
            """{"ChangedEntitlement": {"BookEntitlement": {"Id": "b1", "IsRemoved": true, "OriginCategory": "Imported"},
               "BookMetadata": {"Title": "Tetris"}}}"""))!!
        assertEquals(mapOf("b2" to 4), applySync(data, listOf(gone)).pendingMinutes)
    }

    private fun assertNotNullBookmark(sent: kotlinx.serialization.json.JsonObject) =
        assertTrue(sent["CurrentBookmark"] != null)
}
