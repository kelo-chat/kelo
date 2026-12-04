package chat.kelo.app.device

import chat.kelo.app.R
import chat.kelo.app.core.ApiError
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.LocalDate
import java.time.ZoneId

class DeviceRulesTest {
    private val seoul = ZoneId.of("Asia/Seoul")

    @Test fun `the sideload and play builds leave out text messages, notifications and the call log`() {
        assertEquals(DeviceFeature.entries, DeviceRules.visible(full = true))
        val play = DeviceRules.visible(full = false)
        assertFalse(DeviceFeature.MESSAGES in play)
        assertFalse(DeviceFeature.CALL_LOG in play)
        assertEquals(listOf(DeviceFeature.CALENDAR, DeviceFeature.CONTACTS, DeviceFeature.DIALER, DeviceFeature.HEALTH), play)
    }

    @Test fun `the play bundle leaves out Health Connect`() {
        assertEquals(listOf(DeviceFeature.CALENDAR, DeviceFeature.CONTACTS, DeviceFeature.DIALER),
            DeviceRules.visible(full = false, health = false))
    }

    @Test fun `coming back sends again only after each row's gap`() {
        val now = 10_000_000_000L
        assertTrue(DeviceRules.due(DeviceFeature.CONTACTS, 0, now))
        assertFalse(DeviceRules.due(DeviceFeature.CONTACTS, now - 3600_000, now))
        assertTrue(DeviceRules.due(DeviceFeature.MESSAGES, now - 11 * 60_000, now))
        assertTrue(DeviceRules.due(DeviceFeature.MESSAGES, now + 5_000, now))   // the clock went back
        assertEquals(30, DeviceRules.messageDays(45))
        assertEquals(90, DeviceRules.messageDays(90))
    }

    @Test fun `own, ongoing, system and left-out notifications are not forwarded`() {
        val n = SeenNote("com.bank", "은행", "입금", "50,000원", 1_000)
        assertTrue(DeviceRules.forward(n, "chat.kelo.app", emptySet()))
        assertFalse(DeviceRules.forward(n.copy(packageName = "chat.kelo.app"), "chat.kelo.app", emptySet()))
        assertFalse(DeviceRules.forward(n, "chat.kelo.app", setOf("com.bank")))
        assertFalse(DeviceRules.forward(n.copy(ongoing = true), "chat.kelo.app", emptySet()))
        assertFalse(DeviceRules.forward(n.copy(foregroundService = true), "chat.kelo.app", emptySet()))
        assertFalse(DeviceRules.forward(n.copy(groupSummary = true), "chat.kelo.app", emptySet()))
        assertFalse(DeviceRules.forward(n.copy(category = "progress"), "chat.kelo.app", emptySet()))
        assertFalse(DeviceRules.forward(n.copy(packageName = "com.android.systemui"), "chat.kelo.app", emptySet()))
        assertFalse(DeviceRules.forward(n.copy(title = " ", text = ""), "chat.kelo.app", emptySet()))
        val body = DeviceRules.notesBody(listOf(n), "Pixel")
        assertEquals("1.0", (body["items"] as JsonArray)[0].let { (it as JsonObject)["at"]!!.jsonPrimitive.content })
    }

    @Test fun `the device name is sent whole, not cut at 40 characters`() {
        val name = "Galaxy S24 Ultra Kelo Work Phone Owner Namho Kang Office 2026 · Kelo"   // 79 characters
        assertEquals(name, DeviceRules.notesBody(emptyList(), name)["device_name"]!!.jsonPrimitive.content)
    }

    @Test fun `contacts, messages and calls become the server's shapes`() {
        val c = DeviceRules.contactsBody(listOf(ContactRow("엄마", listOf("010-1234-5678" to "mobile", "01012345678" to "home"), listOf("m@x.kr"), birthday = "19600508"),
            ContactRow("", emptyList(), emptyList())), "Pixel")
        val items = c["items"] as JsonArray
        assertEquals(1, items.size)
        val mom = items[0] as JsonObject
        assertEquals(1, (mom["phones"] as JsonArray).size)                 // the same number twice is kept once
        assertEquals("1960-05-08", mom["birthday"]!!.jsonPrimitive.content)
        assertNull(DeviceRules.birthday("May 8"))
        val m = DeviceRules.messagesBody(listOf(MessageRow("010", "a".repeat(3000), 2_000, sent = true), MessageRow("011", "b", 3_000, sent = false, mms = true)), 30, true, "Pixel")
        val ms = m["items"] as JsonArray
        assertEquals("011", (ms[0] as JsonObject)["address"]!!.jsonPrimitive.content)   // newest first
        assertEquals("mms", (ms[0] as JsonObject)["kind"]!!.jsonPrimitive.content)
        assertEquals(3_000, (ms[1] as JsonObject)["body"]!!.jsonPrimitive.content.length)   // the body is sent whole
        assertEquals("true", m["can_send"]!!.jsonPrimitive.content)
        assertEquals(listOf("incoming", "outgoing", "missed", "voicemail", "rejected", "blocked"), (1..6).map(DeviceRules::callType))
    }

    @Test fun `health readings become one summary per day of the ticked kinds`() {
        val d1 = LocalDate.of(2026, 11, 6)
        val sleepEnd = d1.plusDays(1).atTime(7, 0).atZone(seoul).toInstant().toEpochMilli()
        val r = HealthReadings(
            steps = mapOf(d1 to 8123L, d1.plusDays(1) to 0L),
            heart = mapOf(d1 to Triple(55.0, 70.0, 140.0)),
            sleep = listOf(sleepEnd - 7 * 3600_000L to sleepEnd, sleepEnd + 3 * 3600_000L to sleepEnd + 3 * 3600_000L + 20 * 60_000L),
            weight = listOf(sleepEnd to 60.04),
        )
        val days = DeviceRules.healthDays(r, setOf("steps", "sleep"), seoul)
        assertEquals(listOf("2026-11-06", "2026-11-07"), days.map { it["day"]!!.jsonPrimitive.content })
        assertEquals("8123", days[0]["steps"]!!.jsonPrimitive.content)
        assertNull(days[0]["heart_avg"])                                       // not ticked: not sent
        assertEquals("440", days[1]["sleep_minutes"]!!.jsonPrimitive.content)  // both sessions that ended that day
        assertNull(days[1]["weight_kg"])
        val all = DeviceRules.healthDays(r, DeviceRules.HEALTH_TYPES.toSet(), seoul)
        assertEquals("60.0", all[1]["weight_kg"]!!.jsonPrimitive.content)
        assertEquals("70.0", all[0]["heart_avg"]!!.jsonPrimitive.content)
    }

    @Test fun `the phone checks a task again before doing it`() {
        fun task(json: String) = DeviceTask.parseList(Json.parseToJsonElement("""{"items": [$json]}""")).single()
        val sms = task("""{"id": 7, "kind": "sms", "number": "010-1234-5678", "text": "곧 가요", "expires_at": 2000}""")
        val allOn: (DeviceFeature) -> Boolean = { true }
        assertNull(DeviceRules.refuse(sms, full = true, on = allOn, smsAllowed = true, calWrite = false, nowS = 1000.0))
        assertEquals("expired", DeviceRules.refuse(sms, true, allOn, true, false, 3000.0))
        assertEquals("this build cannot send texts", DeviceRules.refuse(sms, false, allOn, true, false, 1000.0))
        assertEquals("sending texts is turned off on the phone", DeviceRules.refuse(sms, true, allOn, false, false, 1000.0))
        assertEquals("not a full phone number", DeviceRules.refuse(task("""{"id": 8, "kind": "sms", "number": "1234", "text": "x"}"""), true, allOn, true, false, 0.0))
        val dial = task("""{"id": 9, "kind": "dial", "number": "+82 10-1234-5678"}""")
        assertEquals("the dialer is turned off on the phone", DeviceRules.refuse(dial, true, { it != DeviceFeature.DIALER }, true, true, 0.0))
        assertEquals("+821012345678", DeviceRules.dialNumber(dial.s("number")))
        assertEquals("calendar changes are turned off on the phone",
            DeviceRules.refuse(task("""{"id": 10, "kind": "cal_add", "calendar_id": 3}"""), true, allOn, true, calWrite = false, nowS = 0.0))
        assertEquals(DeviceRules.DialWay.OPEN, DeviceRules.dialWay(visible = true))
        assertEquals(DeviceRules.DialWay.NOTIFY, DeviceRules.dialWay(visible = false))
        assertEquals(1_794_614_400_000L, DeviceRules.allDayMillis("2026-11-14"))
    }

    @Test fun `contact and message text is sent whole, not cut`() {
        val long = "n".repeat(200)
        val phones = (1..12).map { "0100000%04d".format(it) to "mobile" }
        val c = DeviceRules.contactsBody(listOf(ContactRow(long, phones, (1..12).map { "m$it@x.kr" }, org = "o".repeat(200), title = "t".repeat(200))), "Pixel")
        val mom = (c["items"] as JsonArray)[0] as JsonObject
        assertEquals(200, mom["name"]!!.jsonPrimitive.content.length)
        assertEquals(12, (mom["phones"] as JsonArray).size)
        assertEquals(12, (mom["emails"] as JsonArray).size)
        assertEquals(200, mom["org"]!!.jsonPrimitive.content.length)
        assertEquals(200, mom["title"]!!.jsonPrimitive.content.length)
        val m = DeviceRules.messagesBody(listOf(MessageRow("1".repeat(80), "b".repeat(2_500), 1_000, sent = false)), 30, true, "d".repeat(60))
        val msg = (m["items"] as JsonArray)[0] as JsonObject
        assertEquals(80, msg["address"]!!.jsonPrimitive.content.length)
        assertEquals(2_500, msg["body"]!!.jsonPrimitive.content.length)
        assertEquals(60, m["device_name"]!!.jsonPrimitive.content.length)
    }

    @Test fun `every contact, text and call goes to the server`() {
        val contacts = (1..10_001).map { ContactRow("c$it", listOf("010$it" to "mobile"), emptyList()) }
        val c = DeviceRules.contactsBody(contacts, "P")
        assertEquals(10_001, (c["items"] as JsonArray).size)

        val messages = (1..5_001).map { MessageRow("010", "x", it.toLong(), sent = true) }
        val m = DeviceRules.messagesBody(messages, 30, false, "P")
        assertEquals(5_001, (m["items"] as JsonArray).size)

        val calls = (1..5_001).map { CallRow("010", "", 1, it.toLong(), 10) }
        val cl = DeviceRules.callsBody(calls, "P")
        assertEquals(5_001, (cl["items"] as JsonArray).size)
    }

    @Test fun `a send refused for its size says so, any other failure says it failed`() {
        assertTrue(DeviceRules.tooLarge(ApiError(413, "too large")))                                    // an old server's own cap
        assertTrue(DeviceRules.tooLarge(ApiError(413, "request_too_large", code = ApiError.CODE_TOO_LARGE)))   // a tunnel on the way
        assertFalse(DeviceRules.tooLarge(ApiError(502, "e2e_unsupported", code = ApiError.CODE_E2E_UNSUPPORTED)))
        assertFalse(DeviceRules.tooLarge(ApiError(ApiError.NO_RESPONSE, "timeout")))
        assertFalse(DeviceRules.tooLarge(IllegalStateException("x")))
        assertEquals(R.string.device_send_too_large, DeviceRules.failedText(tooLarge = true))
        assertEquals(R.string.device_send_failed, DeviceRules.failedText(tooLarge = false))
    }
}
