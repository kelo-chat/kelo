package chat.kelo.app.chat

import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.width
import androidx.compose.ui.Modifier
import androidx.compose.ui.test.ExperimentalTestApi
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.runComposeUiTest
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.dp
import chat.kelo.app.res.*
import chat.kelo.app.ui.theme.KeloTheme
import kotlinx.serialization.json.Json
import java.time.ZoneId
import java.util.Locale
import kotlin.test.Test
import kotlin.test.assertEquals
import kotlin.test.assertFalse
import kotlin.test.assertNotNull
import kotlin.test.assertNull
import kotlin.test.assertTrue

@OptIn(ExperimentalTestApi::class)
class TripCardRulesTest {
    private val json = Json { ignoreUnknownKeys = true; explicitNulls = false; coerceInputValues = true }
    private val seoul = "Asia/Seoul"

    @Test fun anEmptyZoneHasNoLabelAndIsUnknown() {
        assertEquals("", TripCardRules.zoneLabel("", "KST", seoul))
        assertTrue(TripCardRules.zoneUnknown(""))
        assertFalse(TripCardRules.zoneUnknown(seoul))
    }

    @Test fun theZoneLabelShowsOnlyWhenTheZoneDiffersFromTheDevice() {
        assertEquals("", TripCardRules.zoneLabel(seoul, "KST", seoul))
        assertEquals("JST", TripCardRules.zoneLabel("Asia/Tokyo", "JST", seoul))
    }

    @Test fun noDurationWhenTheServerHasNone() {
        assertNull(TripCardRules.duration(null))
        assertEquals(2 to 15, TripCardRules.duration(135))
        assertEquals(0 to 45, TripCardRules.duration(45))
    }

    @Test fun theDayMarkComesFromTheDayShift() {
        assertNull(TripCardRules.dayMark(0))
        assertEquals(1, TripCardRules.dayMark(1))
        assertEquals(2, TripCardRules.dayMark(2))
    }

    @Test fun eachStatusCodeHasItsOwnWordAndAnUnknownCodeHasNone() {
        val codes = listOf("scheduled", "delayed", "departed", "landed", "cancelled", "diverted")
        val words = codes.map { TripCardRules.statusRes(it) }
        assertTrue(words.all { it != null })
        assertEquals(codes.size, words.toSet().size)
        assertNull(TripCardRules.statusRes(""))
        assertNull(TripCardRules.statusRes("unknown"))
    }

    @Test fun aKindWithoutAWordIsTheGeneralWord() {
        assertEquals(Res.string.trip_card_kind_flight, TripCardRules.kindRes("flight"))
        assertEquals(Res.string.trip_card_kind_trip, TripCardRules.kindRes("trip"))
        assertEquals(Res.string.trip_card_kind_stay, TripCardRules.kindRes("stay"))
        assertEquals(Res.string.trip_card_kind_train, TripCardRules.kindRes("train"))
        assertEquals(Res.string.trip_card_kind_parcel, TripCardRules.kindRes("parcel"))
        assertEquals(Res.string.trip_card_kind_other, TripCardRules.kindRes("other"))
        assertEquals(Res.string.trip_card_kind_other, TripCardRules.kindRes(""))
        assertEquals(Res.string.trip_card_kind_other, TripCardRules.kindRes("cruise"))
    }

    @Test fun aDateOnlyLegShowsTheDateOnly() {
        val text = TripCardRules.localTime("2026-11-29", dateOnly = true, locale = Locale.GERMAN)
        assertEquals(TripCardRules.localDate("2026-11-29", Locale.GERMAN), text)
        assertFalse(text.contains(":"))
    }

    @Test fun timesStayAsWrittenAndDatesUseTheLocaleWeekday() {
        // 2026-11-29 is a Sunday
        assertTrue(TripCardRules.localTime("2026-11-29 23:45", dateOnly = false, locale = Locale.US).endsWith("23:45"))
        assertTrue(TripCardRules.localDate("2026-11-29", Locale.GERMAN).contains("Sonntag"))
        assertTrue(TripCardRules.localDate("2026-11-29", Locale.KOREAN).contains("일요일"))
        assertTrue(TripCardRules.localDate("2026-11-29", Locale.JAPANESE).contains("日曜日"))
    }

    @Test fun theStatusTimeShowsItsDateOnlyOnAnotherDay() {
        assertEquals("08:10", TripCardRules.statusTime("2026-11-29 08:10", "2026-11-29 07:00", Locale.US))
        val other = TripCardRules.statusTime("2026-11-30 08:10", "2026-11-29 07:00", Locale.US)
        assertTrue(other.endsWith("08:10"))
        assertTrue(other.length > "08:10".length)
    }

    @Test fun anEpochIsShownInTheDeviceZoneAndZeroIsNotKnown() {
        assertEquals("", TripCardRules.stamp(0.0, ZoneId.of(seoul), Locale.KOREAN))
        assertEquals("", TripCardRules.dateStamp(0.0, ZoneId.of(seoul), Locale.KOREAN))
        // 1800000000 = 2027-01-15 08:00 UTC = 17:00 in Seoul
        assertTrue(TripCardRules.stamp(1800000000.0, ZoneId.of(seoul), Locale.US).contains("5:00"))
        assertTrue(TripCardRules.stamp(1800000000.0, ZoneId.of("UTC"), Locale.US).contains("8:00"))
    }

    @Test fun aStoredLegDecodesWithItsStatusAndMail() {
        val raw = """
        {"id": 7, "role": "assistant", "content": "a", "created_at": 1.0, "future_key": 3,
         "trip": {"legs": [{
            "name": "Kelo Air KE893 to Shanghai", "label": "Flight KE893, 2026-11-29", "kind": "flight", "flight": "KE893",
            "from": "Incheon", "to": "Pudong", "from_code": "ICN", "to_code": "PVG",
            "depart_local": "2026-11-29 22:40", "depart_zone": "Asia/Seoul", "depart_zone_label": "KST",
            "arrive_local": "2026-11-30 01:15", "arrive_zone": "Asia/Shanghai", "arrive_zone_label": "CST",
            "date_only": false, "day_shift": 1, "duration_min": 155, "reference": "",
            "cancelled": false, "unconfirmed": true,
            "status": {"code": "delayed", "gate": "B12", "terminal": "2", "time": "2026-11-29 23:10", "time_kind": "expected",
                       "host": "example.com", "checked_at": 1800000000},
            "from_mail": {"sender": "Air Example", "mail_at": 1799000000}}],
          "note": "The gate may change."}}
        """
        val m = json.decodeFromString<StoredMessage>(raw)
        val card = assertNotNull(m.trip)
        assertEquals("The gate may change.", card.note)
        val leg = card.legs.single()
        assertEquals("Kelo Air KE893 to Shanghai", leg.name)
        assertEquals("ICN", leg.fromCode)
        assertEquals(1, leg.dayShift)
        assertEquals(155, leg.durationMin)
        assertTrue(leg.unconfirmed)
        assertEquals("delayed", assertNotNull(leg.status).code)
        assertEquals("example.com", leg.status!!.host)
        assertEquals("Air Example", assertNotNull(leg.fromMail).sender)
        assertEquals(card, toChatItem(m).trip)
    }

    @Test fun aLegWithoutZoneOrDurationDecodesAsUnknown() {
        val raw = """{"legs": [{"name": "Hotel", "depart_local": "2026-11-29", "date_only": true,
            "depart_zone": "", "duration_min": null, "status": null}], "note": ""}"""
        val leg = json.decodeFromString<TripCard>(raw).legs.single()
        assertTrue(leg.dateOnly)
        assertEquals("", leg.departZone)
        assertNull(leg.durationMin)
        assertNull(leg.status)
        assertNull(TripCardRules.duration(leg.durationMin))
        assertEquals("Hotel", leg.name)
    }

    @Test fun aLongGermanNameWrapsAndStaysInsideA320dpCard() = runComposeUiTest {
        val name = "Gemeinsame Reiseplanung Hamburg Frankfurt Flughafen Schiene Verbindung Donnerstag"
        setContent {
            KeloTheme(dark = false) {
                Box(Modifier.width(320.dp).testTag("trip.box")) {
                    TripCardView(TripCard(legs = listOf(TripLeg(name = name, label = "Booking", kind = "trip",
                        departLocal = "2026-11-29 08:00", departZone = "Europe/Berlin", departZoneLabel = "CET"))))
                }
            }
        }
        waitForIdle()
        onNodeWithText(name).assertIsDisplayed()
        val box = onNodeWithTag("trip.box").fetchSemanticsNode().size.width
        val text = onNodeWithText(name).fetchSemanticsNode().size.width
        assertTrue(text <= box, "the name is wider than the 320 dp card: $text > $box")
    }

    @Test fun aLongHostAndFlightStayInsideA320dpCard() = runComposeUiTest {
        val host = "very-long-status-host-name-for-a-flight-tracker.example.co.kr"
        setContent {
            KeloTheme(dark = false) {
                Box(Modifier.width(320.dp).testTag("trip.box")) {
                    TripCardView(TripCard(legs = listOf(TripLeg(flight = "KE0000000000000", kind = "flight", name = "Flight",
                        status = TripStatus(code = "scheduled", gate = "A99999999999", checkedAt = 1800000000.0, host = host)))))
                }
            }
        }
        waitForIdle()
        val box = onNodeWithTag("trip.box").fetchSemanticsNode().size.width
        val flight = onNodeWithText("KE0000000000000").fetchSemanticsNode().size.width
        assertTrue(flight <= box, "the flight is wider than the card")
    }
}
