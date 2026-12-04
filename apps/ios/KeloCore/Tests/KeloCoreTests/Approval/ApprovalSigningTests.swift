import Testing
import Foundation
import CryptoKit
@testable import KeloCore

/// The vectors of docs/security/approval-sign-vectors.json (test key only): the message bytes, three signatures that verify, two that do not.
private let pub = "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEdGbVG+hSOxAy5lIiPnDCkO8UdPWowk9uk9KPWuMsvzxk0EtJPjUSU0Bh2WPJXsL8zIIBKXwwTvSbr0aMuleDCQ=="

private func signHex(_ s: String) -> Data {
    var d = Data(); var i = s.startIndex
    while i < s.endIndex { let j = s.index(i, offsetBy: 2); d.append(UInt8(s[i..<j], radix: 16)!); i = j }
    return d
}

@Suite struct ApprovalSigningTests {
    @Test func messageBytesMatchTheVectors() {
        #expect(ApprovalSignRules.message(approvalId: "3f9c0a1e5b7d42c8a6e1f0b9d2c4a7e3", approve: true, issuedAt: 1789000000)
            == signHex("6b656c6f2d617070726f76616c2076310a33663963306131653562376434326338613665316630623964326334613765330a617070726f76650a31373839303030303030"))
        #expect(ApprovalSignRules.message(approvalId: "b1e4d7a20c9f4e6b8d3a5c7e9f1b2d4a", approve: true, issuedAt: 1789000123)
            == signHex("6b656c6f2d617070726f76616c2076310a62316534643761323063396634653662386433613563376539663162326434610a617070726f76650a31373839303030313233"))
        #expect(ApprovalSignRules.message(approvalId: "6a2c8e4f0b1d3c5e7a9b2d4f6e8c0a1b", approve: false, issuedAt: 1789003600)
            == signHex("6b656c6f2d617070726f76616c2076310a36613263386534663062316433633565376139623264346636653863306131620a64656e790a31373839303033363030"))
    }

    @Test func theThreeApprovalsVerifyAndTheTwoBadOnesDoNot() {
        #expect(ApprovalSignRules.verify(publicKey: pub, message: signHex("6b656c6f2d617070726f76616c2076310a33663963306131653562376434326338613665316630623964326334613765330a617070726f76650a31373839303030303030"),
            sig: "MEQCICnnFjavXb4sJpNtfpizVogreaEB3+N3DRDCr5HKRl28AiA5/IZyaq0VTStnIMXpnyOSIqIMRhhxStdT0tujHzY+tA=="))
        #expect(ApprovalSignRules.verify(publicKey: pub, message: signHex("6b656c6f2d617070726f76616c2076310a62316534643761323063396634653662386433613563376539663162326434610a617070726f76650a31373839303030313233"),
            sig: "MEYCIQDr8F+z1Hg8Yd68B0pU76o87gTXUlqJYjNxjWICk66tKgIhALeQH4yAAdoC6cexqIw8yK8DSVmLG4uAB+NxSVU/be9p"))
        #expect(ApprovalSignRules.verify(publicKey: pub, message: signHex("6b656c6f2d617070726f76616c2076310a36613263386534663062316433633565376139623264346636653863306131620a64656e790a31373839303033363030"),
            sig: "MEQCIF/SIp6fyUsJsAFm5cd+eDVqtKd72dzB8k1M3Q2uk+aLAiAmGPrEy8r7XwAduM8Xe7CculVafBQjNky3YLHOKxmzKQ=="))
        // issued_at changed
        #expect(!ApprovalSignRules.verify(publicKey: pub, message: signHex("6b656c6f2d617070726f76616c2076310a33663963306131653562376434326338613665316630623964326334613765330a617070726f76650a31373839303030303031"),
            sig: "MEQCICnnFjavXb4sJpNtfpizVogreaEB3+N3DRDCr5HKRl28AiA5/IZyaq0VTStnIMXpnyOSIqIMRhhxStdT0tujHzY+tA=="))
        // one signature byte flipped
        #expect(!ApprovalSignRules.verify(publicKey: pub, message: signHex("6b656c6f2d617070726f76616c2076310a33663963306131653562376434326338613665316630623964326334613765330a617070726f76650a31373839303030303030"),
            sig: "MEQCICnnFjavXb8sJpNtfpizVogreaEB3+N3DRDCr5HKRl28AiA5/IZyaq0VTStnIMXpnyOSIqIMRhhxStdT0tujHzY+tA=="))
    }

    @Test func paymentRuleMirrorsPythonTruthiness() throws {
        func p(_ s: String) throws -> Bool { ApprovalSignRules.isPayment(try JSON.parse(Data(s.utf8))) }
        #expect(try p(#"{"payment":{"site":"x"}}"#))
        #expect(try p(#"{"name":"confirm_purchase"}"#))
        #expect(try p(#"{"commit":"pay"}"#))
        #expect(try !p(#"{"payment":{}}"#))
        #expect(try !p(#"{"payment":""}"#))
        #expect(try !p(#"{"payment":null,"name":"x"}"#))
        #expect(try !p(#"{"commit":"submit"}"#))
    }

    @Test func aSoftwareKeySignsWhatTheServerVerifiesAndAllowAsksFirst() async {
        let signer = SoftwareApprovalSigner(defaults: UserDefaults(suiteName: "approval-test-1")!)
        let out = await ApprovalSigning.signPaymentAllow(signer, approvalId: "a1", issuedAt: 1789000000, title: "t", subtitle: "s")
        guard case .ready(let sig?, _) = out else { Issue.record("no signature"); return }
        #expect(ApprovalSignRules.verify(publicKey: signer.publicKey()!, message: ApprovalSignRules.message(approvalId: "a1", approve: true, issuedAt: 1789000000), sig: sig))
        // another issued_at does not verify
        #expect(!ApprovalSignRules.verify(publicKey: signer.publicKey()!, message: ApprovalSignRules.message(approvalId: "a1", approve: true, issuedAt: 1789000001), sig: sig))
        // the owner backs out: nothing is signed
        let no = SoftwareApprovalSigner(defaults: UserDefaults(suiteName: "approval-test-1")!, allow: { _ in false })
        #expect(await ApprovalSigning.signPaymentAllow(no, approvalId: "a1", issuedAt: 1, title: "t", subtitle: "s") == .cancelled)
        // no key on this device: sent unsigned
        #expect(await ApprovalSigning.signPaymentAllow(NoApprovalSigner(), approvalId: "a1", issuedAt: 1, title: "t", subtitle: "s") == .ready(nil, sigV: 1))
    }

    @Test func theKeyIsRegisteredOncePerServer() async {
        func api(_ t: FakeTransport) -> KeloApi { KeloApi(baseUrl: "https://k.example", token: "tok", transport: t, acceptLanguage: { "" }) }
        let defaults = UserDefaults(suiteName: "approval-test-2")!
        defaults.removePersistentDomain(forName: "approval-test-2")
        let signer = SoftwareApprovalSigner(defaults: defaults)
        let t = FakeTransport(.ok(200, #"{"ok":true}"#), .ok(200, #"{"ok":true}"#))
        await ApprovalKeyRegistrar.refresh(signer, api: api(t))
        await ApprovalKeyRegistrar.refresh(signer, api: api(t))
        #expect(t.requests.value.count == 1)
        #expect(t.last.url?.path == "/api/devices/approval-key")
        #expect(t.lastBody.contains("ES256") && t.lastBody.contains(signer.publicKey()!))
        // 404 (an older server): not remembered, asked again
        let d3 = UserDefaults(suiteName: "approval-test-3")!
        d3.removePersistentDomain(forName: "approval-test-3")
        let s2 = SoftwareApprovalSigner(defaults: d3)
        let old = FakeTransport(.ok(404, #"{"detail":"no"}"#), .ok(404, #"{"detail":"no"}"#))
        await ApprovalKeyRegistrar.refresh(s2, api: api(old))
        await ApprovalKeyRegistrar.refresh(s2, api: api(old))
        #expect(old.requests.value.count == 2)
    }

    @Test func aSignatureRefusalIsRecognisedAndCarriesTheServersMessage() {
        let e = ApiError(status: 403, detail: "x", detailJson: ["code": .string("signature_required"), "message": .string("Approve on your phone")], code: "signature_required")
        #expect(ApprovalSigning.isSignature(e))
        #expect(ApprovalSigning.serverMessage(e) == "Approve on your phone")
        #expect(!ApprovalSigning.isSignature(ApiError(status: 403, detail: "x", code: "other")))
    }

    @Test func theEventCarriesIssuedAtAndSignable() throws {
        let ev = TurnEvent.parse(try JSON.parse(Data(#"{"type":"approval_request","approval_id":"a1","name":"confirm_purchase","issued_at":1789000000,"payment":{"site":"s"}}"#.utf8)))
        guard case .approvalRequest(let a) = ev else { Issue.record("not an approval"); return }
        #expect(a.issuedAt == 1789000000 && a.signable)
        let plain = TurnEvent.parse(try JSON.parse(Data(#"{"type":"approval_request","approval_id":"a2","name":"send_mail"}"#.utf8)))
        guard case .approvalRequest(let b) = plain else { Issue.record("not an approval"); return }
        #expect(!b.signable)
    }

    // ---- v2: the signature also covers the card hash (the vectors file is read from the source tree) --------------------------------

    private func vectors() throws -> JSON {
        var dir = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
        for _ in 0..<10 {
            let f = dir.appendingPathComponent("docs/security/approval-sign-vectors.json")
            if FileManager.default.fileExists(atPath: f.path) { return try JSON.parse(try Data(contentsOf: f)) }
            dir = dir.deletingLastPathComponent()
        }
        throw VectorsMissing()
    }
    private struct VectorsMissing: Error {}

    @Test func cardBytesAndHashMatchTheSharedVectors() throws {
        let cards = try vectors()["card_hashes"]?.arrayValue ?? []
        #expect(cards.count >= 3)
        for c in cards {
            let name = c["name"]?.stringValue ?? "?"
            let card = try #require(c["card"])
            #expect(ApprovalSignRules.cardBytes(card) == signHex(c["input_hex"]?.stringValue ?? ""), Comment(rawValue: name))
            #expect(ApprovalSignRules.cardHash(card) == c["card_hash"]?.stringValue, Comment(rawValue: name))
        }
    }

    @Test func theV2VectorsVerifyAndTheBadOnesDoNot() throws {
        let doc = try vectors()
        let key = try #require(doc["public_key_spki_b64"]?.stringValue)
        let approvals = doc["approvals_v2"]?.arrayValue ?? []
        #expect(approvals.count == 3)
        for a in approvals {
            let msg = ApprovalSignRules.messageV2(approvalId: a["approval_id"]?.stringValue ?? "", approve: a["decision"]?.stringValue == "approve",
                                                   issuedAt: { if case .some(.number(let n)) = a["issued_at"] { return Int64(n) } else { return 0 } }(),
                                                   cardHash: a["card_hash"]?.stringValue ?? "")
            #expect(msg == signHex(a["message_hex"]?.stringValue ?? ""))
            #expect(ApprovalSignRules.verify(publicKey: key, message: msg, sig: a["sig_b64"]?.stringValue ?? ""))
        }
        let bad = doc["bad_v2"]?.arrayValue ?? []
        #expect(bad.count >= 3)
        for b in bad {
            #expect(!ApprovalSignRules.verify(publicKey: key, message: signHex(b["message_hex"]?.stringValue ?? ""), sig: b["sig_b64"]?.stringValue ?? ""))
        }
    }

    @Test func theV2MessageIsExactlyTheDocumentedBytes() {
        #expect(ApprovalSignRules.messageV2(approvalId: "abc", approve: true, issuedAt: 1700000000, cardHash: String(repeating: "00", count: 32))
            == Data(("kelo-approval v2\nabc\napprove\n1700000000\n" + String(repeating: "00", count: 32)).utf8))
    }

    @Test func cardTextFollowsTheSharedRules() throws {
        func t(_ raw: String) throws -> String { ApprovalSignRules.cardText(try JSON.parse(raw)) }
        #expect(try t(#""x""#) == "x"); #expect(try t("true") == ""); #expect(try t("null") == ""); #expect(try t("2") == "2")
        #expect(try t("2.0") == "2"); #expect(try t("2e0") == "2"); #expect(try t("-0.0") == "0"); #expect(try t("1.5") == "")
        #expect(try t("9007199254740992") == ""); #expect(try t("{}") == ""); #expect(ApprovalSignRules.cardText(nil) == "")
    }

    @Test func aCardOffersV2OnlyWhenItSaysSoAndKeepsItsHash() throws {
        let card = #"{"type":"approval_request","approval_id":"a1","name":"confirm_purchase","issued_at":1789000000,"sig_v":2,"payment":{"site":"s","amount_text":"1,000"}}"#
        guard case .approvalRequest(let v2) = TurnEvent.parse(try JSON.parse(card)) else { Issue.record("not an approval"); return }
        let expected = ApprovalSignRules.cardHash(try JSON.parse(card))
        #expect(v2.sigV == 2 && v2.cardHash == expected && v2.cardHash.count == 64)
        let old = card.replacingOccurrences(of: #""sig_v":2,"#, with: "")
        guard case .approvalRequest(let v1) = TurnEvent.parse(try JSON.parse(old)) else { Issue.record("not an approval"); return }
        #expect(v1.sigV == 1 && v1.cardHash.isEmpty)
    }

    @Test func aSoftwareKeySignsTheV2MessageWhenTheCardOffersIt() async {
        let signer = SoftwareApprovalSigner(defaults: UserDefaults(suiteName: "approval-test-v2")!)
        let hash = String(repeating: "ab", count: 32)
        let out = await ApprovalSigning.signPaymentAllow(signer, approvalId: "a1", issuedAt: 5, sigV: 2, cardHash: hash, title: "t", subtitle: "s")
        guard case .ready(let sig?, let v) = out else { Issue.record("no signature"); return }
        #expect(v == 2)
        #expect(ApprovalSignRules.verify(publicKey: signer.publicKey()!, message: ApprovalSignRules.messageV2(approvalId: "a1", approve: true, issuedAt: 5, cardHash: hash), sig: sig))
        #expect(!ApprovalSignRules.verify(publicKey: signer.publicKey()!, message: ApprovalSignRules.message(approvalId: "a1", approve: true, issuedAt: 5), sig: sig))
        // no hash: v1, and the version says so
        guard case .ready(let sig1?, let v1) = await ApprovalSigning.signPaymentAllow(signer, approvalId: "a1", issuedAt: 5, sigV: 2, cardHash: "", title: "t", subtitle: "s")
        else { Issue.record("no signature"); return }
        #expect(v1 == 1 && ApprovalSignRules.verify(publicKey: signer.publicKey()!, message: ApprovalSignRules.message(approvalId: "a1", approve: true, issuedAt: 5), sig: sig1))
    }

    @Test func theAnswerBodyNamesSigVOnlyForAV2Signature() async throws {
        func api(_ t: FakeTransport) -> KeloApi { KeloApi(baseUrl: "https://k.example", token: "tok", transport: t, acceptLanguage: { "" }) }
        let t = FakeTransport(.ok(200, #"{"ok":true}"#), .ok(200, #"{"ok":true}"#))
        _ = try await api(t).answerApproval("a1", approve: true, sig: "c2ln", sigV: 2)
        _ = try await api(t).answerApproval("a2", approve: true, sig: "c2ln", sigV: 1)
        let bodies = t.requests.value.map { String(decoding: $0.httpBody ?? Data(), as: UTF8.self) }
        #expect(bodies[0].contains(#""sig_v":2"#) && !bodies[1].contains("sig_v"))
    }

    // ---- a failed registration is kept as a state (not swallowed) ----------------------------------------------------------------

    @Test func classifyTellsTheCasesApart() {
        func e(_ status: Int, _ code: String? = nil) -> ApiError { ApiError(status: status, detail: "x", code: code) }
        #expect(ApprovalKeyRegistrar.classify(e(404)) == .serverTooOld)
        #expect(ApprovalKeyRegistrar.classify(e(403, "signature_required")) == .pairAgain)
        #expect(ApprovalKeyRegistrar.classify(e(403, "bad_signature")) == .pairAgain)
        #expect(ApprovalKeyRegistrar.classify(e(403, "no_device")) == .refused)
        #expect(ApprovalKeyRegistrar.classify(e(422)) == .refused)
        for passing in [ApiError.noResponse, 500, 503, 408, 429, 401, 426] { #expect(ApprovalKeyRegistrar.classify(e(passing)) == nil, Comment(rawValue: "\(passing)")) }
    }

    @Test func refreshSaysWhatCameOfTheRegistration() async {
        func api(_ t: FakeTransport) -> KeloApi { KeloApi(baseUrl: "https://k.example", token: "tok", transport: t, acceptLanguage: { "" }) }
        let d = UserDefaults(suiteName: "approval-test-keyreg")!
        d.removePersistentDomain(forName: "approval-test-keyreg")
        let signer = SoftwareApprovalSigner(defaults: d)
        let refused = FakeTransport(.ok(403, #"{"detail":{"code":"signature_required","message":"x"}}"#))
        #expect(await ApprovalKeyRegistrar.refresh(signer, api: api(refused)) == .pairAgain)
        #expect(!signer.registered(serverUrl: "https://k.example", publicKey: signer.publicKey()!))     // not marked
        #expect(await ApprovalKeyRegistrar.refresh(signer, api: api(FakeTransport(.fail(URLError(.notConnectedToInternet))))) == nil)   // passing
        #expect(await ApprovalKeyRegistrar.refresh(signer, api: api(FakeTransport(.ok(200, #"{"ok":true}"#)))) == .registered)
        let quiet = FakeTransport()
        #expect(await ApprovalKeyRegistrar.refresh(signer, api: api(quiet)) == .registered)               // already registered: no call
        #expect(quiet.requests.value.isEmpty)
        #expect(await ApprovalKeyRegistrar.refresh(NoApprovalSigner(), api: api(quiet)) == nil)
    }

    @Test func a403AfterAnUnansweredTryIsPairAgainToo() async {
        func api(_ t: FakeTransport) -> KeloApi { KeloApi(baseUrl: "https://k.example", token: "tok", transport: t, acceptLanguage: { "" }) }
        let d = UserDefaults(suiteName: "approval-test-attempted")!
        d.removePersistentDomain(forName: "approval-test-attempted")
        let signer = SoftwareApprovalSigner(defaults: d)
        #expect(await ApprovalKeyRegistrar.refresh(signer, api: api(FakeTransport(.ok(503, "{}")))) == nil)
        let refused = FakeTransport(.ok(403, #"{"detail":{"code":"signature_required","message":"x"}}"#))
        #expect(await ApprovalKeyRegistrar.refresh(signer, api: api(refused)) == .pairAgain)   // the server answers 200 to its own key
    }

    @Test func aFirstEverRefusalIsPairAgainAndADefiniteAnswerIsNotAsked60SecondsLater() async {
        func api(_ t: FakeTransport) -> KeloApi { KeloApi(baseUrl: "https://k2.example", token: "tok", transport: t, acceptLanguage: { "" }) }
        let d = UserDefaults(suiteName: "approval-test-definite")!
        d.removePersistentDomain(forName: "approval-test-definite")
        let signer = SoftwareApprovalSigner(defaults: d)
        let refused = FakeTransport(.ok(403, #"{"detail":{"code":"signature_required","message":"x"}}"#))
        #expect(await ApprovalKeyRegistrar.refresh(signer, api: api(refused)) == .pairAgain)
        #expect(ApprovalKeyRegistrar.isDefinite(.pairAgain) && ApprovalKeyRegistrar.isDefinite(.refused) && !ApprovalKeyRegistrar.isDefinite(.registered))
    }

    // ---- R3: a lone surrogate never reaches the hash on the phone (Foundation refuses the escape, the server refuses the card)

    @Test func aLoneSurrogateEscapeIsNotParsedAsACardAndSoIsNeverSigned() {
        #expect(throws: (any Error).self) { try JSON.parse(#"{"name":"confirm_purchase","payment":{"site":"shop\ud800.example"}}"#) }
        #expect(throws: (any Error).self) { try JSON.parse(#"{"payment":{"site":"shop\udc00"}}"#) }
        #expect((try? JSON.parse(#"{"payment":{"site":"shop\ud83d\ude00"}}"#)) != nil)   // a valid pair (emoji) parses
    }
}
