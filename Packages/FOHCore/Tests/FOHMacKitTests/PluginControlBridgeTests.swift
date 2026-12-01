import XCTest
import FOHCore
@testable import FOHMacKit

/// Plugin controls in the bridge (PLAN.md §9c): activation, defaults, MainStage feedback, echoes, sync. No network,
/// and the MIDI engine isn't started.
final class PluginControlBridgeTests: XCTestCase {
    var directory: URL!

    override func setUp() {
        directory = FileManager.default.temporaryDirectory.appendingPathComponent("foh-plugin-controls-\(UUID().uuidString)")
    }

    override func tearDown() {
        try? FileManager.default.removeItem(at: directory)
    }

    /// A small plugin no core set knows: its first real controls are used, the meter isn't.
    static let reverb = PluginDescription(component: AUComponentID(type: "aufx", subtype: "TVRB", manufacturer: "Test"),
                                          name: "Test Verb", manufacturerName: "Test", parameters: [
        PluginParameterInfo(id: "1", address: 1, name: "Size", unitName: nil, unit: 0, minValue: 0, maxValue: 100, defaultValue: 50,
                            displayLogarithmic: false, valueStrings: nil, steps: []),
        PluginParameterInfo(id: "2", address: 2, name: "Mix", unitName: "%", unit: 0, minValue: 0, maxValue: 100, defaultValue: 25,
                            displayLogarithmic: false, valueStrings: nil, steps: []),
        PluginParameterInfo(id: "3", address: 3, name: "Output VU", unitName: nil, unit: 0, minValue: 0, maxValue: 1, defaultValue: 0,
                            displayLogarithmic: false, valueStrings: nil, steps: [], writable: false, meter: true),
    ])

    func makeServer() -> BridgeServer {
        var options = BridgeServer.Options()
        options.store = BridgeStore(directory: directory)
        options.discoverPlugins = false
        options.enableMeters = false
        options.portNameSuffix = " (unit)"
        let server = BridgeServer(options: options)
        server.discovered["fx/1"] = [1: Self.reverb]
        server.rebuildBinding(server.show.strip(.fx(1))!)
        return server
    }

    func testControlsActivateWithDefaults() throws {
        let server = makeServer()
        let controls = server.show.activePluginControls
        XCTAssertEqual(controls.map(\.name), ["Size", "Mix"], "the meter isn't a control")
        XCTAssertEqual(server.value(at: controls[0].path), 64, "Size defaults to 50 of 0…100 → MIDI 64")
        XCTAssertEqual(server.value(at: controls[1].path), 32)
        XCTAssertTrue(controls.allSatisfy { $0.address.port == .plugins1 })
    }

    func testMainStageFeedbackAndEchoes() throws {
        let server = makeServer()
        let mix = try XCTUnwrap(server.show.activePluginControls.first { $0.name == "Mix" })
        func feedback(_ value: UInt8) {
            server.handlePluginMIDI(MIDIEngine.Message(port: mix.address.port, status: 0xB0 + mix.address.channel - 1,
                                                       data1: mix.address.cc, data2: value))
        }
        // MainStage moved it (e.g. the mouse on the plugin): the bridge takes the value and calls it confirmed.
        feedback(100)
        XCTAssertEqual(server.value(at: mix.path), 100)
        XCTAssertTrue(server.confirmedPaths.contains(mix.path))

        // The bridge sent 40; MainStage's echo of 40 confirms it without changing anything.
        server.unconfirm(mix.path, broadcastChange: false)
        server.values[mix.path] = 40
        server.sendWire(mix.address, 40)
        feedback(40)
        XCTAssertEqual(server.value(at: mix.path), 40)
        XCTAssertTrue(server.confirmedPaths.contains(mix.path))

        // Feedback on a plugin-port address nobody owns is ignored.
        server.handlePluginMIDI(MIDIEngine.Message(port: .plugins2, status: 0xBF, data1: 119, data2: 1))
        XCTAssertNil(server.values.keys.first { $0.contains("plugins2") })
    }

    func testSyncAndPushIncludePluginControls() throws {
        let server = makeServer()
        let paths = Set(server.show.activePluginControls.map(\.path))
        let sent = server.valueBundles().flatMap { packet -> [String] in
            guard case .bundle(_, let elements) = packet else { return [] }
            return elements.compactMap { if case .message(let m) = $0 { return m.address }; return nil }
        }
        XCTAssertTrue(paths.isSubset(of: Set(sent)))
        let ack = server.pushAllToMainStage()
        XCTAssertTrue(ack.ok)
        for path in paths { XCTAssertNotNil(server.pendingConfirm[path], path) }
    }

    /// Add control / remove control from the iPad (phase 4): the type's set changes on every strip with that plugin.
    func testAddAndRemoveControlFromClient() throws {
        let server = makeServer()
        let meter = server.changePluginControl(strip: "fx/1", position: 1, parameterID: "3", add: true)
        XCTAssertFalse(meter.ok, "a meter can't be a control")
        XCTAssertFalse(server.changePluginControl(strip: "fx/1", position: 9, parameterID: "1", add: true).ok, "no plugin there")

        let removed = server.changePluginControl(strip: "fx/1", position: 1, parameterID: "2", add: false)
        XCTAssertTrue(removed.ok, removed.message)
        XCTAssertEqual(server.show.activePluginControls.map(\.name), ["Size"])
        XCTAssertEqual(server.show.pluginSelections["aufx/TVRB/Test"]?.removed, ["2"])

        let again = server.changePluginControl(strip: "fx/1", position: 1, parameterID: "2", add: true)
        XCTAssertTrue(again.ok, again.message)
        XCTAssertEqual(server.show.activePluginControls.map(\.name), ["Size", "Mix"])
        XCTAssertNotNil(server.value(at: server.show.activePluginControls[1].path), "seeded with its default")
        XCTAssertNotNil(server.options.store.loadShow()?.pluginSelections["aufx/TVRB/Test"], "saved with the show")
    }

    func testPluginLeavingTheChainDeactivatesItsControls() {
        let server = makeServer()
        XCTAssertEqual(server.show.activePluginControls.count, 2)
        server.discovered["fx/1"] = [:]
        server.rebuildBinding(server.show.strip(.fx(1))!)
        XCTAssertTrue(server.show.activePluginControls.isEmpty)
        XCTAssertEqual(server.show.pluginControls.count, 2, "addresses are kept for when it comes back")
    }

    // MARK: Playback on instrument strips

    /// A "Pads" instrument strip with Playback in two patches, and a Metronome without.
    @discardableResult
    func pads(_ server: BridgeServer) -> Strip {
        var show = server.show
        let pads = Strip(ref: .instrument(2), name: "Pads", color: .green, stereo: true,
                         mainStage: MainStageLink(stripName: "Pads", level: .patch, patchName: "O Come", patchNames: ["O Come", "King of Kings"]),
                         hardwareIO: "Out 1-2", plugins: [PluginRef(position: 1, name: "Playback")])
        show.strips.append(Strip(ref: .instrument(1), name: "Metronome", color: .green,
                                 mainStage: MainStageLink(stripName: "Metronome", level: .concert), plugins: [PluginRef(position: 1, name: "Klopfgeist")]))
        show.strips.append(pads)
        show.patches = [PatchInfo(index: 0, name: "O Come", programChange: 0), PatchInfo(index: 1, name: "King of Kings", programChange: 1)]
        server.show = show
        for s in server.show.strips where s.ref.kind == .instrument { server.rebuildBinding(s) }
        return pads
    }

    func testAStripInSeveralScenesIsMappedInEach() throws {
        let server = makeServer()
        pads(server)
        var export = AssignmentExport(server.show, values: [:], suffix: "", ports: [:])
        let rows = export.strips.filter { $0.key == "inst/2" }
        XCTAssertEqual(rows.map { $0.mainStage?.patchName }, ["O Come", "King of Kings"])
        let fader = try XCTUnwrap(rows[0].roles.first { $0.role == "mix.fader" })
        XCTAssertEqual([fader.port, fader.target], ["FOH Global", "volume"])
        XCTAssertEqual([fader.channel, fader.cc], [3, 7])
        XCTAssertEqual(fader.shared, true)
        XCTAssertFalse(rows[0].roles.contains { $0.role == "playback.play" }, "no Play until it's learned")
        XCTAssertEqual(export.strips.filter { $0.key == "inst/1" }.count, 1, "a concert-level strip once")
        XCTAssertNil(export.strips.first { $0.key == "inst/1" }?.roles.first?.shared)

        server.show.learnedParameters["Playback"] = [LearnedParameter(index: 7, name: "Play / Stop")]
        export = AssignmentExport(server.show, values: [:], suffix: "", ports: [:])
        let play = try XCTUnwrap(export.strips.first { $0.key == "inst/2" }?.roles.first { $0.role == "playback.play" })
        XCTAssertEqual([play.target, play.parameterID, play.pluginName], ["plugin", "7", "Playback"])
        XCTAssertEqual([play.pluginPosition, play.channel, play.cc], [1, 3, 48])
    }

    func mapping(_ server: BridgeServer, channel: Int, cc: Int, kind: String, parameter: Int?, strip: String, patch: String?,
                 position: Int?) throws -> ConcertSync.Mapping {
        var json: [String: Any] = ["source": Int(server.engine.uniqueID(of: .global)), "channel": channel, "cc": cc,
                                   "identity": "HAND-MADE", "autogenerated": false, "class": kind, "strip": strip, "level": "patch"]
        if let patch { json["patch"] = patch }
        if let parameter { json["parameter"] = parameter }
        if let position { json["position"] = position }
        return try JSONDecoder().decode(ConcertSync.Mapping.self, from: JSONSerialization.data(withJSONObject: json))
    }

    func testPlaybackPlayIsLearnedFromOneHandMadeAssignAndMap() throws {
        let server = makeServer()
        let strip = pads(server)
        XCTAssertTrue(server.needsPlaybackLearn)
        XCTAssertTrue(server.sendPlaybackLearn(strip: strip.ref.key).ok)
        XCTAssertFalse(server.sendPlaybackLearn(strip: "inst/1").ok, "the Metronome has no Playback")

        // Mapped to the wrong thing (the strip's volume), or another address: not learned.
        server.resolvePlaybackLearn([try mapping(server, channel: 3, cc: 48, kind: "MABaseplateParameterMapping", parameter: 7,
                                                 strip: "Pads", patch: "O Come", position: nil)])
        server.resolvePlaybackLearn([try mapping(server, channel: 3, cc: 47, kind: "MAPlugInParameterMapping", parameter: 3,
                                                 strip: "Pads", patch: "O Come", position: 1)])
        XCTAssertNil(server.show.playbackPlayParameter)

        server.resolvePlaybackLearn([try mapping(server, channel: 3, cc: 48, kind: "MAPlugInParameterMapping", parameter: 3,
                                                 strip: "Pads", patch: "O Come", position: 1)])
        XCTAssertEqual(server.show.playbackPlayParameter, 3)
        XCTAssertFalse(server.needsPlaybackLearn)
        XCTAssertTrue(server.logLines.contains { $0.contains("Learned Playback › Play / Stop (#3) on Pads in O Come") })
    }

    func testNoPlaybackNoLearn() {
        let server = makeServer()
        XCTAssertFalse(server.needsPlaybackLearn)
        XCTAssertFalse(server.sendPlaybackLearn(strip: "in/1").ok)
    }

    func testNewStripsAreMarkedUntilTheConcertHasTheirControls() {
        let server = makeServer()
        server.show.concertPath = "/x/Church.concert"
        func synced() {
            let export = server.assignmentExport()
            server.concertSyncRecord = ConcertSyncRecord(concertPath: "/x/Church.concert", signature: export.signature,
                                                         keys: export.concertKeys.sorted(), date: Date(), contentDate: nil)
            server.refreshPendingStrips(export)
        }
        synced()
        XCTAssertNil(server.status.pendingStrips)

        pads(server)                                      // MainStage saved a concert with two new strips
        server.refreshPendingStrips(server.assignmentExport())
        XCTAssertEqual(server.status.pendingStrips, ["inst/1", "inst/2"])

        synced()                                          // MainStage quit and the bridge wrote them
        XCTAssertNil(server.status.pendingStrips)

        server.show.concertPath = "/x/Other.concert"      // a concert the bridge never updated: nothing to compare
        server.refreshPendingStrips(server.assignmentExport())
        XCTAssertNil(server.status.pendingStrips)
    }

    func testMeterQueueGoesToTheWriterAndClearsFromItsReport() throws {
        let server = makeServer()
        server.show.meterQueue = ["fx/1"]
        let export = server.assignmentExport()
        let target = try XCTUnwrap(export.meters?.first)
        XCTAssertEqual([target.key, target.mainStage.stripName], ["fx/1", server.show.strip(.fx(1))!.mainStage!.stripName])
        XCTAssertTrue(export.concertKeys.contains { $0.hasPrefix("fx/1 ") && $0.hasSuffix("FOH Meter") })

        let report = try JSONDecoder().decode(ConcertSync.Report.self, from: Data("""
            {"changed": true, "backup": null, "written": 0, "repointed": 0, "removed": 0, "kept": 0, "replaced": 0,
             "metered": [{"strip": "fx/1", "result": "added", "channels": 2}], "skipped": []}
            """.utf8))
        XCTAssertTrue(report.summary.contains("FOH Meter added on 1 FX return"))
        server.settleMeterQueue(report.metered ?? [])
        XCTAssertEqual(server.show.meterQueue, [])
        XCTAssertTrue(server.logLines.contains { $0.contains("FOH Meter added to") && $0.contains("(stereo)") })
    }
}
