import Testing
import SwiftUI
import Foundation
import KeloCore
import KeloShared
import KeloTestSupport
@testable import KeloShared
@testable import KeloChat

@Suite struct TripCardTests {
    private let seoul = "Asia/Seoul"

    @Test func anEmptyZoneHasNoLabelAndIsUnknown() {
        #expect(TripCardRules.zoneLabel("", "KST", device: seoul) == "")
        #expect(TripCardRules.zoneUnknown(""))
        #expect(!TripCardRules.zoneUnknown(seoul))
    }

    @Test func theZoneLabelShowsOnlyWhenTheZoneDiffersFromTheDevice() {
        #expect(TripCardRules.zoneLabel(seoul, "KST", device: seoul) == "")
        #expect(TripCardRules.zoneLabel("Asia/Tokyo", "JST", device: seoul) == "JST")
    }

    @Test func noDurationWhenTheServerHasNone() {
        #expect(TripCardRules.duration(nil) == nil)
        #expect(TripCardRules.duration(135)?.hours == 2)
        #expect(TripCardRules.duration(135)?.minutes == 15)
    }

    @Test func theDayMarkComesFromTheDayShift() {
        #expect(TripCardRules.dayMark(0) == nil)
        #expect(TripCardRules.dayMark(1) == 1)
        #expect(TripCardRules.dayMark(2) == 2)
    }

    @Test func eachStatusCodeHasItsOwnWordAndAnUnknownCodeHasNone() {
        let codes = ["scheduled", "delayed", "departed", "landed", "cancelled", "diverted"]
        let keys = codes.compactMap { TripCardRules.statusKey($0) }
        #expect(keys.count == codes.count)
        #expect(Set(keys.map { $0.name }).count == codes.count)
        #expect(TripCardRules.statusKey("") == nil)
        #expect(TripCardRules.statusKey("unknown") == nil)
    }

    @Test func aKindWithoutAWordIsTheGeneralWord() {
        #expect(TripCardRules.kindKey("flight").name == R.string.trip_card_kind_flight.name)
        #expect(TripCardRules.kindKey("trip").name == R.string.trip_card_kind_trip.name)
        #expect(TripCardRules.kindKey("stay").name == R.string.trip_card_kind_stay.name)
        #expect(TripCardRules.kindKey("train").name == R.string.trip_card_kind_train.name)
        #expect(TripCardRules.kindKey("parcel").name == R.string.trip_card_kind_parcel.name)
        #expect(TripCardRules.kindKey("other").name == R.string.trip_card_kind_other.name)
        #expect(TripCardRules.kindKey("").name == R.string.trip_card_kind_other.name)
        #expect(TripCardRules.kindKey("cruise").name == R.string.trip_card_kind_other.name)
    }

    @Test func aDateOnlyLegShowsTheDateOnly() {
        let text = TripCardRules.localTime("2026-11-29", dateOnly: true, Locale(identifier: "de_DE"))
        #expect(text == TripCardRules.localDate("2026-11-29", Locale(identifier: "de_DE")))
        #expect(!text.contains(":"))
    }

    @Test func timesStayAsWrittenAndDatesUseTheLocaleWeekday() {
        // 2026-11-29 is a Sunday
        #expect(TripCardRules.localTime("2026-11-29 23:45", dateOnly: false, Locale(identifier: "en_US")).hasSuffix("23:45"))
        #expect(TripCardRules.localDate("2026-11-29", Locale(identifier: "de_DE")).contains("Sonntag"))
        #expect(TripCardRules.localDate("2026-11-29", Locale(identifier: "ko_KR")).contains("일요일"))
        #expect(TripCardRules.localDate("2026-11-29", Locale(identifier: "ja_JP")).contains("日曜日"))
    }

    @Test func theStatusTimeShowsItsDateOnlyOnAnotherDay() {
        let us = Locale(identifier: "en_US")
        #expect(TripCardRules.statusTime("2026-11-29 08:10", departLocal: "2026-11-29 07:00", us) == "08:10")
        let other = TripCardRules.statusTime("2026-11-30 08:10", departLocal: "2026-11-29 07:00", us)
        #expect(other.hasSuffix("08:10"))
        #expect(other.count > 5)
    }

    @Test func anEpochIsZeroWhenNotKnown() {
        #expect(TripCardRules.stamp(0, Locale(identifier: "ko_KR")) == "")
        #expect(TripCardRules.dateStamp(0, Locale(identifier: "ko_KR")) == "")
        #expect(!TripCardRules.stamp(1800000000, Locale(identifier: "ko_KR")).isEmpty)
    }

    @Test func aStoredLegDecodesWithItsStatusAndMail() throws {
        let json = """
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
        let m = try JSON.decode(ChatMessage.self, from: try JSON.parse(json))
        let card = try #require(m.trip)
        #expect(card.note == "The gate may change.")
        let leg = try #require(card.legs.first)
        #expect(leg.name == "Kelo Air KE893 to Shanghai")
        #expect(leg.fromCode == "ICN")
        #expect(leg.dayShift == 1)
        #expect(leg.durationMin == 155)
        #expect(leg.unconfirmed)
        #expect(leg.status?.code == "delayed")
        #expect(leg.status?.host == "example.com")
        #expect(leg.fromMail?.sender == "Air Example")
        if case .msg(let row) = ChatReducer.item(m) {
            #expect(row.trip == card)
        } else {
            Issue.record("not a message row")
        }
    }

    @Test func aLegWithoutZoneOrDurationDecodesAsUnknown() throws {
        let json = #"{"legs": [{"name": "Hotel", "depart_local": "2026-11-29", "date_only": true, "depart_zone": "", "duration_min": null, "status": null}], "note": ""}"#
        let card = try JSON.decode(TripCard.self, from: try JSON.parse(json))
        let leg = try #require(card.legs.first)
        #expect(leg.dateOnly)
        #expect(leg.departZone.isEmpty)
        #expect(leg.durationMin == nil)
        #expect(leg.status == nil)
    }

    /// A long German name and a long host, at 320 points: the card renders at the width it is given (the lines wrap or truncate inside it).
    @Test @MainActor func aLongNameAndHostRenderInside320Points() {
        let name = "Gemeinsame Reiseplanung Hamburg Frankfurt Flughafen Schiene Verbindung Donnerstag Abendessen"
        let host = "very-long-status-host-name-for-a-flight-tracker.example.co.kr"
        let card = TripCard(legs: [TripLeg(name: name, kind: "trip", departLocal: "2026-11-29 08:00", departZone: "Europe/Berlin",
                                           departZoneLabel: "CET",
                                           status: TripStatus(code: "scheduled", host: host, checkedAt: 1800000000))])
        let r = ImageRenderer(content: TripCardView(card: card).keloTheme().frame(width: 320))
        r.scale = 2
        #expect(r.nsImage != nil)
        #expect(r.nsImage?.size.width == 320)
    }
}
