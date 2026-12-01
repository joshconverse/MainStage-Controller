#if os(macOS)
import AppKit
import Foundation
import FOHCore

/// What the MainStage sync is doing, for the menu and the iPad (PLAN.md §9c).
public struct MainStageSyncState: Hashable, Sendable {
    public enum Phase: Hashable, Sendable { case idle, waiting, running, failed }

    public var phase: Phase = .idle
    /// Assignments that differ from what the concert last got (rows added or gone since the last sync).
    public var pendingChanges = 0
    public var lastReport: ConcertSync.Report?
    public var lastRun: Date?
    public var lastError: String?

    /// One line: "Up to date", "12 changes waiting — quit MainStage to apply", "Updating MainStage…".
    public var summary: String {
        switch phase {
        case .running: return "Updating MainStage assignments…"
        case .waiting:
            guard pendingChanges > 0 else { return "Update waiting — quit MainStage to apply" }
            return "\(pendingChanges) change\(pendingChanges == 1 ? "" : "s") waiting — quit MainStage to apply"
        case .failed: return "Update failed: \(lastError ?? "unknown error")"
        case .idle:
            if pendingChanges > 0 { return "\(pendingChanges) change\(pendingChanges == 1 ? "" : "s") to apply" }
            guard let lastRun else { return "Not checked against the concert yet" }
            let when = lastRun.formatted(date: .omitted, time: .shortened)
            return "Up to date · \(lastReport.map { $0.changed ? "updated" : "checked" } ?? "updated") \(when)"
        }
    }
}

/// The last concert the bridge synced, and with what (`concert-sync.json`).
struct ConcertSyncRecord: Codable {
    var concertPath: String
    var signature: String
    var keys: [String]
    var date: Date
    /// Newest file date inside the concert right after the sync: a later one means MainStage saved it since.
    var contentDate: Date?
}

extension BridgeStore {
    var concertSyncURL: URL { directory.appendingPathComponent("concert-sync.json") }

    func loadConcertSync() -> ConcertSyncRecord? {
        guard let data = try? Data(contentsOf: concertSyncURL) else { return nil }
        let dec = JSONDecoder()
        dec.dateDecodingStrategy = .iso8601
        return try? dec.decode(ConcertSyncRecord.self, from: data)
    }

    func saveConcertSync(_ record: ConcertSyncRecord) throws {
        ensureDirectories()
        let enc = JSONEncoder()
        enc.outputFormatting = [.sortedKeys, .prettyPrinted]
        enc.dateEncodingStrategy = .iso8601
        try enc.encode(record).write(to: concertSyncURL, options: .atomic)
    }
}

extension BridgeServer {
    /// What MainStage has to contain right now (no values: they don't change the concert).
    public func assignmentExport(values: [String: Int] = [:]) -> AssignmentExport {
        var ports: [String: AssignmentExport.PortIDs] = [:]
        for port in FOHPort.allCases {
            ports[portName(port)] = .init(source: Int(engine.uniqueID(of: port)), destination: Int(engine.uniqueID(of: port, source: false)))
        }
        return AssignmentExport(show, values: values, suffix: options.portNameSuffix, ports: ports)
    }

    public var concertBackupDirectory: URL { ConcertSync.backupDirectory(options.store) }

    var isMainStageRunning: Bool { options.isMainStageRunning() }

    func startMainStageSync() {
        concertSyncRecord = options.store.loadConcertSync()
        if let record = concertSyncRecord {
            mainStageSync.lastRun = record.date
        }
        // The concert as of the last update is what the show reflects; a save after that is re-read (concert watcher).
        if let record = concertSyncRecord, record.concertPath == show.concertPath, let date = record.contentDate {
            concertReadPath = record.concertPath
            concertReadDate = date
        }
        guard options.autoSyncMainStage else { return checkMainStageSync() }
        mainStageObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didTerminateApplicationNotification, object: nil, queue: .main
        ) { [weak self] note in
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            guard app?.bundleIdentifier == ConcertSync.mainStageBundleID else { return }
            self?.mainStageQuit()
        }
        checkMainStageSync()
    }

    func stopMainStageSync() {
        if let observer = mainStageObserver { NSWorkspace.shared.notificationCenter.removeObserver(observer) }
        mainStageObserver = nil
        mainStageSyncWork?.cancel()
    }

    /// After any show change: does the concert still match? If not (and automatic updates are on), update it once
    /// things settle — now if MainStage is closed, otherwise when it quits.
    func checkMainStageSync() {
        guard mainStageSync.phase != .running else { return }
        let export = assignmentExport()
        refreshPendingStrips(export)
        let record = concertSyncRecord
        let upToDate = record?.signature == export.signature && record?.concertPath == show.concertPath && !mainStageVerifyNext
        if upToDate {
            mainStageSync.pendingChanges = 0
            if mainStageSync.phase == .waiting { mainStageSync.phase = .idle }
            return
        }
        // Rows added or gone since this concert's last update; unknown (0) for a concert the bridge hasn't updated.
        let before = record.flatMap { $0.concertPath == show.concertPath ? Set($0.keys) : nil }
        mainStageSync.pendingChanges = before.map { $0.symmetricDifference(export.concertKeys).count } ?? 0
        guard options.autoSyncMainStage, let path = show.concertPath, FileManager.default.fileExists(atPath: path) else { return }
        mainStageSyncWork?.cancel()
        let work = DispatchWorkItem { [weak self] in self?.autoSyncMainStage() }
        mainStageSyncWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + options.mainStageSyncDelay, execute: work)
    }

    /// Strips with controls the last MainStage update didn't write (they're new since): the iPad marks them as
    /// waiting for MainStage to restart. Only for a concert the bridge has updated before; nothing to compare otherwise.
    func refreshPendingStrips(_ export: AssignmentExport) {
        var pending: [String] = []
        if let record = concertSyncRecord, record.concertPath == show.concertPath {
            let synced = Set(record.keys)
            pending = Set(export.concertKeys.filter { !synced.contains($0) }.map { String($0.prefix { $0 != " " }) }).sorted()
        }
        let value = pending.isEmpty ? nil : pending
        guard status.pendingStrips != value else { return }
        status.pendingStrips = value
        refreshStatus(broadcast: true)
    }

    /// FX returns the writer gave FOH Meter (or found with it) leave the queue, so the plugin is added only once.
    func settleMeterQueue(_ metered: [ConcertSync.Report.Metered]) {
        guard !metered.isEmpty, var queue = show.meterQueue else { return }
        for m in metered {
            let name = StripRef(key: m.strip).flatMap { show.strip($0) }?.name ?? m.strip
            if m.result == "added" { log("FOH Meter added to \(name) (\(m.channels == 2 ? "stereo" : "mono")): its meter starts when MainStage reopens") }
        }
        queue.removeAll { key in metered.contains { $0.strip == key } }
        show.meterQueue = queue
        saveShow()
        broadcastConfig()
    }

    private func autoSyncMainStage() {
        // Discovery rebuilds bindings and plugin controls; wait for it (it calls back here when done).
        guard !isDiscovering, discoveryFinishedOnce || !options.discoverPlugins else { return }
        updateMainStage(trigger: "automatic")
    }

    /// MainStage quit. If it saved the concert since our last update, re-read it (its plugin changes flow into the
    /// show) and check the concert once more; otherwise apply what was waiting.
    func mainStageQuit() {
        guard let path = show.concertPath else { return }
        let saved = ConcertSync.contentDate(of: URL(fileURLWithPath: path))
        if let saved, saved > (concertReadDate ?? .distantPast), !concertRereading {
            rereadConcert(path, because: "MainStage quit after saving it")
        } else if mainStageSync.phase == .waiting || mainStageVerifyNext {
            log("MainStage quit: applying the waiting assignment changes")
            checkMainStageSync()
        }
    }

    /// Every few seconds (and on Pull): has MainStage saved the concert since the bridge last read it? Once a save
    /// has settled (MainStage writes several files), re-read it, so plugins and strips added, moved or removed in
    /// MainStage reach the iPad while MainStage keeps running. Writing assignments still waits for it to quit.
    /// `now: .distantFuture` skips the settle wait (Pull). Returns true when a re-read started.
    @discardableResult
    func watchConcert(now: Date = Date()) -> Bool {
        guard options.autoSyncMainStage, readOnlyReason == nil, mainStageSync.phase != .running, !concertRereading,
              let path = show.concertPath, let saved = ConcertSync.contentDate(of: URL(fileURLWithPath: path)) else { return false }
        guard concertReadPath == path, let known = concertReadDate else {
            // A concert the bridge hasn't dated yet: take it as read now.
            concertReadPath = path
            concertReadDate = saved
            return false
        }
        guard saved > known else { concertChangeSeenAt = nil; return false }
        let seen = concertChangeSeenAt ?? now
        if concertChangeSeenAt == nil { concertChangeSeenAt = seen }
        guard now == .distantFuture || now.timeIntervalSince(seen) >= options.concertSettleDelay else { return false }
        rereadConcert(path, because: "MainStage saved it")
        return true
    }

    /// Re-read the concert into the show (as Import does), then finish any learns it now maps and recheck the sync.
    func rereadConcert(_ path: String, because why: String) {
        concertRereading = true
        concertChangeSeenAt = nil
        mainStageVerifyNext = true   // MainStage wrote the concert: the next update checks it even if the show looks the same
        log("\(URL(fileURLWithPath: path).lastPathComponent): \(why); re-reading it")
        mergeConcertInBackground(path: path) { [weak self] ack in
            guard let self else { return }
            self.log(ack.message)
            self.concertRereading = false
            // Hand-made Assign & Maps for pending learns are in the concert now (phase 5).
            self.checkPluginLearns { _ in self.checkMainStageSync() }
        }
    }

    /// Bring the concert in line with the show: `/foh/mainstage/update`, the menu, and the automatic trigger.
    /// Never while MainStage is running.
    public func updateMainStage(trigger: String, completion: ((BridgeAck) -> Void)? = nil) {
        mainStageSyncWork?.cancel()
        if let completion { mainStageSyncWaiters.append(completion) }
        guard mainStageSync.phase != .running else { return }
        if let reason = readOnlyReason {
            mainStageSyncWaiters.forEach { $0(.fail(reason)) }
            mainStageSyncWaiters = []
            return
        }
        func finish(_ ack: BridgeAck) {
            let waiters = mainStageSyncWaiters
            mainStageSyncWaiters = []
            waiters.forEach { $0(ack) }
            refreshStatus(broadcast: true)
        }
        guard let path = show.concertPath, FileManager.default.fileExists(atPath: path) else {
            mainStageSync.phase = .failed
            mainStageSync.lastError = show.concertPath == nil ? "no concert imported yet" : "\(show.concertPath!) is missing; import the concert again"
            log("MainStage update (\(trigger)): \(mainStageSync.lastError!)")
            return finish(.fail("MainStage update: \(mainStageSync.lastError!)"))
        }
        if isMainStageRunning {
            mainStageSync.phase = .waiting
            log("MainStage update (\(trigger)): \(mainStageSync.summary)")
            return finish(.fail(mainStageSync.summary))
        }
        guard let writer = options.concertWriter else {
            mainStageSync.phase = .failed
            mainStageSync.lastError = ConcertSync.Failure.noWriter.description
            return finish(.fail("MainStage update: \(mainStageSync.lastError!)"))
        }
        let export = assignmentExport(values: values)
        let concert = URL(fileURLWithPath: path)
        let backups = concertBackupDirectory
        mainStageSync.phase = .running
        refreshStatus(broadcast: true)
        log("Updating MainStage assignments in \(concert.lastPathComponent) (\(trigger)): \(export.rowCount) wanted")
        Self.concertQueue.async { [weak self] in
            let result = Result { try ConcertSync.run(export, concert: concert, backups: backups, writer: writer) { line in
                DispatchQueue.main.async { self?.log(line) }
            } }
            let contentDate = ConcertSync.contentDate(of: concert)
            DispatchQueue.main.async {
                guard let self else { return }
                self.mainStageSync.lastRun = Date()
                switch result {
                case .success(let report):
                    let record = ConcertSyncRecord(concertPath: path, signature: export.signature, keys: export.concertKeys.sorted(),
                                                   date: Date(), contentDate: contentDate)
                    do { try self.options.store.saveConcertSync(record) } catch { self.log("Couldn't save the sync record: \(error)") }
                    self.concertSyncRecord = record
                    self.refreshPendingStrips(export)
                    // The bridge's own write isn't a MainStage save: the watcher shouldn't re-read it.
                    self.concertReadPath = path
                    self.concertReadDate = contentDate
                    self.mainStageVerifyNext = false
                    self.mainStageSync.phase = .idle
                    self.mainStageSync.lastReport = report
                    self.mainStageSync.lastError = nil
                    self.mainStageSync.pendingChanges = 0
                    self.log("MainStage assignments: \(report.summary)" + (report.backup.map { " · previous version kept in \(URL(fileURLWithPath: $0).lastPathComponent)" } ?? ""))
                    self.settleMeterQueue(report.metered ?? [])
                    let reasons = Dictionary(grouping: report.skipped, by: \.reason).sorted { $0.value.count > $1.value.count }
                    for (reason, rows) in reasons.prefix(4) { self.log("  skipped \(rows.count): \(reason)") }
                    finish(.ok("MainStage assignments: \(report.summary)"))
                case .failure(let error):
                    self.mainStageSync.phase = .failed
                    self.mainStageSync.lastError = "\(error)"
                    self.log("⚠︎ MainStage update failed: \(error)")
                    finish(.fail("MainStage update failed: \(error)"))
                }
                // The show may have changed while the writer ran.
                if case .success = result { self.checkMainStageSync() }
            }
        }
    }
}

extension ConcertSync {
    /// The newest modification date of any file inside a concert (MainStage rewrites files inside the bundle).
    public static func contentDate(of concert: URL) -> Date? {
        guard let files = FileManager.default.enumerator(at: concert, includingPropertiesForKeys: [.contentModificationDateKey]) else { return nil }
        var newest: Date?
        for case let url as URL in files {
            if let date = try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate, date > (newest ?? .distantPast) {
                newest = date
            }
        }
        return newest
    }
}
#endif
