package chat.kelo.app.chat

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.material3.MaterialTheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import chat.kelo.app.chat.vault.CardBox
import chat.kelo.app.res.*
import chat.kelo.app.ui.text.Text
import chat.kelo.app.ui.text.plural
import chat.kelo.app.ui.text.string
import chat.kelo.app.ui.text.textLocale
import chat.kelo.app.ui.theme.Kelo
import java.time.ZoneId
import java.util.Locale

/**
 * The trip card under an agent message (server trip_card.py, pattern ComparisonCardView). One block per leg: the kind word, the flight,
 * the booking's own name, the route, the times as written, the duration, the reference, the status, the check, the unconfirmed line and
 * the mail it came from; then the note. No buttons. Codes, flights, gates and hosts stay on one line and ellipsize; the rest wraps.
 */
@Composable
fun TripCardView(card: TripCard) {
    val c = Kelo.colors
    val locale = textLocale()
    val zone = ZoneId.systemDefault()
    CardBox {
        card.legs.forEachIndexed { i, leg ->
            if (i > 0) Spacer(Modifier.height(10.dp))
            TripLegView(leg, zone, locale)
        }
        if (card.note.isNotBlank()) {
            ApprovalValueText(card.note, style = MaterialTheme.typography.bodySmall, color = c.muted)
        }
    }
}

@Composable
private fun TripLegView(leg: TripLeg, zone: ZoneId, locale: Locale) {
    val c = Kelo.colors
    val device = zone.id
    val heading = leg.name.ifBlank { leg.label }

    Text(string(TripCardRules.kindRes(leg.kind)), style = MaterialTheme.typography.labelSmall, color = c.muted)
    if (leg.flight.isNotBlank()) {
        ApprovalValueText(leg.flight, style = MaterialTheme.typography.bodyMedium, fontWeight = FontWeight.Bold, color = c.ink)
    }
    if (heading.isNotBlank()) {
        ApprovalValueText(heading, style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold, color = c.ink)
    }

    if (leg.from.isNotBlank() || leg.fromCode.isNotBlank() || leg.to.isNotBlank() || leg.toCode.isNotBlank()) {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.Top) {
            Endpoint(leg.fromCode, leg.from, Modifier.weight(1f))
            Text("→", style = MaterialTheme.typography.bodyMedium, color = c.muted)
            Endpoint(leg.toCode, leg.to, Modifier.weight(1f))
        }
    }

    val departText = TripCardRules.localTime(leg.departLocal, leg.dateOnly, locale)
    val departLine = listOf(departText, TripCardRules.zoneLabel(leg.departZone, leg.departZoneLabel, device))
        .filter { it.isNotBlank() }.joinToString(" ")
    if (departLine.isNotBlank()) {
        ApprovalValueText(departLine, style = MaterialTheme.typography.bodyMedium, color = c.ink)
        if (!leg.dateOnly && TripCardRules.zoneUnknown(leg.departZone)) {
            Text(string(Res.string.trip_card_zone_unknown), style = MaterialTheme.typography.labelSmall, color = c.muted)
        }
    }
    if (leg.arriveLocal.isNotBlank()) {
        val arriveText = TripCardRules.localTime(leg.arriveLocal, leg.dateOnly, locale)
        val mark = TripCardRules.dayMark(leg.dayShift)?.let { plural(Res.plurals.trip_card_next_day, it, it) }.orEmpty()
        val arriveLine = listOf(arriveText, TripCardRules.zoneLabel(leg.arriveZone, leg.arriveZoneLabel, device), mark)
            .filter { it.isNotBlank() }.joinToString(" ")
        ApprovalValueText(arriveLine, style = MaterialTheme.typography.bodyMedium, color = c.ink)
        if (!leg.dateOnly && TripCardRules.zoneUnknown(leg.arriveZone)) {
            Text(string(Res.string.trip_card_zone_unknown), style = MaterialTheme.typography.labelSmall, color = c.muted)
        }
    }

    TripCardRules.duration(leg.durationMin)?.let { (h, m) ->
        Text(string(Res.string.trip_card_duration, h, m), style = MaterialTheme.typography.bodySmall, color = c.muted)
    }
    if (leg.reference.isNotBlank()) {
        ApprovalValueText(string(Res.string.trip_card_reference, leg.reference), style = MaterialTheme.typography.labelSmall, color = c.muted)
    }

    if (leg.cancelled) {
        Text(string(Res.string.trip_card_status_cancelled), style = MaterialTheme.typography.bodyMedium, fontWeight = FontWeight.Bold, color = c.ink)
    } else {
        leg.status?.let { StatusLines(it, leg.departLocal, locale, zone) }
    }

    if (leg.unconfirmed) {
        Text(string(Res.string.trip_card_unconfirmed), style = MaterialTheme.typography.labelSmall, color = c.muted)
    }

    leg.fromMail?.takeIf { it.sender.isNotBlank() }?.let { mail ->
        val date = TripCardRules.dateStamp(mail.mailAt, zone, locale)
        ApprovalValueText(string(Res.string.trip_card_from_mail, mail.sender, date), style = MaterialTheme.typography.labelSmall, color = c.muted)
    }
}

/** A route end: the code on one line (it never breaks), the mail's own words under it. */
@Composable
private fun Endpoint(code: String, words: String, modifier: Modifier) {
    val c = Kelo.colors
    Column(modifier) {
        if (code.isNotBlank()) {
            ApprovalValueText(code, style = MaterialTheme.typography.bodyMedium, fontWeight = FontWeight.Bold, color = c.ink)
        }
        if (words.isNotBlank()) {
            ApprovalValueText(words, style = MaterialTheme.typography.bodySmall, color = c.muted)
        }
    }
}

/** The status word, gate, terminal and time of a flight, then the line that says when and where it was checked. */
@Composable
private fun StatusLines(st: TripStatus, departLocal: String, locale: Locale, zone: ZoneId) {
    val c = Kelo.colors
    TripCardRules.statusRes(st.code)?.let { res ->
        Text(string(res), style = MaterialTheme.typography.bodyMedium, fontWeight = FontWeight.Bold, color = c.ink)
    }
    if (st.gate.isNotBlank()) {
        ApprovalValueText(string(Res.string.trip_card_gate, st.gate), style = MaterialTheme.typography.bodySmall, color = c.ink)
    }
    if (st.terminal.isNotBlank()) {
        ApprovalValueText(string(Res.string.trip_card_terminal, st.terminal), style = MaterialTheme.typography.bodySmall, color = c.ink)
    }
    val time = TripCardRules.statusTime(st.time, departLocal, locale)
    if (time.isNotBlank()) {
        when (st.timeKind) {
            "actual" -> Text(string(Res.string.trip_card_departed_at, time), style = MaterialTheme.typography.bodySmall, color = c.ink)
            "expected" -> Text(string(Res.string.trip_card_expected, time), style = MaterialTheme.typography.bodySmall, color = c.ink)
        }
    }
    val checked = TripCardRules.stamp(st.checkedAt, zone, locale)
    if (checked.isNotBlank()) {
        val line = if (st.host.isNotBlank()) string(Res.string.trip_card_checked_page, st.host, checked)
        else string(Res.string.trip_card_checked, checked)
        ApprovalValueText(line, style = MaterialTheme.typography.labelSmall, color = c.muted)
    }
}
