package chat.kelo.app.chat

import chat.kelo.app.res.*
import org.jetbrains.compose.resources.StringResource
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.FormatStyle
import java.util.Locale

/**
 * The text rules of the trip card (server trip_card.py; the card is drawn by TripCardView). Pure, so the desktop tests run them
 * without a screen. Times stay local as written; epochs (mail date, check time) are shown in the device's zone; dates and weekdays
 * come from the locale's own formatter.
 */
object TripCardRules {
    private val STATUS: Map<String, StringResource> = mapOf(
        "scheduled" to Res.string.trip_card_status_scheduled,
        "delayed" to Res.string.trip_card_status_delayed,
        "departed" to Res.string.trip_card_status_departed,
        "landed" to Res.string.trip_card_status_landed,
        "cancelled" to Res.string.trip_card_status_cancelled,
        "diverted" to Res.string.trip_card_status_diverted,
    )

    /** The status word of a code; null for "" or an unknown code (then no word shows). */
    fun statusRes(code: String): StringResource? = STATUS[code]

    /** The kind word; an unknown or empty kind is the general word ("booking"). */
    fun kindRes(kind: String): StringResource = when (kind) {
        "flight" -> Res.string.trip_card_kind_flight
        "trip" -> Res.string.trip_card_kind_trip
        "stay" -> Res.string.trip_card_kind_stay
        "train" -> Res.string.trip_card_kind_train
        "parcel" -> Res.string.trip_card_kind_parcel
        else -> Res.string.trip_card_kind_other
    }

    /** The zone's short name after a time: only when the zone is known and is not the device's zone id. */
    fun zoneLabel(zone: String, label: String, deviceZone: String): String =
        if (zone.isBlank() || zone == deviceZone) "" else label

    /** An empty zone: the time is shown with "time zone not known". */
    fun zoneUnknown(zone: String): Boolean = zone.isBlank()

    /** The day mark (+N) of an arrival that is N days after the departure; null when it is the same day. */
    fun dayMark(shift: Int): Int? = shift.takeIf { it > 0 }

    /** Hours and minutes of a duration; null when the server has none. */
    fun duration(minutes: Int?): Pair<Int, Int>? = minutes?.takeIf { it >= 0 }?.let { it / 60 to it % 60 }

    /** "HH:MM" of a local "YYYY-MM-DD HH:MM" as written; "" when there is no time. */
    fun clock(local: String): String = local.substringAfter(' ', "").take(5)

    /** "YYYY-MM-DD" of a local value. */
    fun dateOf(local: String): String = local.take(10)

    /** The local date in the locale's full form, weekday included ("2026년 11월 29일 일요일"); "" when it does not parse. */
    fun localDate(iso: String, locale: Locale): String = runCatching {
        LocalDate.parse(iso.take(10)).format(DateTimeFormatter.ofLocalizedDate(FormatStyle.FULL).withLocale(locale))
    }.getOrDefault("")

    /** A local departure or arrival: the date alone for a date-only leg, else the date and the time as written. */
    fun localTime(local: String, dateOnly: Boolean, locale: Locale): String {
        if (local.isBlank()) return ""
        val date = localDate(local, locale)
        if (dateOnly) return date
        val time = clock(local)
        return listOf(date, time).filter { it.isNotBlank() }.joinToString(" ")
    }

    /** The status time: its clock, with its date only when that date is not the leg's own departure day. */
    fun statusTime(time: String, departLocal: String, locale: Locale): String {
        val c = clock(time)
        if (c.isEmpty()) return ""
        val d = dateOf(time)
        if (d == dateOf(departLocal)) return c
        val short = runCatching {
            LocalDate.parse(d).format(DateTimeFormatter.ofLocalizedDate(FormatStyle.MEDIUM).withLocale(locale))
        }.getOrDefault("")
        return listOf(short, c).filter { it.isNotBlank() }.joinToString(" ")
    }

    /** An epoch moment (seconds) in the device's zone: the date and time in the locale's short form; "" for 0 (not known). */
    fun stamp(epochSeconds: Double, zone: ZoneId, locale: Locale): String {
        if (epochSeconds <= 0.0) return ""
        return DateTimeFormatter.ofLocalizedDateTime(FormatStyle.SHORT).withLocale(locale)
            .format(Instant.ofEpochSecond(epochSeconds.toLong()).atZone(zone))
    }

    /** An epoch moment's date in the device's zone, in the locale's medium form; "" for 0 (not known). */
    fun dateStamp(epochSeconds: Double, zone: ZoneId, locale: Locale): String {
        if (epochSeconds <= 0.0) return ""
        return DateTimeFormatter.ofLocalizedDate(FormatStyle.MEDIUM).withLocale(locale)
            .format(Instant.ofEpochSecond(epochSeconds.toLong()).atZone(zone))
    }
}
