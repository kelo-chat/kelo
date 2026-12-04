import XCTest

/// The approval and pay cards with LONG values, one screenshot per scroll step from the bottom of the chat upward (KELO_APPROVAL_CARDS=1),
/// against apps/desktop/tools/mock_server.py started with KELO_MOCK_CARDS_LONG=1 and --e2e (mock_parts/cards_long.py: a long site, a
/// long item list, a long amount line, Korean, Arabic with an ALM mark, Hebrew with an RLM mark, a hostile line; a purchase approval and
/// a payment step). Nothing is bought; the mock answers nothing real. Variables as KeloScreensTests (KELO_SERVER, KELO_KEY, KELO_LANG,
/// KELO_TAG, KELO_SHOTS); KELO_CARD_STEPS = number of scroll steps (default 14). Files: `<tag>-cards-NN.png`.
final class KeloApprovalCardsShotsTests: KeloShotCase {
    func testLongCards() throws {
        guard env["KELO_APPROVAL_CARDS"] == "1", env["KELO_SERVER"] != nil, let key = env["KELO_KEY"] else { throw XCTSkip("no approval cards walk asked") }
        launchApp()
        // the chat holds very long values: querying its accessibility tree can take minutes, so after Connect the walk only takes
        // screenshots (XCUIScreen) and drags by coordinates; the pauses are the time the cards get to be laid out
        let withKey = element(w("Connect with access key", "접속 키로 연결하기", "Mit Zugangsschlüssel verbinden"))
        if withKey.waitForExistence(timeout: 10) {
            tap(withKey, "connect with key")
            let field = app.textFields.firstMatch
            field.tap()
            let cur = (field.value as? String) ?? ""
            if !cur.isEmpty && cur != field.placeholderValue { field.typeText(String(repeating: XCUIKeyboardKey.delete.rawValue, count: cur.count)) }
            field.typeText(env["KELO_SERVER"]!)
            let secure = app.secureTextFields.firstMatch
            secure.tap()
            secure.typeText(key)
            let submit = app.buttons.matching(NSPredicate(format: "label == %@", w("Connect", "연결", "Verbinden"))).firstMatch
            if !submit.isHittable { app.swipeUp() }
            submit.tap()
        }
        pause(Double(env["KELO_CARD_WAIT"] ?? "40") ?? 40)
        let steps = Int(env["KELO_CARD_STEPS"] ?? "14") ?? 14
        shot("cards-wait")
        let from = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.25))
        let to = app.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.75))
        for i in 0..<steps {
            shot(String(format: "cards-%02d", i))
            from.press(forDuration: 0.1, thenDragTo: to, withVelocity: 400, thenHoldForDuration: 0.3)
            pause(1)
        }
    }
}
