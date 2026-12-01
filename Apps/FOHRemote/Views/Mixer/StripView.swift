import SwiftUI
import FOHCore

/// One 64 pt mixer strip.
struct StripView: View {
    @Environment(MixerStore.self) private var store
    let strip: Strip

    private var ref: StripRef { strip.ref }
    private var sofRole: Role? { store.sendsOnFaders.flatMap { Role.send($0, "level") } }
    private var faderRole: Role { sofRole ?? .fader }
    private var isSelected: Bool { store.selectedStrip == ref }
    /// New since the last MainStage update: its controls work once MainStage has quit and reopened.
    private var waiting: Bool { store.status?.pendingStrips?.contains(ref.key) ?? false }

    /// "3", "INST 1", "FX 2", "OUT 1".
    static func number(_ ref: StripRef) -> String {
        switch ref.kind {
        case .input: return "\(ref.slot)"
        case .instrument: return "INST \(ref.slot)"
        case .fx: return "FX \(ref.slot)"
        case .output: return "OUT \(ref.slot)"
        case .master: return ""
        }
    }

    static func faderText(_ display: String) -> String {
        display.replacingOccurrences(of: " dB", with: "").replacingOccurrences(of: "-inf", with: "−∞").replacingOccurrences(of: "-", with: "−")
    }

    var body: some View {
        VStack(spacing: 4) {
            nameTag
            Button { store.open(ref, section: .eq) } label: {
                MiniEQView(bands: store.eqBands(ref), engaged: store.eqEngaged(ref), source: store.eqSourceLabel(strip))
                    .frame(height: 40)
                    .overlay { if waiting { RestartMarker() } }
            }
            .buttonStyle(.plain)
            .accessibilityLabel("\(strip.name) EQ")
            if store.isBound(ref, .playbackPlay) {
                PlaybackButton(strip: strip)   // a pad or backing track: Play / Stop instead of dynamics
            } else {
                HStack(spacing: 3) {
                    badge("G", lit: gateLit)
                    badge("C", lit: compLit)
                }
            }
            Button { store.open(ref, section: .inserts) } label: {
                Text(insertsText)
                    .font(.system(size: 9.5, weight: .heavy))
                    .lineLimit(1)
                    .frame(maxWidth: .infinity, minHeight: 18)
                    .foregroundStyle(insertsText == "—" ? Theme.text3 : Color(hex: 0xC4B5FD))
                    .overlay(RoundedRectangle(cornerRadius: 4).stroke(insertsText == "—" ? Theme.line : Theme.inserts))
            }
            .buttonStyle(.plain)
            .accessibilityLabel("\(strip.name) inserts")
            PanBar(value: store.value(ref, .pan), label: panText,
                   onChange: { store.set(ref, .pan, $0) },
                   onTouch: { $0 ? store.beginTouch(ref, .pan) : store.endTouch(ref, .pan) })
                .padding(.top, 2)
                .opacity(store.isBound(ref, .pan) ? 1 : 0.3)
            ToggleChip(title: "MUTE", isOn: store.isOn(ref, .mute), color: Theme.mute) { store.toggle(ref, .mute) }
                .padding(.top, 2)
                .accessibilityLabel("\(strip.name) mute")
                .accessibilityIdentifier("mute.\(ref.key)")
            if ref.kind != .master {
                ToggleChip(title: "SOLO", isOn: store.isOn(ref, .solo), color: Theme.solo) { store.toggle(ref, .solo) }
                    .accessibilityLabel("\(strip.name) solo")
                    .accessibilityIdentifier("solo.\(ref.key)")
            }
            FaderControl(value: store.value(ref, faderRole), capColor: sofRole == nil ? Theme.faderCap : Theme.sends,
                         meter: .strip(strip), fine: store.fineMode, resetValue: store.zeroValue(ref, faderRole) ?? 90,
                         onChange: { store.set(ref, faderRole, $0) },
                         onTouch: { $0 ? store.beginTouch(ref, faderRole) : store.endTouch(ref, faderRole) })
                .id(faderRole)   // sends-on-faders flipping mid-drag gets a fresh fader, not the old role's start
                .padding(.top, 6)
                .accessibilityLabel("\(strip.name) fader")
                .accessibilityIdentifier("fader.\(ref.key)")
                .accessibilityValue(store.display(ref, faderRole))
            AssumedText(text: Self.faderText(store.display(ref, faderRole)), assumed: store.isAssumed(ref, faderRole),
                        font: .system(size: 12, weight: .semibold).monospacedDigit(),
                        color: sofRole != nil ? Color(hex: 0x5EEAD4) : (store.isOn(ref, .mute) ? Theme.text3 : Theme.text))
                .lineLimit(1)
                .minimumScaleFactor(0.7)
                .padding(.bottom, 4)
        }
        .padding(.horizontal, 4)
        .padding(.top, 4)
        .frame(width: 64)
        .background(isSelected ? Theme.raised : Theme.panel, in: RoundedRectangle(cornerRadius: 10))
        .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(isSelected ? Theme.text : .clear, lineWidth: 2))
        .overlay {
            if waiting && !isSelected {
                RoundedRectangle(cornerRadius: 10).strokeBorder(Theme.eq.opacity(0.7), style: StrokeStyle(lineWidth: 1.5, dash: [5, 4]))
            }
        }
    }

    private var nameTag: some View {
        Button { store.open(ref, section: .eq) } label: {
            VStack(alignment: .leading, spacing: 1) {
                HStack {
                    Text(Self.number(ref))
                    Spacer()
                    if strip.stereo { Text("ST") }
                }
                .font(.system(size: 9.5, weight: .bold))
                .lineLimit(1)
                .minimumScaleFactor(0.7)
                .opacity(0.8)
                Text(strip.name)
                    .font(.system(size: strip.name.count > 9 ? 10.5 : 12, weight: .heavy))
                    .lineLimit(2)
                    .minimumScaleFactor(0.8)
            }
            .padding(.horizontal, 5)
            .frame(maxWidth: .infinity, minHeight: 40, alignment: .leading)
            .foregroundStyle(Theme.channelText(strip.color))
            .background(Theme.channel(strip.color), in: RoundedRectangle(cornerRadius: 6))
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Open \(strip.name)" + (waiting ? ", waiting for MainStage to restart" : ""))
    }

    private func badge(_ letter: String, lit: Bool) -> some View {
        Button { store.open(ref, section: .dynamics) } label: {
            Text(letter).font(.system(size: 10, weight: .heavy))
                .frame(maxWidth: .infinity, minHeight: 20)
                .foregroundStyle(lit ? Theme.ground : Theme.text3)
                .background(lit ? Theme.dynamics : Theme.raised, in: RoundedRectangle(cornerRadius: 4))
        }
        .buttonStyle(.plain)
    }

    private var dynOn: Bool { store.isBound(ref, .dynOn) && store.isOn(ref, .dynOn) }
    private var compLit: Bool { dynOn && (Role["comp.thresh"].map { store.isBound(ref, $0) } ?? false) }
    private var gateLit: Bool {
        guard dynOn, let thr = Role["gate.thresh"], let range = Role["gate.range"], store.isBound(ref, thr) else { return false }
        // Lit when the expander/gate actually does something (range above 0).
        return (store.numeric(ref, range) ?? 1) > 0.05
    }

    private var insertsText: String {
        let pages = strip.processing.insertPages.sorted { $0.key < $1.key }.compactMap { strip.plugin(at: $0.value) }
        let processing = Set([strip.processing.eq, strip.processing.dynamics, strip.processing.trim].compactMap { $0 })
        let others = pages.isEmpty ? strip.plugins.filter { !processing.contains($0.position) && !["Gain", "MultiMeter"].contains($0.name) } : pages
        guard let first = others.first else { return "—" }
        return MixerStore.abbreviate(first.name) + (others.count > 1 ? " +\(others.count - 1)" : "")
    }

    private var panText: String {
        let v = store.value(ref, .pan)
        return v == 64 ? "C" : (v < 64 ? "L\(64 - v)" : "R\(v - 64)")
    }
}

/// Play / Stop for a strip's MainStage Playback (a pad or backing track). Until FOH Bridge knows which of Playback's
/// parameters is Play, it opens the one hand-made Assign & Map that teaches it.
struct PlaybackButton: View {
    @Environment(MixerStore.self) private var store
    let strip: Strip
    @State private var showSetup = false

    var body: some View {
        let learned = store.config.playbackPlayParameter != nil
        let playing = learned && store.isOn(strip.ref, .playbackPlay)
        Button {
            if learned { store.set(strip.ref, .playbackPlay, playing ? 0 : 127) } else { showSetup = true }
        } label: {
            HStack(spacing: 3) {
                Image(systemName: learned ? (playing ? "stop.fill" : "play.fill") : "wand.and.stars")
                    .font(.system(size: 9, weight: .bold))
                Text(learned ? (playing ? "STOP" : "PLAY") : "SET UP").font(.system(size: 9.5, weight: .heavy))
            }
            .frame(maxWidth: .infinity, minHeight: 20)
            .foregroundStyle(playing ? Theme.ground : Theme.text)
            .background(playing ? Theme.meterGreen : Theme.raised, in: RoundedRectangle(cornerRadius: 4))
            .overlay(RoundedRectangle(cornerRadius: 4).stroke(learned && store.isAssumed(strip.ref, .playbackPlay) ? Theme.text.opacity(0.6) : .clear,
                                                              style: StrokeStyle(lineWidth: 1, dash: [3, 2])))
        }
        .buttonStyle(.plain)
        .disabled(store.locked)
        .accessibilityLabel(learned ? "\(playing ? "Stop" : "Play") \(strip.name)" : "Set up \(strip.name) play")
        .accessibilityIdentifier("play.\(strip.ref.key)")
        .sheet(isPresented: $showSetup) { PlaybackSetupSheet(strip: strip) }
    }
}

/// The one hand-made Assign & Map that teaches FOH Bridge Playback's Play / Stop. Every other Playback gets it the
/// next time MainStage quits (the bridge writes it into the concert).
struct PlaybackSetupSheet: View {
    @Environment(MixerStore.self) private var store
    @Environment(\.dismiss) private var dismiss
    let strip: Strip

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Set up \(strip.name) Play").font(.system(size: 22, weight: .bold))
            Text("MainStage doesn't say which of Playback's parameters is Play, so map it once by hand. Its fader already works.")
                .foregroundStyle(Theme.text2)
            VStack(alignment: .leading, spacing: 10) {
                Text("1. In MainStage, select a patch with \(strip.name) and open its Playback plugin window.")
                Text("2. Click Assign & Map in MainStage's toolbar.")
                Text("3. Tap Send learn signal below.")
                Text("4. Click Playback's Play button. If MainStage doesn't take the click, open Edit mode › Assignments & Mappings, find the new FOH Global row and set its mapping to \(strip.name) › Playback › Play/Stop.")
                Text("5. Save the concert (⌘S). FOH Bridge learns it; the other patches get it the next time MainStage quits.")
            }
            .font(.system(size: 15))
            HStack {
                Button("Send learn signal") { store.sendPlaybackLearn(strip.ref) }
                    .buttonStyle(.borderedProminent)
                    .accessibilityIdentifier("play-learn")
                Spacer()
                Button("Done") { dismiss() }
            }
        }
        .padding(28)
        .frame(width: 520)
        .presentationDetents([.medium])
    }
}

/// Over a strip MainStage hasn't learned yet (it was added since the last MainStage update): its controls work once
/// MainStage has quit, so the bridge can write them into the concert, and reopened.
struct RestartMarker: View {
    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 6).fill(Theme.panel.opacity(0.92))
            VStack(spacing: 2) {
                Image(systemName: "arrow.clockwise").font(.system(size: 9, weight: .bold))
                Text("RESTART\nMAINSTAGE").font(.system(size: 7.5, weight: .heavy)).multilineTextAlignment(.center)
            }
            .foregroundStyle(Theme.eq)
        }
        .accessibilityHidden(true)
    }
}
