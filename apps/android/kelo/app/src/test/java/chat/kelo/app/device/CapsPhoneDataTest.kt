package chat.kelo.app.device

import android.provider.ContactsContract
import chat.kelo.app.notify.NotifyRules
import chat.kelo.app.notify.ReplyRules
import chat.kelo.app.phonecal.PhoneCalendarRules
import chat.kelo.app.phonecal.PhoneEvent
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import java.time.ZoneId
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class CapsPhoneDataTest {
    @Test fun customPhoneLabelKeptWhole() {
        // a contact's own phone label is kept whole (it was cut at 30 characters)
        val label = "L".repeat(50)
        assertEquals(label, DeviceReaders.phoneLabel(ContactsContract.CommonDataKinds.Phone.TYPE_CUSTOM, label))
    }

    @Test fun noteJsonKeepsAllFieldsWhole() {
        val n = SeenNote(
            app = "A".repeat(200),
            packageName = "com.example." + "p".repeat(200),
            title = "T".repeat(400),
            text = "X".repeat(3000),
            postedAt = 1_700_000_000_000L,
        )
        val obj = DeviceRules.noteJson(n)
        assertEquals(200, obj["app"]!!.jsonPrimitive.content.length)
        assertEquals(212, obj["package"]!!.jsonPrimitive.content.length)
        assertEquals(400, obj["title"]!!.jsonPrimitive.content.length)
        assertEquals(3000, obj["text"]!!.jsonPrimitive.content.length)
    }

    @Test fun messagesContactsCallsCalendarHealthKeepAllItemsAndTextsWhole() {
        val msg = DeviceRules.messagesBody(
            listOf(MessageRow("1".repeat(100), "b".repeat(4000), 1_000L, sent = false)),
            days = 30, canSend = true, device = "Pixel",
        )["items"]!!.jsonArray[0].jsonObject
        assertEquals(100, msg["address"]!!.jsonPrimitive.content.length)
        assertEquals(4000, msg["body"]!!.jsonPrimitive.content.length)

        val contact = DeviceRules.contactsBody(
            listOf(ContactRow("Name", (1..15).map { "0100000%04d".format(it) to "mobile" }, (1..15).map { "u$it@x.com" })),
            device = "Pixel",
        )["items"]!!.jsonArray[0].jsonObject
        assertEquals(15, contact["phones"]!!.jsonArray.size)
        assertEquals(15, contact["emails"]!!.jsonArray.size)

        val call = DeviceRules.callsBody(
            listOf(CallRow("0".repeat(80), "N".repeat(200), 1, 1_000L, 10)),
            device = "Pixel",
        )["items"]!!.jsonArray[0].jsonObject
        assertEquals(80, call["number"]!!.jsonPrimitive.content.length)
        assertEquals(200, call["name"]!!.jsonPrimitive.content.length)

        val zone = ZoneId.of("Asia/Seoul")
        val events = (1..4500).map { i ->
            PhoneEvent(eventId = i.toLong(), title = "E$i", beginMs = 1_700_000_000_000L + i * 1000L, endMs = 1_700_000_060_000L + i * 1000L,
                allDay = false, notes = if (i == 1) "n".repeat(2000) else "")
        }
        val cleaned = PhoneCalendarRules.clean(events, zone)
        assertEquals(4500, cleaned.size)
        assertEquals(2000, cleaned[0]["notes"]!!.jsonPrimitive.content.length)

        val exercises = (1..40).map { i ->
            ExerciseRow("running", "Ex $i " + "t".repeat(150), 1_700_000_000_000L + i * 60_000L, 1_700_000_030_000L + i * 60_000L)
        }
        val days = DeviceRules.healthDays(HealthReadings(exercise = exercises), setOf("exercise"), zone)
        val exArr = days[0]["exercise"]!!.jsonArray
        assertEquals(40, exArr.size)
        assertTrue(exArr[0].jsonObject["title"]!!.jsonPrimitive.content.length > 150)
    }

    @Test fun noteBufferPersists800NotesAcrossRestartAndSendsAllInBatches() {
        var persisted = ""
        val store = object : NoteBuffer.Store {
            override fun read(): String = persisted
            override fun write(raw: String) { persisted = raw }
        }
        NoteBuffer.useStore(store)
        NoteBuffer.clear()
        for (i in 1..800) {
            NoteBuffer.add(SeenNote("App", "com.app", "T$i", "B$i", 1_700_000_000_000L + i))
        }
        assertEquals(800, NoteBuffer.size())

        // Simulate process restart: reload from persisted string into a fresh buffer state
        NoteBuffer.useStore(store)
        assertEquals(800, NoteBuffer.size())

        val sent = mutableListOf<SeenNote>()
        while (NoteBuffer.size() > 0) {
            val waiting = NoteBuffer.size()
            val batch = NoteBuffer.next()
            assertTrue(batch.size <= 300)
            assertEquals(waiting, NoteBuffer.size())   // next() removes nothing: the batch leaves only once it is sent
            sent += batch
            NoteBuffer.sent(batch)
        }
        assertEquals(800, sent.size)
        assertEquals("T1", sent.first().title)
        assertEquals("T800", sent.last().title)
        assertEquals(0, NoteBuffer.size())
    }

    @Test fun excludeSeenAppsKeeps70Apps() {
        var list = emptyList<Pair<String, String>>()
        for (i in 1..70) {
            list = DeviceRules.addSeenApp(list, "com.app.$i", "App $i")
        }
        assertEquals(70, list.size)
        assertEquals("com.app.70", list.first().first)
    }

    @Test fun replyFinishedHoldsWholeCleanedAnswer() {
        val answer = "## Done\n" + "line ".repeat(500)
        val post = ReplyRules.onFinish(ok = true, sawError = false, visible = false, answer = answer)
        assertTrue(post is ReplyRules.Post.Done)
        assertEquals(NotifyRules.bodyOf(answer), (post as ReplyRules.Post.Done).body)
        assertTrue(post.body.length > 2000)
    }
}
