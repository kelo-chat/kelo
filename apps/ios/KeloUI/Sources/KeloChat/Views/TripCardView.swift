import SwiftUI
import KeloCore
import KeloShared

/// The text rules of the trip card (server trip_card.py; the Android twin is TripCardRules.kt). Pure, so the tests run without a screen.
/// Times stay local as written; epochs (mail date, check time) are shown in the device's zone; dates and weekdays come from the locale.
public enum TripCardRules {
    public static func kindKey(_ kind: String) -> StringKey {
        switch kind {
        case "flight": return R.string.trip_card_kind_flight
        case "trip": return R.string.trip_card_kind_trip
        case "stay": return R.string.trip_card_kind_stay
        case "train": return R.string.trip_card_kind_train
        case "parcel": return R.string.trip_card_kind_parcel
        default: return R.string.trip_card_kind_other
        }
    }

    /// The status word of a code; nil for "" or an unknown code (then no word shows).
    public static func statusKey(_ code: String) -> StringKey? {
        switch code {
        case "scheduled": return R.string.trip_card_status_scheduled
        case "delayed": return R.string.trip_card_status_delayed
        case "departed": return R.string.trip_card_status_departed
        case "landed": return R.string.trip_card_status_landed
        case "cancelled": return R.string.trip_card_status_cancelled
        case "diverted": return R.string.trip_card_status_diverted
        default: return nil
        }
    }

    /// The zone's short name after a time: only when the zone is known and is not the device's zone id.
    public static func zoneLabel(_ zone: String, _ label: String, device: String) -> String {
        zone.isEmpty || zone == device ? "" : label
    }

    /// An empty zone: the time is shown with "time zone not known".
    public static func zoneUnknown(_ zone: String) -> Bool { zone.isEmpty }

    /// The day mark (+N) of an arrival N days after the departure; nil when it is the same day.
    public static func dayMark(_ shift: Int) -> Int? { shift > 0 ? shift : nil }

    /// Hours and minutes of a duration; nil when the server has none.
    public static func duration(_ minutes: Int?) -> (hours: Int, minutes: Int)? {
        guard let m = minutes, m >= 0 else { return nil }
        return (m / 60, m % 60)
    }

    /// "HH:MM" of a local "YYYY-MM-DD HH:MM" as written; "" when there is no time.
    public static func clock(_ local: String) -> String {
        let parts = local.split(separator: " ", maxSplits: 1)
        guard parts.count == 2 else { return "" }
        return String(parts[1].prefix(5))
    }

    /// "YYYY-MM-DD" of a local value.
    public static func dateOf(_ local: String) -> String { String(local.prefix(10)) }

    private static var utc: Calendar {
        var c = Calendar(identifier: .gregorian)
        c.timeZone = TimeZone(identifier: "UTC") ?? .current
        return c
    }

    private static func day(_ iso: String) -> Date? {
        let p = iso.prefix(10).split(separator: "-").compactMap { Int($0) }
        guard p.count == 3 else { return nil }
        return utc.date(from: DateComponents(year: p[0], month: p[1], day: p[2], hour: 12))
    }

    /// The local date in the locale's full form, weekday included; "" when it does not parse.
    public static func localDate(_ iso: String, _ locale: Locale) -> String {
        guard let d = day(iso) else { return "" }
        let f = DateFormatter()
        f.locale = locale
        f.calendar = utc
        f.timeZone = utc.timeZone
        f.dateStyle = .full
        f.timeStyle = .none
        return f.string(from: d)
    }

    /// A local departure or arrival: the date alone for a date-only leg, else the date and the time as written.
    public static func localTime(_ local: String, dateOnly: Bool, _ locale: Locale) -> String {
        if local.isEmpty { return "" }
        let date = localDate(local, locale)
        if dateOnly { return date }
        return [date, clock(local)].filter { !$0.isEmpty }.joined(separator: " ")
    }

    /// The status time: its clock, with its date only when that date is not the leg's own departure day.
    public static func statusTime(_ time: String, departLocal: String, _ locale: Locale) -> String {
        let c = clock(time)
        if c.isEmpty { return "" }
        let d = dateOf(time)
        if d == dateOf(departLocal) { return c }
        var short = ""
        if let date = day(d) {
            let f = DateFormatter()
            f.locale = locale
            f.calendar = utc
            f.timeZone = utc.timeZone
            f.dateStyle = .medium
            f.timeStyle = .none
            short = f.string(from: date)
        }
        return [short, c].filter { !$0.isEmpty }.joined(separator: " ")
    }

    /// An epoch moment (seconds) in the device's zone: date and time in the locale's short form; "" for 0 (not known).
    public static func stamp(_ epochSeconds: Double, _ locale: Locale) -> String {
        guard epochSeconds > 0 else { return "" }
        let f = DateFormatter()
        f.locale = locale
        f.dateStyle = .short
        f.timeStyle = .short
        return f.string(from: Date(timeIntervalSince1970: epochSeconds))
    }

    /// An epoch moment's date in the device's zone, in the locale's medium form; "" for 0 (not known).
    public static func dateStamp(_ epochSeconds: Double, _ locale: Locale) -> String {
        guard epochSeconds > 0 else { return "" }
        let f = DateFormatter()
        f.locale = locale
        f.dateStyle = .medium
        f.timeStyle = .none
        return f.string(from: Date(timeIntervalSince1970: epochSeconds))
    }
}

/// The trip card under an agent message (server trip_card.py, pattern ComparisonCardView): one block per leg, then the note. No buttons.
/// Codes, flights, gates and hosts stay on one line and truncate; the rest wraps between words.
public struct TripCardView: View {
    public let card: TripCard
    @Environment(\.kelo) private var c

    public init(card: TripCard) {
        self.card = card
    }

    public var body: some View {
        CardBox {
            ForEach(Array(card.legs.enumerated()), id: \.offset) { i, leg in
                if i > 0 { Spacer().frame(height: 6) }
                TripLegView(leg: leg)
            }
            if !card.note.isEmpty {
                ApprovalValueText(card.note)
                    .font(KeloFont.small)
                    .foregroundStyle(c.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }
}

private struct TripLegView: View {
    let leg: TripLeg
    @Environment(\.kelo) private var c

    var body: some View {
        let locale = appLocale()
        let device = TimeZone.current.identifier
        let heading = leg.name.isEmpty ? leg.label : leg.name

        VStack(alignment: .leading, spacing: 4) {
            Text(L(TripCardRules.kindKey(leg.kind)))
                .font(KeloFont.label)
                .foregroundStyle(c.muted)
            if !leg.flight.isEmpty {
                ApprovalValueText(leg.flight)
                    .font(KeloFont.body.weight(.bold))
                    .foregroundStyle(c.ink)
            }
            if !heading.isEmpty {
                ApprovalValueText(heading)
                    .font(KeloFont.titleSmall)
                    .foregroundStyle(c.ink)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if !(leg.from.isEmpty && leg.fromCode.isEmpty && leg.to.isEmpty && leg.toCode.isEmpty) {
                HStack(alignment: .top, spacing: 8) {
                    endpoint(leg.fromCode, leg.from)
                    Text("→").font(KeloFont.body).foregroundStyle(c.muted)
                    endpoint(leg.toCode, leg.to)
                }
            }

            let departLine = [
                TripCardRules.localTime(leg.departLocal, dateOnly: leg.dateOnly, locale),
                TripCardRules.zoneLabel(leg.departZone, leg.departZoneLabel, device: device),
            ].filter { !$0.isEmpty }.joined(separator: " ")
            if !departLine.isEmpty {
                ApprovalValueText(departLine).font(KeloFont.body).foregroundStyle(c.ink).fixedSize(horizontal: false, vertical: true)
                if !leg.dateOnly && TripCardRules.zoneUnknown(leg.departZone) {
                    Text(L(R.string.trip_card_zone_unknown)).font(KeloFont.label).foregroundStyle(c.muted)
                }
            }
            if !leg.arriveLocal.isEmpty {
                let mark = TripCardRules.dayMark(leg.dayShift).map { P(R.plurals.trip_card_next_day, $0, $0) } ?? ""
                let arriveLine = [
                    TripCardRules.localTime(leg.arriveLocal, dateOnly: leg.dateOnly, locale),
                    TripCardRules.zoneLabel(leg.arriveZone, leg.arriveZoneLabel, device: device),
                    mark,
                ].filter { !$0.isEmpty }.joined(separator: " ")
                ApprovalValueText(arriveLine).font(KeloFont.body).foregroundStyle(c.ink).fixedSize(horizontal: false, vertical: true)
                if !leg.dateOnly && TripCardRules.zoneUnknown(leg.arriveZone) {
                    Text(L(R.string.trip_card_zone_unknown)).font(KeloFont.label).foregroundStyle(c.muted)
                }
            }

            if let d = TripCardRules.duration(leg.durationMin) {
                Text(L(R.string.trip_card_duration, d.hours, d.minutes)).font(KeloFont.small).foregroundStyle(c.muted)
            }
            if !leg.reference.isEmpty {
                ApprovalValueText(L(R.string.trip_card_reference, leg.reference))
                    .font(KeloFont.label).foregroundStyle(c.muted)
            }

            if leg.cancelled {
                Text(L(R.string.trip_card_status_cancelled)).font(KeloFont.body.weight(.bold)).foregroundStyle(c.ink)
            } else if let st = leg.status {
                statusLines(st, departLocal: leg.departLocal, locale: locale)
            }

            if leg.unconfirmed {
                Text(L(R.string.trip_card_unconfirmed)).font(KeloFont.label).foregroundStyle(c.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }

            if let mail = leg.fromMail, !mail.sender.isEmpty {
                ApprovalValueText(L(R.string.trip_card_from_mail, mail.sender, TripCardRules.dateStamp(mail.mailAt, locale)))
                    .font(KeloFont.label).foregroundStyle(c.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    /// A route end: the code on one line (it never breaks), the mail's own words under it.
    @ViewBuilder
    private func endpoint(_ code: String, _ words: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            if !code.isEmpty {
                ApprovalValueText(code).font(KeloFont.body.weight(.bold)).foregroundStyle(c.ink)
            }
            if !words.isEmpty {
                ApprovalValueText(words).font(KeloFont.small).foregroundStyle(c.muted).fixedSize(horizontal: false, vertical: true)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    /// The status word, gate, terminal and time of a flight, then the line that says when and where it was checked.
    @ViewBuilder
    private func statusLines(_ st: TripStatus, departLocal: String, locale: Locale) -> some View {
        if let key = TripCardRules.statusKey(st.code) {
            Text(L(key)).font(KeloFont.body.weight(.bold)).foregroundStyle(c.ink)
        }
        if !st.gate.isEmpty {
            ApprovalValueText(L(R.string.trip_card_gate, st.gate)).font(KeloFont.small).foregroundStyle(c.ink)
        }
        if !st.terminal.isEmpty {
            ApprovalValueText(L(R.string.trip_card_terminal, st.terminal)).font(KeloFont.small).foregroundStyle(c.ink)
        }
        let time = TripCardRules.statusTime(st.time, departLocal: departLocal, locale)
        if !time.isEmpty {
            if st.timeKind == "actual" {
                Text(L(R.string.trip_card_departed_at, time)).font(KeloFont.small).foregroundStyle(c.ink)
            } else if st.timeKind == "expected" {
                Text(L(R.string.trip_card_expected, time)).font(KeloFont.small).foregroundStyle(c.ink)
            }
        }
        let checked = TripCardRules.stamp(st.checkedAt, locale)
        if !checked.isEmpty {
            let line = st.host.isEmpty
                ? L(R.string.trip_card_checked, checked)
                : L(R.string.trip_card_checked_page, st.host, checked)
            ApprovalValueText(line).font(KeloFont.label).foregroundStyle(c.muted)
        }
    }
}
