// The running-work and list rows of the Work screen (read-only: nothing on them is approved or answered; the cards that are are in WorkCards.swift).
import SwiftUI
import KeloCore
import KeloShared

// The timeline's cards (Android work/WorkParts.kt): running work, questions waiting, the agenda and finished work.

// ---- 지금 하는 일

/// A running task: what it is doing now, the jobs it handed off (nested), and its live browser and Stop.
struct NowTaskCard: View {
    let model: WorkModel
    let node: TaskNode
    let tabs: [BrowserTab]
    let workers: [Worker]
    let onOpen: () -> Void
    let onOpenJob: (String) -> Void
    let onOpenTask: (Int64) -> Void
    let onOpenLive: (String) -> Void
    @State private var confirmStop = false
    @Environment(\.kelo) private var c

    var body: some View {
        let t = node.task
        EntryBox(action: onOpen) {
            HStack(alignment: .top, spacing: 8) {
                Text(t.title.isEmpty ? L(R.string.agent_task_untitled) : t.title).font(.system(.callout, weight: .semibold))
                    .foregroundStyle(c.ink).lineLimit(3).frame(maxWidth: .infinity, alignment: .leading)
                if node.inBackground {
                    StatusChip(L(R.string.work_task_in_background), c.accent)
                } else {
                    StatusChip(WorkText.taskStatus(t.status), c.task(t.status))
                }
            }
            if t.running && (t.liveStatus != nil || t.status == AgentTask.statusRunning) {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.mini).tint(c.accent)
                    Text(t.liveStatus ?? WorkText.taskStatus(t.status)).font(KeloFont.small).foregroundStyle(c.muted).lineLimit(3)
                }
            }
            if let src = WorkText.source(t.source) { Text(src).font(KeloFont.label).foregroundStyle(c.muted) }
            ForEach(node.jobs, id: \.worker.id) { j in
                NestedJob(model: model, worker: j.worker, onOpen: { onOpenJob(j.worker.id) }, onOpenLive: onOpenLive)
            }
            ForEach(node.children, id: \.id) { ch in
                Button { onOpenTask(ch.id) } label: {
                    HStack(spacing: 8) {
                        Circle().fill(c.task(ch.status)).frame(width: 6, height: 6)
                        Text(ch.title.isEmpty ? L(R.string.agent_task_untitled) : ch.title).font(KeloFont.small).foregroundStyle(c.ink).lineLimit(2)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        Text(WorkText.taskStatus(ch.status)).font(KeloFont.label).foregroundStyle(c.task(ch.status))
                    }
                    .padding(.leading, 12).padding(.top, 2).contentShape(Rectangle())
                }
                .buttonStyle(.plain)
            }
            if t.running {
                if let id = Timeline.tabFor(t, tabs: tabs, workers: workers), tabs.first(where: { $0.id == id })?.inWorkBrowser == true {
                    WorkBrowserPill()   // the task runs in Kelo's work browser
                }
                FlowLayout(spacing: 0, lineSpacing: 0) {
                    if let tab = Timeline.tabFor(t, tabs: tabs, workers: workers) {
                        CardAction(L(R.string.work_live_view), icon: .eye) { onOpenLive(tab) }
                    }
                    CardAction(L(R.string.agent_task_stop), icon: .stop, danger: true) { confirmStop = true }
                }
            }
        }
        .keloConfirm(L(R.string.agent_task_stop_confirm), isPresented: $confirmStop, yes: L(R.string.agent_task_stop)) {
            Haptics.warning()
            model.stopTask(t.id)
        }
    }
}

/// A job inside its parent's card: a thin line on its left, its state, its last step and its step budget.
struct NestedJob: View {
    let model: WorkModel
    let worker: Worker
    let onOpen: () -> Void
    let onOpenLive: (String) -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        JobBody(model: model, worker: worker, onOpenLive: onOpenLive)
            .padding(.leading, 12).padding(.top, 4)
            .overlay(alignment: .leading) { Rectangle().fill(c.job(worker.status).opacity(0.5)).frame(width: 2) }
            .contentShape(Rectangle())
            .onTapGesture(perform: onOpen)
    }
}

/// A job's title, kind and state, its last step, its step budget, and its actions.
struct JobBody: View {
    let model: WorkModel
    let worker: Worker
    let onOpenLive: (String) -> Void
    @State private var confirmStop = false
    @Environment(\.kelo) private var c

    var body: some View {
        let w = worker
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .top, spacing: 8) {
                VStack(alignment: .leading, spacing: 1) {
                    Text(w.title.isEmpty ? L(R.string.agent_task_untitled) : w.title).font(.system(.subheadline, weight: .medium))
                        .foregroundStyle(c.ink).lineLimit(3)
                    Text(L(R.string.work_job_line, WorkText.jobKind(w.kind))).font(KeloFont.label).foregroundStyle(c.muted)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                StatusChip(WorkText.jobStatus(w.status, wakeAt: w.wakeAt), c.job(w.status))
            }
            if w.running, let p = w.pickedUp {   // it went on by itself after a restart or a lost browser: one muted line
                HStack(alignment: .top, spacing: 6) {
                    KeloIconView(.info, size: 14, tint: c.muted)
                    Text(L(p.why == "browser" ? R.string.work_picked_up_browser : R.string.work_picked_up))
                        .font(KeloFont.small).foregroundStyle(c.muted).lineLimit(3)
                }
            }
            if let st = w.statusText, !st.isEmpty { Text(st).font(KeloFont.small).foregroundStyle(c.muted).lineLimit(3) }
            if let p = Timeline.progress(w) {
                ThinProgress(value: p, tone: c.job(w.status))
                Text(L(R.string.work_job_steps, w.steps, w.maxSteps)).font(KeloFont.label).foregroundStyle(c.muted)
            }
            if !Timeline.showsStepLimit(w) && w.steps > 0 {
                Text(L(R.string.work_job_step_count, w.steps)).font(KeloFont.label).foregroundStyle(c.muted)
            }
            FlowLayout(spacing: 0, lineSpacing: 0) {
                if let tab = Timeline.tabFor(w) { CardAction(L(R.string.work_live_view), icon: .eye) { onOpenLive(tab) } }
                if w.running { CardAction(L(R.string.agent_task_stop), icon: .stop, danger: true) { confirmStop = true } }
            }
        }
        .keloConfirm(L(R.string.work_job_stop_confirm), isPresented: $confirmStop, yes: L(R.string.agent_task_stop)) {
            model.stopWorker(w.id)
        }
    }
}

/// A job of its own (its parent task is not in the list) running now.
struct JobCard: View {
    let model: WorkModel
    let job: JobNode
    let onOpen: () -> Void
    let onOpenLive: (String) -> Void
    var body: some View { EntryBox(action: onOpen) { JobBody(model: model, worker: job.worker, onOpenLive: onOpenLive) } }
}


/// One planned run: the schedule's name and how often it runs; notes when it runs now, failed last time, or is paused.
struct AgendaRow: View {
    let schedule: Schedule
    let span: ScheduleSpan?
    var onResume: (() -> Void)?
    let onOpen: () -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        let s = schedule
        VStack(alignment: .leading, spacing: 2) {
            FlowLayout(spacing: 6, lineSpacing: 4) {
                Text(s.name).font(.system(.callout, weight: .medium)).foregroundStyle(s.enabled ? c.ink : c.muted).lineLimit(2)
                if s.running { StatusChip(L(R.string.agent_status_running), c.accent) }
                if s.paused { StatusChip(L(R.string.work_run_paused), c.warn) }
                if s.createdBy == "agent" { StatusChip(L(R.string.work_schedule_by_agent), c.muted) }
            }
            Text(WorkText.schedule(s, days: span)).font(KeloFont.small).foregroundStyle(c.muted).lineLimit(3)
            if let lr = s.lastRun, let at = lr.at, lr.status == "failed" {
                Text(L(R.string.agent_schedule_last, WorkText.run(lr.status), WorkText.rel(at))).font(KeloFont.label).foregroundStyle(c.danger)
            }
            if let r = s.disabledReason, !r.isEmpty, !s.enabled, !s.paused {
                Text(L(R.string.agent_schedule_off_reason, r)).font(KeloFont.label).foregroundStyle(c.danger).lineLimit(3)
            }
            if !s.paused, let line = s.blockLine, !line.isEmpty {
                Text(line).font(KeloFont.label).foregroundStyle(c.ink).lineLimit(3)
            }
            if s.paused {
                Text(L(R.string.work_schedule_paused_reason, (s.pausedReason ?? "").isEmpty ? L(R.string.work_schedule_paused_unknown) : s.pausedReason!))
                    .font(KeloFont.label).foregroundStyle(c.warn).lineLimit(4)
                if let onResume { CardAction(L(R.string.work_schedule_resume), icon: .retry, action: onResume) }
            }
        }
        .padding(.top, 10).padding(.bottom, 4).padding(.trailing, 4)
        .frame(maxWidth: .infinity, alignment: .leading)
        .contentShape(Rectangle())
        .onTapGesture(perform: onOpen)
        .accessibilityAddTraits(.isButton)
    }
}

struct PausedToggle: View {
    let count: Int
    let open: Bool
    let onToggle: () -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        Button(action: onToggle) {
            HStack(spacing: 6) {
                Text(P(R.plurals.work_paused_count, count, count)).font(KeloFont.small).foregroundStyle(c.muted)
                    .frame(maxWidth: .infinity, alignment: .leading)
                KeloIconView(open ? .minus : .plus, size: 16, tint: c.muted)
            }
            .padding(.horizontal, 8).padding(.vertical, 10).contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .padding(.leading, railWidth - 8)
    }
}

// ---- 지난 일

/// A finished task: its title, its one-line result, where it came from, and the jobs it handed off.
struct PastRow: View {
    let node: TaskNode
    let onOpen: () -> Void
    let onOpenJob: (String) -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        let t = node.task
        VStack(alignment: .leading, spacing: 2) {
            HStack(spacing: 6) {
                Text(t.title.isEmpty ? L(R.string.agent_task_untitled) : t.title).font(.system(.callout, weight: .medium)).foregroundStyle(c.ink)
                    .lineLimit(3)
                if !t.seen { Circle().fill(c.accent).frame(width: 8, height: 8).accessibilityLabel(L(R.string.agent_news)) }
            }
            Text(t.result.isEmpty ? WorkText.taskStatus(t.status) : t.result).font(KeloFont.small).foregroundStyle(t.failed ? c.danger : c.muted)
                .lineLimit(3)
            FlowLayout(spacing: 6, lineSpacing: 2) {
                if let src = WorkText.source(t.source) { Text(src).font(KeloFont.label).foregroundStyle(c.muted) }
                ForEach(node.jobs, id: \.worker.id) { j in
                    Button { onOpenJob(j.worker.id) } label: {
                        Text(L(R.string.work_past_job, WorkText.jobStatus(j.worker.status, wakeAt: j.worker.wakeAt))).font(KeloFont.label).foregroundStyle(c.job(j.worker.status))
                            .padding(.horizontal, 2).padding(.vertical, 2)
                    }
                    .buttonStyle(.plain)
                }
                if !node.children.isEmpty {
                    Text(P(R.plurals.work_past_children, node.children.count, node.children.count)).font(KeloFont.label).foregroundStyle(c.muted)
                }
            }
        }
        .padding(.top, 10).padding(.bottom, 4).padding(.trailing, 4)
        .frame(maxWidth: .infinity, alignment: .leading)
        .contentShape(Rectangle())
        .onTapGesture(perform: onOpen)
        .accessibilityAddTraits(.isButton)
    }
}

// ---- 지켜보는 중

/// A watcher on the timeline: its name, what it looks for, the last value it saw, and its switch.
struct WatcherRow: View {
    let model: WorkModel
    let watcher: Watcher
    let onOpen: (() -> Void)?
    @Environment(\.kelo) private var c

    var body: some View {
        let w = watcher
        HStack(alignment: .center, spacing: 8) {
            VStack(alignment: .leading, spacing: 2) {
                FlowLayout(spacing: 6, lineSpacing: 4) {
                    Text(w.name).font(.system(.callout, weight: .medium)).foregroundStyle(c.ink).lineLimit(2)
                    StatusChip(WorkText.watch(w.state), c.watch(w.state))
                }
                if !w.description.isEmpty { Text(w.description).font(KeloFont.small).foregroundStyle(c.muted).lineLimit(3) }
                if let b = w.buy, b.armed {
                    Text(b.problems.isEmpty ? L(R.string.buy_ready_short) : L(R.string.buy_ready_problems_short, b.problems.count))
                        .font(KeloFont.label)
                        .foregroundStyle(b.problems.isEmpty ? c.success : c.danger)
                }
                if let v = w.lastValue, !v.isEmpty {
                    Text(L(R.string.work_watch_last_value, v)).font(KeloFont.label).foregroundStyle(c.ink).lineLimit(2)
                }
                if let f = w.lastFiredAt { Text(L(R.string.work_watch_fired_at, WorkText.rel(f))).font(KeloFont.label).foregroundStyle(c.success) }
                if w.state == "error", let e = w.lastError { Text(e).font(KeloFont.label).foregroundStyle(c.danger).lineLimit(3) }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .contentShape(Rectangle())
            .onTapGesture { onOpen?() }
            Toggle("", isOn: Binding(get: { w.enabled }, set: { Haptics.tick(); model.setWatcherEnabled(w, $0) }))
                .labelsHidden().tint(c.accent)
                .accessibilityLabel(L(R.string.work_watch_switch, w.name))
        }
        .padding(.top, 8).padding(.bottom, 4)
    }
}

/// An open browser the timeline lists when no running work shows it (Android's "Open browsers" rows): the tab's row in a card; a tap opens
/// its live view.
struct OpenTabCard: View {
    let tab: BrowserTab
    let action: () -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        TabRow(tab: tab, action: action)
            .background(RoundedRectangle(cornerRadius: 12).fill(c.card))
            .overlay(RoundedRectangle(cornerRadius: 12).stroke(c.line, lineWidth: 1))
    }
}

/// The tab runs in Kelo's work browser (scheduled and background jobs), not in the owner's own browser. Same pill style as "You're in control".
struct WorkBrowserPill: View {
    @Environment(\.kelo) private var c

    var body: some View {
        Text(L(R.string.live_work_browser)).font(.system(.caption2, weight: .semibold)).foregroundStyle(c.accent).lineLimit(1)
            .padding(.horizontal, 7).padding(.vertical, 2).background(Capsule().fill(c.accent.opacity(0.12)))
    }
}

/// A browser tab in a list: its picture, title, host, state and whose it is.
struct TabRow: View {
    let tab: BrowserTab
    let action: () -> Void
    @Environment(\.kelo) private var c

    var body: some View {
        let t = tab
        Button(action: action) {
            HStack(spacing: 12) {
                ZStack {
                    RoundedRectangle(cornerRadius: 8).fill(c.bubble)
                    if let img = BrowserImage.decode(t.thumbnail) {
                        Image(platformImage: img).resizable().scaledToFill()
                    } else {
                        KeloIconView(.globe, size: 22, tint: c.muted)
                    }
                }
                .frame(width: 72, height: 48).clipShape(RoundedRectangle(cornerRadius: 8))
                VStack(alignment: .leading, spacing: 2) {
                    Text(t.title.isEmpty ? (t.host.isEmpty ? WorkText.tabKind(t) : t.host) : t.title).font(.system(.callout, weight: .medium))
                        .foregroundStyle(c.ink).lineLimit(2)
                    if !t.host.isEmpty { Text(t.host).font(KeloFont.small).foregroundStyle(c.muted).lineLimit(1) }
                    FlowLayout(spacing: 6, lineSpacing: 4) {
                        tabStatus(t)
                        if t.inWorkBrowser { WorkBrowserPill() }
                        if t.controller == "user" {   // a hold left behind is visible here (owner decision 2026-11-18)
                            Text(L(R.string.live_state_you)).font(.system(.caption2, weight: .semibold)).foregroundStyle(c.accent)
                                .padding(.horizontal, 7).padding(.vertical, 2).background(Capsule().fill(c.accent.opacity(0.12)))
                        }
                        Text(WorkText.tabKind(t)).font(KeloFont.label).foregroundStyle(c.muted).lineLimit(1)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .padding(12).contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    private func tabStatus(_ t: BrowserTab) -> some View {
        let state = WorkText.tabState(t.status)
        let tone: Color = switch state {
        case .working, .waiting: c.accent
        case .failed: c.danger
        case .idle: c.muted
        }
        return Text(WorkText.tabWord(state)).font(.system(.caption2, weight: .semibold)).foregroundStyle(tone)
            .padding(.horizontal, 7).padding(.vertical, 2).background(Capsule().fill(tone.opacity(0.12)))
    }
}

/// A tab's thumbnail ("data:image/jpeg;base64,…" or bare base64) as an image.
enum BrowserImage {
    static func decode(_ text: String?) -> PlatformImage? {
        guard var t = text, !t.isEmpty else { return nil }
        if let comma = t.firstIndex(of: ","), t.hasPrefix("data:") { t = String(t[t.index(after: comma)...]) }
        guard let data = Data(base64Encoded: t, options: .ignoreUnknownCharacters) else { return nil }
        return PlatformImage(data: data)
    }
}
