import AppKit
import SwiftUI

/// A recording opened from the feed, in place of the panel: back to the feed and its menu on top,
/// the title (the pencil edits it in place), date · length · section, the whole summary by
/// points, then Copy and the engine's buttons.
struct RecordScreen: View {
    let view: RecordView
    let store: Store
    @StateObject private var heights = PanelHeights()
    @StateObject private var copied = Hover()  // "Copied" for a moment after Copy

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 4) {
                Button {
                    store.send(view.back.key)
                } label: {
                    HStack(spacing: 2) {
                        Image(systemName: "chevron.left").font(.system(size: 11, weight: .semibold))
                        Text(view.back.title)
                    }
                    .foregroundStyle(.tint)
                    .padding(.horizontal, 6)
                    .frame(height: 28)
                }
                .buttonStyle(HoverFillStyle())
                Spacer(minLength: 8)
                if !view.menu.isEmpty {
                    Menu {
                        MenuItems(items: view.menu, renameKey: view.renameKey, store: store) { rename() }
                    } label: {
                        HoverFill {
                            Image(systemName: "ellipsis.circle")
                                .font(.system(size: Metrics.icon))
                                .foregroundStyle(.secondary)
                                .frame(width: Metrics.target, height: Metrics.target)
                        }
                    }
                    .menuStyle(.button)
                    .buttonStyle(.plain)
                    .menuIndicator(.hidden)
                    .fixedSize()
                    .help(L("More"))
                    .accessibilityLabel(L("More"))
                }
            }
            .padding(.leading, Metrics.rowInset)
            .padding(.trailing, Metrics.iconInset)
            VStack(alignment: .leading, spacing: 2) {
                if store.renaming == view.id, view.renameKey != nil {
                    InlineTitleEditor(font: .systemFont(ofSize: 15, weight: .semibold), store: store)
                } else {
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Text(view.title)
                            .font(.system(size: 15, weight: .semibold))
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityAddTraits(.isHeader)
                        if view.renameKey != nil {
                            Button { rename() } label: {
                                Image(systemName: "pencil").foregroundStyle(.secondary)
                            }
                            .buttonStyle(.plain)
                            .help(L("Rename"))
                            .accessibilityLabel(L("Rename"))
                        }
                    }
                }
                if !view.subtitle.isEmpty {
                    Text(view.subtitle)
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }
            .padding(.horizontal, Metrics.inset)
            .padding(.top, 6)
            .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { heights.chrome = $0 + 120 }
            .zIndex(1)  // the title's suggestions drop over the summary
            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    if !view.detail.isEmpty {
                        HStack(spacing: 4) {
                            if view.detailWarn { WarnMark() }
                            Text(view.detail).foregroundStyle(view.detailWarn ? .primary : .secondary)
                        }
                    }
                    if view.busy { ProgressBar(value: view.progress).accessibilityHidden(true) }
                    ForEach(Array(view.lines.enumerated()), id: \.offset) { _, line in
                        SummaryRow(line: line)
                    }
                    if !view.speakers.isEmpty { SpeakerList(view: view, store: store) }
                }
                .textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, Metrics.inset)
                .padding(.vertical, 10)
                .padding(.bottom, 8)
                .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { heights.content = $0 }
            }
            .frame(height: store.panelHeight == nil ? height : nil)
            .frame(maxHeight: .infinity, alignment: .top)
            .mask {  // the text fades out at the bottom edge instead of being cut by the divider
                VStack(spacing: 0) {
                    Color.black
                    LinearGradient(colors: [.black, .clear], startPoint: .top, endPoint: .bottom)
                        .frame(height: 16)
                }
            }
            Divider().padding(.horizontal, Metrics.inset)
            HStack(spacing: 8) {
                if !view.copyTitle.isEmpty {
                    Button(copied.on ? L("Copied") : view.copyTitle) { copy() }
                        .buttonStyle(ActionButtonStyle())
                }
                ForEach(view.buttons) { button in
                    Button(button.title) { store.send(button.key) }
                        .buttonStyle(ActionButtonStyle())
                        .disabled(!button.enabled)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, Metrics.inset)
            .padding(.top, 10)
        }
        .padding(.top, 8)
        .padding(.bottom, 10)
        .frame(maxHeight: .infinity, alignment: .top)
    }

    private var section: String {
        store.panel?.cards.first { $0.id == view.id }?.section ?? ""
    }

    private var height: CGFloat {
        let screen = NSScreen.main?.visibleFrame.height ?? 800
        return ListHeight.of(content: heights.content, chrome: heights.chrome, screen: screen, lock: nil)
    }

    private func rename() {
        guard let key = view.renameKey else { return }
        store.beginRename(RenameTarget(id: view.id, key: key, original: view.titleValue, section: section))
    }

    private func copy() {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(view.text, forType: .string)
        copied.on = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { copied.on = false }
    }
}

/// Who talked, under the summary: a click on the name gives or changes it, the play button lets
/// hear the voice.
private struct SpeakerList: View {
    let view: RecordView
    let store: Store
    @StateObject private var voice = VoicePlayer()

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(L("Speakers"))
                .fontWeight(.medium)
                .accessibilityAddTraits(.isHeader)
                .padding(.top, 14)
                .padding(.bottom, 2)
            ForEach(view.speakers) { person in
                HStack(spacing: 6) {
                    play(person)
                    if store.renaming == person.id {
                        InlineTitleEditor(font: .systemFont(ofSize: 13), store: store, placeholder: L("Name"))
                    } else {
                        Button { edit(person) } label: {
                            HStack(spacing: 6) {
                                Text(person.title)
                                    .foregroundStyle(person.name.isEmpty ? .secondary : .primary)
                                    .lineLimit(1)
                                Image(systemName: "pencil").font(.caption).foregroundStyle(.tertiary)
                                Spacer(minLength: 0)
                            }
                            .contentShape(.rect)
                        }
                        .buttonStyle(.plain)
                        .help(L("Name"))
                        .accessibilityLabel(person.title)
                        .accessibilityHint(L("Name"))
                    }
                }
                .frame(height: 24)
            }
        }
        .onDisappear { voice.stop() }
        .onChange(of: view.id) { voice.stop() }
        .onChange(of: view.speakers) { if view.speakers.allSatisfy({ $0.sample == nil }) { voice.stop() } }
    }

    @ViewBuilder private func play(_ person: SpeakerRow) -> some View {
        if let sample = person.sample {
            let playing = voice.playing == sample
            Button { voice.toggle(sample) } label: {
                Image(systemName: playing ? "stop.circle.fill" : "play.circle.fill")
                    .font(.system(size: 16))
                    .foregroundStyle(.tint)
            }
            .buttonStyle(.plain)
            .help(playing ? L("Stop") : L("Listen"))
            .accessibilityLabel(playing ? L("Stop") : L("Listen"))
        }
    }

    private func edit(_ person: SpeakerRow) {
        store.beginRename(
            RenameTarget(id: person.id, key: person.key, original: person.name, section: "", names: view.names))
    }
}

/// A summary line: a paragraph, a point with its time before it, a point under a point.
private struct SummaryRow: View {
    let line: SummaryLine

    var body: some View {
        switch line.kind {
        case .head:
            Text(line.text)
                .font(.system(size: 13, weight: .semibold))
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityAddTraits(.isHeader)
                .padding(.top, 14)
        case .text:
            Text(line.text).fixedSize(horizontal: false, vertical: true)
        case .point:
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                if !line.at.isEmpty {
                    Text(line.at).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                }
                Text(line.text).fontWeight(.medium).fixedSize(horizontal: false, vertical: true)
            }
            .padding(.top, 8)  // with the stack's 6: about 14 between topics
        case .sub:
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text("•").foregroundStyle(.tertiary)
                Text(line.text).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            }
            .padding(.leading, 4)
        }
    }
}

/// A recording's menu (the card's context menu and the opened recording's More): submenus with
/// a checked option, dividers, destructive items; the rename item edits the title in place.
struct MenuItems: View {
    let items: [ButtonModel]
    let renameKey: String?
    let store: Store
    let rename: () -> Void

    var body: some View {
        ForEach(items) { item in
            if item.divider { Divider() }
            if !item.children.isEmpty {
                Menu(item.title) {  // Move to section: the recording's section is checked
                    ForEach(item.children) { child in
                        if child.divider { Divider() }  // Language, Move to section
                        if let checked = child.checked {
                            Toggle(child.title, isOn: Binding(get: { checked }, set: { _ in store.send(child.key) }))
                                .disabled(!child.enabled)
                        } else {
                            Button(child.title) { store.send(child.key) }.disabled(!child.enabled)
                        }
                    }
                }
                .disabled(!item.enabled)
            } else if item.key == renameKey {
                Button(item.title) { rename() }.disabled(!item.enabled)
            } else {
                Button(item.title, role: item.role == .destructive ? .destructive : nil) {
                    store.send(item.key)
                }
                .disabled(!item.enabled)
            }
        }
    }
}

/// The buttons under a summary: 24 pt, a light fill, like the panel's other actions.
private struct ActionButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var enabled

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.callout)
            .padding(.horizontal, 10)
            .frame(height: 24)
            .background(
                Color.primary.opacity(configuration.isPressed ? 0.16 : 0.08), in: .rect(cornerRadius: 6))
            .opacity(enabled ? 1 : 0.5)
    }
}
