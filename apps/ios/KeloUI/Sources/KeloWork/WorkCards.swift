import SwiftUI
import KeloCore
import KeloShared

// The timeline's cards (Android work/WorkParts.kt): running work, questions waiting, the agenda and finished work.

// ---- 지금 하는 일

/// What the user allowed for a running task as a whole: the site, the step, how many are used; one tap stops it (Android
/// work/WorkParts.kt TaskGrantCard).
struct TaskGrantCard: View {
    let grant: TaskPermission
    let onRevoke: () -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        EntryBox {
            HStack(spacing: 8) {
                KeloIconView(.shield, size: 18, tint: c.accent)
                Text(L(R.string.work_grant_title)).font(KeloFont.small).foregroundStyle(c.muted)
                    .fixedSize(horizontal: false, vertical: true).frame(maxWidth: .infinity, alignment: .leading)
            }
            ApprovalValueText(L(R.string.work_grant_line, grant.site, grant.action, grant.used, grant.maxCount)).font(KeloFont.body).foregroundStyle(c.ink)
                .fixedSize(horizontal: false, vertical: true)
            CardAction(L(R.string.work_grant_revoke), icon: .close, danger: true, action: onRevoke)
        }
        .accessibilityIdentifier("kelo.grant")
    }
}

// ---- 답이 필요해요

/// An approval waiting: a payment that needs this phone's card says so on top; one asked while running alone says that.
struct ApprovalAsk: View {
    let model: WorkModel
    let approval: PendingApproval
    let deliver: Bool
    let onOpenChat: () -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            if deliver { StatusChip(L(R.string.work_ask_card), c.warn) } else if approval.unattended { StatusChip(L(R.string.work_ask_unattended), c.warn) }
            if approval.isHumanCheck {
                KeloCard {
                    HumanCheckBody(model: model, a: approval, working: model.answering.contains(approval.id), onDone: {
                        Haptics.success()
                        model.answer(approval, approve: true)
                    })
                }
            } else {
                PendingApprovalCard(model: model, a: approval, working: model.answering.contains(approval.id), onOpenChat: onOpenChat)
            }
        }
    }
}

/// A site's check whether a person is there, handed to the user (Android agent/ApprovalParts.kt HumanCheckBody). "Solve it" opens
/// that tab live and takes it over (the server ends the question by itself once the check is gone); "Skip this site" answers no.
/// A sign-in approved on the phone (`isApproveStep`): "I approved it" first (`onDone`: done, go on), the live view second.
struct HumanCheckBody: View {
    let model: WorkModel
    let a: PendingApproval
    let working: Bool
    let onDone: () -> Void
    @Environment(AppModel.self) private var app
    @Environment(\.kelo) private var c

    var body: some View {
        if a.isDevice { deviceBody } else { personBody }
    }

    /// The phone's screen handed to the owner: the server's own question and reason, "Open the phone screen" and "Done" (no skip).
    private var deviceBody: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 8) {
                KeloIconView(.user, size: 22, tint: c.accent)
                ApprovalValueText(a.event.ask.isEmpty ? L(R.string.handover_device_open) : a.event.ask).font(KeloFont.titleMedium).foregroundStyle(c.ink)
                    .fixedSize(horizontal: false, vertical: true).frame(maxWidth: .infinity, alignment: .leading)
            }
            if let detail = a.event.detail, !detail.isEmpty {
                ApprovalValueText(detail).font(KeloFont.body).foregroundStyle(c.muted).fixedSize(horizontal: false, vertical: true)
            }
            if a.askedAt > 0 { Text(L(R.string.agent_perm_asked, WorkText.rel(a.askedAt))).font(KeloFont.label).foregroundStyle(c.muted) }
            PrimaryButton(L(R.string.handover_device_open), enabled: !working) { Haptics.tick(); app.router.openLive(a.tab, takeControl: true) }
            SecondaryButton(L(R.string.live_done), enabled: !working, fill: true, action: onDone)
        }
    }

    @ViewBuilder private var personBody: some View {
        let site = a.site.isEmpty ? L(R.string.handover_this_site) : a.site
        // a sign-in's second step (approve on the phone, or a code) is not a person check: its own words, the server's step first
        let verify = a.isVerification
        let approveStep = a.event.check?.isApproveStep == true
        let step = a.event.check?.name ?? ""
        VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top, spacing: 8) {
                KeloIconView(verify ? .shield : .user, size: 22, tint: c.accent)
                ApprovalValueText(L(verify ? R.string.handover_verify_title : R.string.handover_title, site)).font(KeloFont.titleMedium).foregroundStyle(c.ink)
                    .fixedSize(horizontal: false, vertical: true).frame(maxWidth: .infinity, alignment: .leading)
            }
            if verify && !step.isEmpty {
                ApprovalValueText(step).font(KeloFont.body).foregroundStyle(c.ink).fixedSize(horizontal: false, vertical: true)
            }
            Text(L(approveStep ? R.string.handover_verify_approve_body : (verify ? R.string.handover_verify_body : R.string.handover_body))).font(KeloFont.body).foregroundStyle(c.muted)
                .fixedSize(horizontal: false, vertical: true)
            if a.askedAt > 0 { Text(L(R.string.agent_perm_asked, WorkText.rel(a.askedAt))).font(KeloFont.label).foregroundStyle(c.muted) }
            if approveStep {
                PrimaryButton(L(R.string.handover_verify_approved), enabled: !working, action: onDone)
                SecondaryButton(L(R.string.handover_verify_open), enabled: !working, fill: true) { Haptics.tick(); app.router.openLive(a.tab, takeControl: true) }
            } else {
                PrimaryButton(L(verify ? R.string.handover_verify_open : R.string.handover_solve), enabled: !working) { Haptics.tick(); app.router.openLive(a.tab, takeControl: true) }
            }
            SecondaryButton(L(R.string.handover_skip), enabled: !working, fill: true) { Haptics.warning(); model.answer(a, approve: false) }
        }
    }
}

/// One approval waiting for an answer (Android agent/ApprovalParts.kt PendingCard). A payment that needs a card kept only on this
/// phone is allowed from the chat, where the card is sent after the owner's check.
struct PendingApprovalCard: View {
    let model: WorkModel
    let a: PendingApproval
    let working: Bool
    let onOpenChat: () -> Void
    @Environment(\.kelo) private var c
    @State private var rememberSite = false

    var body: some View {
        KeloCard {
            if a.event.urgent && a.event.grant?.urgent != true { UrgentLine(missed: a.event.missed) }
            if let grant = a.event.grant {
                // the setup card of a "when X happens, do Y" task, the same as in the chat
                TaskGrantApproval(grant: grant, open: !working) { ok in
                    if ok { Haptics.success() } else { Haptics.warning() }
                    model.answer(a, approve: ok)
                }
            } else if let p = a.event.payment {
                payment(p)
            } else {
                HStack(alignment: .top, spacing: 8) {
                    KeloIconView(.shield, size: 22, tint: c.accent)
                    ApprovalValueText(a.event.question ?? WorkText.approvalAsk(a.event.label.isEmpty ? a.event.name : a.event.label)).font(KeloFont.titleMedium).foregroundStyle(c.ink)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if !a.site.isEmpty && a.event.lines.isEmpty { ApprovalValueText(a.site).font(KeloFont.small).foregroundStyle(c.muted) }
                if let pre = a.event.preapproval { PreapprovalFacts(pre) } else if let e = a.event.editable {
                    ApprovalFactsView(lines: ApprovalEditRules.withoutMessage(a.event.lines, e), detail: nil)
                    EditableMessageBlock(approvalId: a.id, editable: e, enabled: !working)
                } else { ApprovalFactsView(lines: a.event.lines, detail: a.event.detail) }
                if let mail = a.event.mail { MailPreviewBlock(approvalId: a.id, design: mail) }
                if !a.event.forgetPlan.isEmpty { ForgetPlanList(planId: a.event.forgetPlan) }
                if !a.event.items.isEmpty { ApprovalItems(items: a.event.items) }
                if a.askedAt > 0 { Text(L(R.string.agent_perm_asked, WorkText.rel(a.askedAt))).font(KeloFont.label).foregroundStyle(c.muted) }
                if a.canRemember && !a.site.isEmpty && a.event.payment == nil {
                    RememberSiteCheck(site: a.site, checked: rememberSite, enabled: !working) { rememberSite = $0 }
                }
                if a.event.signable { ApprovalKeyLine() }   // a paying click or tap signed here: this phone's key could not be registered
                if RecipientRules.canAlways(a.event.offers) {
                    RecipientChoices(offers: a.event.offers, enabled: !working) { answer in
                        if answer.approve { Haptics.success() } else { Haptics.warning() }
                        model.answer(a, approve: answer.approve, rememberRecipient: answer == .always)
                    }
                } else {
                    answerButtons(allow: { Haptics.success(); model.answer(a, approve: true, remember: rememberSite) })
                }
                if a.canRememberSchedule {
                    LinkButton(L(R.string.approval_keep_for_schedule)) { Haptics.success(); model.answer(a, approve: true, rememberSchedule: true) }
                }
            }
        }
    }

    @ViewBuilder private func payment(_ p: PaymentInfo) -> some View {
        HStack(alignment: .top, spacing: 8) {
            KeloIconView(.card, size: 22, tint: c.accent)
            Text(L(R.string.chat_purchase_question)).font(KeloFont.titleMedium).foregroundStyle(c.ink).fixedSize(horizontal: false, vertical: true)
        }
        // the order as one card: site, items or summary, where it goes, the card, the coupon, the total
        OrderDetails(payment: p, card: a.event.card)
        if let card = a.event.card {
            if card.autoPay && !card.reasonText.isEmpty { ApprovalValueText(L(R.string.chat_purchase_not_auto, card.reasonText)).font(KeloFont.small).foregroundStyle(c.muted) }
            if card.needsCard { MutedText(L(R.string.chat_purchase_needs_card), small: true) }
        }
        let needsCard = a.event.card?.needsCard == true
        if a.event.signable { ApprovalKeyLine() }
        answerButtons(allow: {
            if needsCard { onOpenChat() } else { Haptics.success(); model.answer(a, approve: true) }
        })
        if needsCard { MutedText(L(R.string.work_ask_card_in_chat), small: true) }
    }

    private func answerButtons(allow: @escaping () -> Void) -> some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: 10) {
                SecondaryButton(L(R.string.chat_approval_deny), enabled: !working, fill: true) { Haptics.warning(); model.answer(a, approve: false) }
                PrimaryButton(L(R.string.chat_approval_allow), enabled: !working, action: allow)
            }
            VStack(spacing: 8) {
                PrimaryButton(L(R.string.chat_approval_allow), enabled: !working, action: allow)
                SecondaryButton(L(R.string.chat_approval_deny), enabled: !working, fill: true) { Haptics.warning(); model.answer(a, approve: false) }
            }
        }
    }
}

/// What an approval will do, line by line (Android chat ApprovalFacts).
struct ApprovalFactsView: View {
    let lines: [ApprovalLine]
    let detail: String?
    @Environment(\.kelo) private var c

    var body: some View {
        if !lines.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                ForEach(Array(lines.enumerated()), id: \.offset) { _, l in
                    if l.block {
                        // the whole text (a schedule's task): the label above, every word below, in the card
                        VStack(alignment: .leading, spacing: 2) {
                            if !l.label.isEmpty { ApprovalValueText(l.label).font(KeloFont.small).foregroundStyle(c.muted) }
                            ApprovalValueText(l.value).font(KeloFont.body).foregroundStyle(c.ink)
                        }
                    } else {
                        FactRow(label: l.label, value: l.value)
                    }
                }
            }
            .padding(.horizontal, 12).padding(.vertical, 8)
            .background(RoundedRectangle(cornerRadius: 10).fill(c.bubble))
        } else if let d = detail, !d.isEmpty {
            ApprovalValueText(d).font(KeloFont.body).foregroundStyle(c.ink).fixedSize(horizontal: false, vertical: true)
        }
    }
}

/// A job stopped for the user: why, and how to let it go on.
struct JobAsk: View {
    let model: WorkModel
    let worker: Worker
    let onOpen: () -> Void
    let onOpenLive: (String) -> Void
    @State private var answering = false
    @Environment(\.kelo) private var c

    var body: some View {
        let w = worker
        EntryBox(action: onOpen) {
            HStack(alignment: .top, spacing: 8) {
                ApprovalValueText(w.title.isEmpty ? L(R.string.agent_task_untitled) : w.title).font(.system(.callout, weight: .semibold)).foregroundStyle(c.ink)
                    .frame(maxWidth: .infinity, alignment: .leading)
                StatusChip(WorkText.jobStatus(w.status, wakeAt: w.wakeAt), c.job(w.status))
            }
            ApprovalValueText(WorkText.waiting(w)).font(KeloFont.body).foregroundStyle(c.ink).fixedSize(horizontal: false, vertical: true)
            if let r = w.reason, !r.isEmpty { ApprovalValueText(r).font(KeloFont.small).foregroundStyle(c.muted) }
            FlowLayout(spacing: 0, lineSpacing: 0) {
                CardAction(L(R.string.work_job_resume), icon: .retry) { model.resumeWorker(w.id) }
                CardAction(L(R.string.work_job_answer), icon: .chat) { answering = true }
                if w.waitingFor == "control", let tab = Timeline.tabFor(w) { CardAction(L(R.string.work_live_view), icon: .eye) { onOpenLive(tab) } }
            }
        }
        .keloSheet(isPresented: $answering, detents: [.medium, .large]) {
            MessageSheet(onSend: { model.messageWorker(w.id, text: $0) }, onClose: { answering = false })
        }
    }
}

/// A follow-up on hold: what it was about, since when, and its buttons (다시 시작 and the rest).
struct HoldAsk: View {
    let model: WorkModel
    let followup: Followup
    let busy: Bool
    let onOpenChat: () -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        let f = followup
        EntryBox {
            HStack(alignment: .top, spacing: 8) {
                ApprovalValueText(f.title.isEmpty ? L(R.string.agent_task_untitled) : f.title).font(.system(.callout, weight: .semibold)).foregroundStyle(c.ink)
                    .frame(maxWidth: .infinity, alignment: .leading)
                if f.onHold { StatusChip(L(R.string.followup_on_hold), c.muted) }
            }
            ApprovalValueText(WorkText.followupKind(f.kind)).font(KeloFont.body).foregroundStyle(c.ink).fixedSize(horizontal: false, vertical: true)
            if f.onHold && f.createdAt > 0 {
                Text(L(R.string.followup_hold_since, WorkText.rel(f.createdAt))).font(KeloFont.small).foregroundStyle(c.muted)
            }
            FollowupButtonsView(buttons: FollowupRules.holdButtons(f).map(\.step), busy: busy) { step in
                if case .openLogin = step { onOpenChat() } else { model.runFollowup(f, step) }
            }
            .padding(.top, 2).padding(.bottom, 10)
        }
    }
}

/// A secure entry waiting for its value, as one short row: what it is ("텔레그램 봇 토큰 입력을 기다려요") and when it was asked. A tap
/// goes to its card in the chat (scrolled to it and marked for a moment); the card is where the value goes in. 그만두기 cancels it.
struct EntryAsk: View {
    let request: SecretRequest
    let onOpen: (() -> Void)?
    let onCancel: () -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        let r = request
        EntryBox(action: onOpen) {
            ApprovalValueText(WorkText.entry(r)).font(.system(.callout, weight: .semibold)).foregroundStyle(c.ink)
                .fixedSize(horizontal: false, vertical: true).frame(maxWidth: .infinity, alignment: .leading)
            HStack(spacing: 8) {
                if r.createdAt > 0 { Text(WorkText.rel(r.createdAt)).font(KeloFont.small).foregroundStyle(c.muted) }
                Spacer(minLength: 4)
                Button(action: onCancel) {
                    Text(L(R.string.work_entry_cancel)).font(KeloFont.small.weight(.medium)).foregroundStyle(c.muted).frame(minHeight: 44).padding(.horizontal, 6)
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("kelo.work.entry.cancel")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("kelo.work.entry.\(r.id)")
    }
}

/// A follow-up's buttons; they wrap rather than squeeze. One filled button at most (the first main step).
struct FollowupButtonsView: View {
    let buttons: [FollowupStep]
    let busy: Bool
    let onPress: (FollowupStep) -> Void
    @Environment(\.kelo) private var c

    static func primary(_ s: FollowupStep) -> Bool {
        switch s {
        case .openLogin, .retry, .resumeWorker: return true
        case .answer(_, let approve): return approve
        default: return false
        }
    }

    var body: some View {
        if busy {
            ProgressView().controlSize(.small).tint(c.muted).padding(.vertical, 6)
        } else if !buttons.isEmpty {
            let main = buttons.firstIndex(where: FollowupButtonsView.primary)
            FlowLayout {
                ForEach(Array(buttons.enumerated()), id: \.offset) { i, step in
                    Button { onPress(step) } label: {
                        Text(WorkText.followupAction(step)).font(KeloFont.button).multilineTextAlignment(.center)
                            .foregroundStyle(i == main ? c.onAccent : c.ink)
                            .padding(.horizontal, 14).padding(.vertical, 8)
                            .background(Capsule().fill(i == main ? c.accent : c.card))
                            .overlay(Capsule().stroke(i == main ? .clear : c.line, lineWidth: 1))
                    }
                    .buttonStyle(PressShrinkStyle())
                }
            }
        }
    }
}

/// A few words to a job: read before its next step, or it goes on with them.
struct MessageSheet: View {
    let onSend: (String) -> Void
    let onClose: () -> Void
    @State private var text = ""

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 10) {
                SheetHeader(L(R.string.work_job_answer), onClose: onClose)
                MutedText(L(R.string.work_job_answer_hint), small: true)
                KeloTextField(L(R.string.work_job_answer_placeholder), text: $text, axis: .vertical)
                PrimaryButton(L(R.string.work_job_answer_send), enabled: !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty) {
                    onSend(text); onClose()
                }
            }
            .padding(.horizontal, 20).padding(.bottom, 28)
        }
    }
}

// ---- 다가오는 일

