import AppKit
import SwiftUI

/// Which of a section's titles to suggest: with nothing typed, those repeated at least twice; with
/// text, every title containing it (letter case ignored); frequent first, at most `limit`. The
/// title already in the field is not offered again.
enum TitleSuggest {
    static let limit = 7

    static func of(_ titles: [TitleChoice], typed: String) -> [TitleChoice] {
        let query = typed.trimmingCharacters(in: .whitespacesAndNewlines)
        let shown = titles.filter { choice in
            query.isEmpty
                ? choice.count >= 2
                : choice.title.localizedCaseInsensitiveContains(query)
                    && choice.title.compare(query, options: .caseInsensitive) != .orderedSame
        }
        return Array(shown.prefix(limit))
    }
}

/// A one-line AppKit field: focus, typing, Return and leaving it are reported; Esc is PanelKeys'.
struct TitleTextField: NSViewRepresentable {
    let text: String
    let placeholder: String
    var focused = false  // take focus when shown, the text selected
    var inline: NSFont?  // edit in place: no bezel, this font, so the row keeps its height
    let onFocus: () -> Void
    let onChange: (String) -> Void
    let onEnd: () -> Void  // Return or focus elsewhere

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    func makeNSView(context: Context) -> FocusField {
        let field = FocusField(string: text)
        field.placeholderString = placeholder
        field.setAccessibilityLabel(placeholder)
        field.delegate = context.coordinator
        if let font = inline {
            field.isBordered = false
            field.drawsBackground = false
            field.font = font
            field.focusRingType = .none
        } else {
            field.bezelStyle = .roundedBezel
        }
        field.lineBreakMode = .byTruncatingTail
        field.usesSingleLineMode = true
        field.cell?.isScrollable = true
        field.onFocus = { context.coordinator.parent.onFocus() }
        if focused {
            DispatchQueue.main.async {  // once it is in the window
                if field.window?.makeFirstResponder(field) == true { field.currentEditor()?.selectAll(nil) }
            }
        }
        return field
    }

    func updateNSView(_ field: FocusField, context: Context) {
        context.coordinator.parent = self
        if field.currentEditor() == nil, field.stringValue != text { field.stringValue = text }
        if field.placeholderString != placeholder { field.placeholderString = placeholder }
    }

    final class FocusField: NSTextField {
        var onFocus: () -> Void = {}

        override func becomeFirstResponder() -> Bool {
            let became = super.becomeFirstResponder()
            if became { onFocus() }
            return became
        }
    }

    @MainActor final class Coordinator: NSObject, NSTextFieldDelegate {
        var parent: TitleTextField
        init(_ parent: TitleTextField) { self.parent = parent }

        func controlTextDidChange(_ note: Notification) {
            if let field = note.object as? NSTextField { parent.onChange(field.stringValue) }
        }

        func controlTextDidEndEditing(_ note: Notification) { parent.onEnd() }

        func control(_ control: NSControl, textView: NSTextView, doCommandBy selector: Selector) -> Bool {
            guard selector == #selector(NSResponder.insertNewline(_:)) else { return false }
            control.window?.makeFirstResponder(nil)  // ends editing: onEnd saves
            return true
        }
    }
}

/// The bounds of the title field being edited: the panel's suggestion list hangs from it.
struct EditedField: PreferenceKey {
    static let defaultValue: Anchor<CGRect>? = nil

    static func reduce(value: inout Anchor<CGRect>?, nextValue: () -> Anchor<CGRect>?) {
        value = value ?? nextValue()
    }
}

/// The panel's Title row: a light field (empty — the model names the recording) with room for
/// its clear button kept always, so the field never changes width; its suggestions are the
/// panel's (SuggestionOverlay), over everything, nothing moves.
struct TitleRow: View {
    let field: TitleField
    let store: Store

    var body: some View {
        let shown = store.shownTitle(field)
        let editing = store.titleField == field
        HStack(spacing: 8) {
            Image(systemName: "character.cursor.ibeam")
                .foregroundStyle(.secondary)
                .frame(width: Metrics.glyph)
                .accessibilityHidden(true)
            HStack(spacing: 4) {
                TitleTextField(
                    text: shown, placeholder: field.placeholder, inline: .systemFont(ofSize: 13),
                    onFocus: { store.beginTitle(field) },
                    onChange: { store.titleDraft = $0 },
                    onEnd: { store.commitTitle(field) })
                Button {
                    store.clearTitle(field)
                } label: {
                    Image(systemName: "xmark.circle.fill").foregroundStyle(.tertiary)
                }
                .buttonStyle(.plain)
                .opacity(shown.isEmpty ? 0 : 1)
                .disabled(shown.isEmpty)
                .help(L("Clear title"))
                .accessibilityLabel(L("Clear title"))
                .accessibilityHidden(shown.isEmpty)
            }
            .padding(.leading, 6)
            .padding(.trailing, 4)
            .frame(height: 24)
            .background(Color.primary.opacity(editing ? 0.04 : 0.06), in: .rect(cornerRadius: 6))
            .overlay {
                RoundedRectangle(cornerRadius: 6)
                    .strokeBorder(editing ? Color.accentColor.opacity(0.7) : .clear, lineWidth: 1)
            }
            .anchorPreference(key: EditedField.self, value: .bounds) { editing ? $0 : nil }
        }
        .frame(height: 28)
    }
}

/// The suggestions of the title being edited, over the whole panel: under the field, or above it
/// when there is no room below; picking one saves it. Nothing in the panel moves for them.
struct SuggestionOverlay: View {
    let store: Store
    let field: CGRect
    let room: CGSize

    var body: some View {
        let (choices, pick) = suggestions
        if !choices.isEmpty {
            let height = CGFloat(choices.count) * SuggestionList.row + 8
            let below = field.maxY + 4 + height <= room.height - 4
            SuggestionList(choices: choices, pick: pick)
                .frame(width: max(field.width, 200))
                .offset(x: field.minX, y: below ? field.maxY + 4 : max(4, field.minY - 4 - height))
                .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: {
                    store.suggestionsFrame = $0  // where it is drawn, the offset included
                }
                .onDisappear { store.suggestionsFrame = nil }
        }
    }

    private var suggestions: ([TitleChoice], (String) -> Void) {
        if let target = store.renameTarget, store.renaming != nil {
            let draft = store.renameDraft
            let typed = draft == target.original ? "" : draft
            return (
                TitleSuggest.of(store.titles(section: target.section), typed: typed),
                { store.commitRename(title: $0) }
            )
        }
        if let edited = store.titleField {
            let typed = store.shownTitle(edited) == (store.titlePending ?? edited.value)
                ? "" : store.shownTitle(edited)
            return (
                TitleSuggest.of(store.titles(section: edited.section), typed: typed),
                { store.pickTitle(edited, $0) }
            )
        }
        return ([], { _ in })
    }
}

/// Titles dropping down under a field: a click takes one; the count is how many recordings carry it.
struct SuggestionList: View {
    static let row: CGFloat = 26
    let choices: [TitleChoice]
    let pick: (String) -> Void

    var body: some View {
        VStack(spacing: 0) {
            ForEach(choices) { choice in
                Button {
                    pick(choice.title)
                } label: {
                    HStack(spacing: 8) {
                        Text(choice.title).lineLimit(1).truncationMode(.tail)
                        Spacer(minLength: 8)
                        Text(String(choice.count)).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                    }
                    .padding(.horizontal, 8)
                    .frame(height: Self.row)
                    .contentShape(.rect)
                }
                .buttonStyle(HoverFillStyle())
                .accessibilityLabel(choice.title)
            }
        }
        .padding(4)
        .background(.regularMaterial, in: .rect(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Color.primary.opacity(0.12)))
        .shadow(color: .black.opacity(0.25), radius: 8, y: 3)
    }
}

/// A title edited in place (a card, the opened recording): the field takes the title's line in
/// its own font, so the row keeps its height; the section's titles are the panel's
/// SuggestionOverlay. Return or a click on a title saves, Esc cancels.
struct InlineTitleEditor: View {
    let font: NSFont
    let store: Store

    var body: some View {
        TitleTextField(
            text: store.renameDraft, placeholder: L("Recording title"), focused: true, inline: font,
            onFocus: {},
            onChange: { store.renameDraft = $0 },
            onEnd: { store.commitRename() })
            .padding(.horizontal, -2)  // the field's own inset: the text stays where the title was
            .background(Color.accentColor.opacity(0.12), in: .rect(cornerRadius: 4))
            .anchorPreference(key: EditedField.self, value: .bounds) { $0 }
    }
}
