package be.hellehond.kobosync.data

import java.io.File
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.serialization.encodeToString

/** Applies one page of sync results to the stored library. Pure, for testing. */
fun applySync(data: LibraryData, items: List<SyncItem>): LibraryData {
    val books = data.books.toMutableMap()
    val positions = data.positions.toMutableMap()
    val downloaded = data.downloaded.toMutableMap()
    val pending = data.pendingMinutes.toMutableMap()
    for (item in items) {
        when (item) {
            is SyncItem.BookChanged -> {
                val id = item.book.id
                if (item.removed) {
                    books.remove(id)
                    positions.remove(id)
                    downloaded.remove(id)
                    pending.remove(id)
                } else {
                    books[id] = item.book
                    item.position?.let { positions[id] = mergePosition(positions[id], it) }
                }
            }
            is SyncItem.PositionChanged ->
                if (item.bookId in books) positions[item.bookId] = mergePosition(positions[item.bookId], item.position)
        }
    }
    return data.copy(books = books, positions = positions, downloaded = downloaded, pendingMinutes = pending)
}

/** [pending] after [reported] minutes of a book were sent to the server. */
fun minutesLeft(pending: Map<String, Int>, bookId: String, reported: Int): Map<String, Int> {
    val left = (pending[bookId] ?: 0) - reported
    return if (left > 0) pending + (bookId to left) else pending - bookId
}

/**
 * The books and reading positions on this device, kept in one JSON file, and
 * their exchange with the server.
 */
class Library(private val dir: File, private val apiProvider: () -> KoboApi?) {
    private val file = File(dir, "library.json")
    private val booksDir = File(dir, "books").apply { mkdirs() }
    private val mutex = Mutex()
    private val _data = MutableStateFlow(load())
    val data: StateFlow<LibraryData> = _data.asStateFlow()

    private fun load(): LibraryData =
        try {
            if (file.exists()) KoboApi.json.decodeFromString<LibraryData>(file.readText()) else LibraryData()
        } catch (e: Exception) {
            LibraryData()
        }

    private fun save(data: LibraryData) {
        _data.value = data
        val tmp = File(dir, "library.json.tmp")
        tmp.writeText(KoboApi.json.encodeToString(data))
        tmp.renameTo(file)
    }

    fun bookFile(bookId: String): File = File(booksDir, "$bookId.epub")

    fun isDownloaded(bookId: String): Boolean = bookFile(bookId).exists()

    /** The file on this device is older than the version the server now offers. */
    fun isOutdated(book: Book): Boolean =
        isDownloaded(book.id) && _data.value.downloaded[book.id].let { it != null && it != book.modified }

    /** Pull changes, then push positions changed here that the server has not overruled. */
    suspend fun sync() = withContext(Dispatchers.IO) {
        val api = apiProvider() ?: throw ApiException("Nog geen server ingesteld.")
        mutex.withLock {
            var data = _data.value
            var token = data.syncToken
            var pages = 0
            do {
                val page = api.sync(token)
                data = applySync(data, page.items).copy(syncToken = page.token)
                token = page.token
            } while (page.more && ++pages < 200)
            for (id in data.positions.filterValues { it.dirty }.keys + data.pendingMinutes.keys) {
                if (id !in data.books) continue
                val position = data.positions[id]?.takeIf { it.dirty }
                val minutes = data.pendingMinutes[id] ?: 0
                try {
                    val reported = send(api, id, position, minutes) ?: continue
                    data = data.copy(
                        positions = if (position != null) data.positions + (id to position.copy(dirty = false)) else data.positions,
                        pendingMinutes = minutesLeft(data.pendingMinutes, id, reported),
                    )
                } catch (e: Exception) {
                    // Stays unsent; the next sync tries again.
                }
            }
            for (stale in booksDir.listFiles().orEmpty()) {
                if (stale.name.removeSuffix(".epub") !in data.books) stale.delete()
            }
            save(data.copy(lastSync = System.currentTimeMillis()))
        }
    }

    suspend fun download(book: Book, onProgress: (Float) -> Unit = {}) = withContext(Dispatchers.IO) {
        val api = apiProvider() ?: throw ApiException("Nog geen server ingesteld.")
        val url = book.downloadUrl ?: throw ApiException("Dit boek heeft geen download.")
        api.download(url, bookFile(book.id)) { done, total ->
            if (total > 0) onProgress(done.toFloat() / total)
        }
        mutex.withLock { save(_data.value.let { it.copy(downloaded = it.downloaded + (book.id to book.modified)) }) }
    }

    suspend fun removeDownload(bookId: String) = withContext(Dispatchers.IO) {
        bookFile(bookId).delete()
        mutex.withLock { save(_data.value.let { it.copy(downloaded = it.downloaded - bookId) }) }
    }

    /** The freshest position for a book: asks the server, falls back to what is stored. */
    suspend fun refreshPosition(bookId: String): ReadingPosition? = withContext(Dispatchers.IO) {
        val remote = try {
            apiProvider()?.getPosition(bookId)
        } catch (e: Exception) {
            null
        }
        mutex.withLock {
            val local = _data.value.positions[bookId]
            if (remote == null) return@withLock local
            val merged = mergePosition(local, remote)
            if (merged != local) save(_data.value.let { it.copy(positions = it.positions + (bookId to merged)) })
            merged
        }
    }

    /** Record a position read on this device. */
    suspend fun setPosition(bookId: String, position: ReadingPosition) = withContext(Dispatchers.IO) {
        mutex.withLock { save(_data.value.let { it.copy(positions = it.positions + (bookId to position)) }) }
    }

    /** Set the status of a book by hand and send it to the server. */
    suspend fun setStatus(bookId: String, status: String): Boolean {
        val current = _data.value.positions[bookId]
        setPosition(bookId, positionWithStatus(current, status, System.currentTimeMillis()))
        return pushPosition(bookId)
    }

    /**
     * Report a changed position and/or reading time to the server.
     *
     * The reading time goes as a new total: what the server knows now, which
     * may have grown on a Kobo, plus [minutes]. Without the server's total
     * the minutes wait. Returns the minutes reported, or null when there was
     * nothing that could be sent. Throws when the server cannot be reached.
     */
    private fun send(api: KoboApi, bookId: String, position: ReadingPosition?, minutes: Int): Int? {
        var total: Int? = null
        if (minutes > 0) {
            val remote = try {
                api.getPosition(bookId)
            } catch (e: Exception) {
                null
            }
            if (remote != null) total = (remote.spentMinutes ?: 0) + minutes
        }
        if (position == null && total == null) return null
        api.putState(bookId, position, total)
        return if (total != null) minutes else 0
    }

    /** Note minutes read on this device; they are sent with the next push. */
    suspend fun addReadingMinutes(bookId: String, minutes: Int) = withContext(Dispatchers.IO) {
        if (minutes <= 0) return@withContext
        mutex.withLock {
            save(_data.value.let { it.copy(pendingMinutes = it.pendingMinutes + (bookId to ((it.pendingMinutes[bookId] ?: 0) + minutes))) })
        }
    }

    /** Send a book's position and reading time to the server if they have unsent changes. */
    suspend fun pushPosition(bookId: String): Boolean = withContext(Dispatchers.IO) {
        val api = apiProvider() ?: return@withContext false
        val position = _data.value.positions[bookId]?.takeIf { it.dirty }
        val minutes = _data.value.pendingMinutes[bookId] ?: 0
        if (position == null && minutes == 0) return@withContext true
        try {
            val reported = send(api, bookId, position, minutes) ?: return@withContext false
            mutex.withLock {
                val current = _data.value
                var next = current
                // Only clear the flag if nothing newer was recorded meanwhile.
                if (position != null && current.positions[bookId] == position) {
                    next = next.copy(positions = next.positions + (bookId to position.copy(dirty = false)))
                }
                next = next.copy(pendingMinutes = minutesLeft(next.pendingMinutes, bookId, reported))
                if (next != current) save(next)
            }
            true
        } catch (e: Exception) {
            false
        }
    }

    suspend fun clear() = withContext(Dispatchers.IO) {
        mutex.withLock {
            booksDir.listFiles().orEmpty().forEach { it.delete() }
            save(LibraryData())
        }
    }
}
