import AppKit
import Foundation
import Observation
import SwiftUI

/// App state on the main thread: the latest model from the engine and the way back to it.
/// Views read `panel` and call `send`/`answer`; the engine bridge (AppDelegate) sets `sink`.
/// View state that does not come from the engine lives here too: `@State` does not build without
/// Xcode (see tests/test_bar_protocol.py).
@MainActor @Observable
final class Store {
    var panel: PanelModel? {
        didSet {
            // the engine has the sent title: the field shows the engine's value again
            let value = panel?.idle?.title?.value ?? panel?.recording?.title?.value
            if titlePending != nil, value == titlePending { titlePending = nil }
            if let selected = recordingSection, !librarySections.contains(selected) {
                recordingSection = nil
            }
        }
    }
    var engineDown = false  // the engine is not running or crashed
    var outdated = false  // the engine protocol is newer than the app
    private(set) var inserted = true  // menu bar icon shown (MenuBarExtra isInserted)
    var settingsTab = "record"
    var settingsRequests = 0  // bumped on every SettingsMsg; the panel opens the window
    var recordingQuery = ""
    var recordingSection: String? {  // nil is all; an empty string is the root
        didSet { if recordingSection != oldValue { panelHeight = nil } }  // fitted to the section anew
    }
    /// The panel's height while it is open: typing, suggestions and moving between the feed and
    /// a recording do not resize the window; nil until the feed is first laid out.
    var panelHeight: CGFloat?
    var searching = false  // the list header turned into a search field
    var listHeightLock: CGFloat?  // list height frozen while searching so the window does not jump
    var form: LiveForm?  // the open form window (a sheet over settings)
    var titleDraft: String?  // typed in the panel's title field; nil: the engine's value
    var titlePending: String?  // sent to the engine, shown until its state carries it
    var titleField: TitleField?  // the title field being edited: its suggestions show
    var renaming: String?  // the id of the recording whose title is edited in place
    var renameDraft = ""
    var renameTarget: RenameTarget?  // the key, title and section of that recording
    @ObservationIgnored var suggestionsFrame: CGRect?  // the suggestion list in the window
    var formID: Int?  // the window id until onDismiss, when `form` is already nil

    @ObservationIgnored var listHeight: CGFloat = 0  // the last shown list height
    @ObservationIgnored private var measured: CGFloat = 0  // the panel's last natural height
    @ObservationIgnored let keys = PanelKeys()
    @ObservationIgnored var sink: (Incoming) -> Void = { _ in }
    @ObservationIgnored var onRestart: () -> Void = {}
    @ObservationIgnored var onOpenLog: () -> Void = {}
    @ObservationIgnored var onTerminate: () -> Void = { NSApp.terminate(nil) }

    init(panel: PanelModel? = nil) {
        self.panel = panel
    }

    /// isInserted for MenuBarExtra. SwiftUI writes the unchanged value back too and @Observable
    /// reports every write, so App.body re-evaluated in a loop and the app hung.
    var insertedBinding: Binding<Bool> {
        Binding(get: { self.inserted }, set: { self.showIcon($0) })
    }

    func showIcon(_ shown: Bool = true) {
        if inserted != shown { inserted = shown }
    }

    /// A press elsewhere in the panel ends an edit first: what was typed is kept, the list closes.
    func send(_ key: String) {
        if titleEditing || renaming != nil { keys.window?.makeFirstResponder(nil) }
        sink(.action(key: key))
    }
    func send(_ key: String, value: String) { sink(.action(key: key, value: value)) }

    var titleEditing: Bool { titleField != nil }

    func inSuggestions(_ point: CGPoint) -> Bool { suggestionsFrame?.contains(point) ?? false }

    /// The suggestions of the title being edited and what picking one does.
    func suggestions() -> ([TitleChoice], (String) -> Void) {
        if let target = renameTarget, renaming != nil {
            let typed = renameDraft == target.original ? "" : renameDraft
            let choices =
                target.names.map { TitleSuggest.of($0, typed: typed, atLeast: 1) }
                ?? TitleSuggest.of(titles(section: target.section), typed: typed)
            return (
                choices,
                { self.commitRename(title: $0) }
            )
        }
        if let edited = titleField {
            let typed = shownTitle(edited) == (titlePending ?? edited.value) ? "" : shownTitle(edited)
            return (
                TitleSuggest.of(titles(section: edited.section), typed: typed),
                { self.pickTitle(edited, $0) }
            )
        }
        return ([], { _ in })
    }

    /// The panel's height for this opening: the feed as laid out, at least `Metrics.minPanel` with
    /// recordings, so a recording's summary has room on the same height.
    func lockHeight(_ height: CGFloat) {
        guard panelHeight == nil, height > 0 else { return }
        measured = height
        // on the next turn, when the feed has measured its cards: the height it settled on
        DispatchQueue.main.async { [weak self] in
            guard let self, self.panelHeight == nil, let panel = self.panel, panel.view == nil,
                !self.hasRecords || self.listHeight > 0
            else { return }
            let screen = NSScreen.main?.visibleFrame.height ?? 800
            let least = self.hasRecords ? Metrics.minPanel : self.measured
            self.panelHeight = min(max(self.measured, least), screen - 48)
        }
    }

    /// The section's titles for suggestions, frequent first.
    func titles(section: String) -> [TitleChoice] {
        panel?.titles.first { $0.section == section }?.titles ?? []
    }

    // ── the title field: the next recording or the one being made ──

    func beginTitle(_ field: TitleField) {
        if renaming != nil { commitRename() }  // one title is edited at a time
        if titleDraft == nil { titleDraft = titlePending ?? field.value }
        titleField = field
    }

    /// The title the field shows: what is typed, else what was sent, else the engine's.
    func shownTitle(_ field: TitleField) -> String { titleDraft ?? titlePending ?? field.value }

    /// The field lost focus. During a press (on a suggestion, say) the edit ends only after the
    /// release, so the list stays and the suggestion's button gets the click.
    func endTitle(_ field: TitleField) {
        whenReleased { [weak self] in self?.commitTitle(field) }
    }

    func endRename() {
        whenReleased { [weak self] in self?.commitRename() }
    }

    @ObservationIgnored var mousePressed: () -> Bool = { NSEvent.pressedMouseButtons & 1 != 0 }
    @ObservationIgnored var afterRelease: (@escaping () -> Void) -> Void = Store.afterMouseUp

    private func whenReleased(_ run: @escaping () -> Void) {
        if mousePressed() { afterRelease(run) } else { run() }
    }

    /// Runs once the button is up and the release has reached its view.
    private static func afterMouseUp(_ run: @escaping () -> Void) {
        var monitor: Any?
        monitor = NSEvent.addLocalMonitorForEvents(matching: .leftMouseUp) { event in
            if let monitor { NSEvent.removeMonitor(monitor) }
            monitor = nil
            DispatchQueue.main.async { run() }
            return event
        }
    }

    /// Return or focus elsewhere: the typed title goes to the engine; Esc cleared the draft first.
    func commitTitle(_ field: TitleField) {
        titleField = nil
        guard let draft = titleDraft else { return }
        titleDraft = nil
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        setTitle(field, text)
    }

    func pickTitle(_ field: TitleField, _ title: String) {
        titleDraft = nil
        titleField = nil
        setTitle(field, title)
        keys.window?.makeFirstResponder(nil)
    }

    func clearTitle(_ field: TitleField) {
        titleDraft = nil
        setTitle(field, "")
    }

    private func setTitle(_ field: TitleField, _ text: String) {
        guard text != (titlePending ?? field.value) else { return }
        titlePending = text
        send(field.key, value: text)
    }

    func cancelTitle() {
        titleDraft = nil
        titleField = nil
        keys.window?.makeFirstResponder(nil)
    }

    // ── a title edited in place: a card or the opened recording ──

    func beginRename(_ target: RenameTarget) {
        if titleEditing || renaming != nil { keys.window?.makeFirstResponder(nil) }  // one at a time
        renaming = target.id
        renameTarget = target
        renameDraft = target.original
    }

    /// Return, focus elsewhere or a picked title: an emptied or unchanged title renames nothing.
    func commitRename(title: String? = nil) {
        guard renaming != nil, let target = renameTarget else { return }
        renaming = nil
        renameTarget = nil
        let text = (title ?? renameDraft).trimmingCharacters(in: .whitespacesAndNewlines)
        if !text.isEmpty, text != target.original { send(target.key, value: text) }
    }

    func cancelRename() {
        renaming = nil
        renameTarget = nil
    }
    func answer(_ id: Int, _ value: JSONValue) { sink(.answer(id: id, value: value)) }
    /// The panel opened or closed: panel keys work only while it is visible; on close the search
    /// closes and the selected section stays.
    func panelVisible(_ open: Bool) {
        sink(.panel(open: open))
        if open {
            keys.install(store: self)
        } else {
            keys.remove()
            closeSearch()
            panelHeight = nil  // the next opening fits the feed anew
        }
    }

    /// Opens settings through the panel (only a view has openSettings).
    func openSettings() { settingsRequests += 1 }

    var hasRecords: Bool { !(panel?.cards.isEmpty ?? true) }

    /// Search by title: the list header becomes a field and the list height freezes.
    func openSearch() {
        guard hasRecords, !searching else { return }
        listHeightLock = listHeight > 0 ? listHeight : nil
        searching = true
    }

    func closeSearch() {
        searching = false
        recordingQuery = ""
        listHeightLock = nil
    }

    /// Return in the search field opens the first match in the panel.
    func openFirstMatch() {
        if let key = libraryCards.first?.openKey { send(key) }
    }

    /// A panel key (PanelKeys). Esc clears the search, then closes it, then closes the panel.
    func press(_ key: PanelKey) -> PanelKey.Result {
        switch key {
        case .escape:  // an edit first, then the opened recording, then the search
            if renaming != nil {
                cancelRename()
                return .handled
            }
            if titleEditing {
                cancelTitle()
                return .handled
            }
            if let view = panel?.view {
                send(view.back.key)
                return .handled
            }
            guard searching else { return .closePanel }
            if recordingQuery.isEmpty { closeSearch() } else { recordingQuery = "" }
        case .find:
            openSearch()
        case .settings:
            openSettings()
        case .quit:  // with no engine to answer quit, quit directly
            if engineDown || outdated { onTerminate() } else { send("quit") }
        case .type(let text):
            guard hasRecords, panel?.view == nil else { return .pass }
            openSearch()
            recordingQuery += text
        case .pass:
            return .pass
        }
        return .handled
    }
    func restartEngine() { onRestart() }

    /// SettingsMsg: settings on `tab`; only a view has openSettings, so the panel calls it.
    func showSettings(_ tab: String) {
        settingsTab = tab
        settingsRequests += 1
    }
    func openLog() { onOpenLog() }

    var librarySections: [String] {
        guard let panel else { return [] }
        return Set(panel.sections + panel.cards.map { $0.section }).sorted()
    }

    /// The section selected in the list filter; search looks only there.
    var shownSection: String? { recordingSection }

    /// Search field placeholder: the field covers the filter, so it names the section.
    var searchPrompt: String {
        guard let section = recordingSection else { return L("Search by title") }
        return L("Search in “{name}”", ["name": section.isEmpty ? L("No section") : section])
    }

    /// Recordings as one feed by date: search matches titles only; a section selected in the filter
    /// limits the list to it (panel.visible_cards).
    var libraryCards: [Card] {
        guard let panel else { return [] }
        let query = recordingQuery.trimmingCharacters(in: .whitespacesAndNewlines)
        let selected = shownSection
        return panel.cards.filter {
            (selected == nil || $0.section == selected)
                && (query.isEmpty || $0.title.localizedCaseInsensitiveContains(query))
        }
    }

    /// The overview of the section the feed is limited to; not among search results.
    var overview: OverviewRow? {
        guard let section = shownSection, recordingQuery.isEmpty else { return nil }
        return panel?.overviews.first { $0.section == section }
    }

    /// Date and length; in the all-sections feed also the recording's section (panel.card_subtitle).
    func subtitle(_ card: Card) -> String {
        let section = shownSection == nil ? card.section : ""
        return [card.subtitle, section].filter { !$0.isEmpty }.joined(separator: " · ")
    }

    /// AskMsg(form): a previous open form is answered with null.
    func openForm(_ id: Int, _ ask: FormAsk) {
        if let formID { answer(formID, .null) }
        form = LiveForm(id: id, ask: ask)
        formID = id
        // the form sheet lives over the settings window, which is not open yet when the form comes
        // from the panel (Connect… on a notice); without this it never appeared
        if !SettingsWindow.isOpen { openSettings() }
    }

    /// FormMsg: a new form state; nil means the engine closed it (saved).
    func updateForm(_ id: Int, _ ask: FormAsk?) {
        guard let form, form.id == id else { return }
        if let ask { form.apply(ask) } else { self.form = nil }
    }

    func formEvent(_ op: String) {
        if let form { sink(form.nextEvent(op)) }
    }

    /// The sheet closed: answer null. If a new form replaced it, openForm already answered.
    func formDismissed() {
        guard form == nil, let id = formID else { return }
        formID = nil
        answer(id, .null)
    }
}

/// A form window: what the user typed per field (secrets live only here) and the engine's latest
/// state. Engine replies keep typed values, except fields in `clear` of a check result.
@MainActor @Observable
final class LiveForm: Identifiable {
    let id: Int
    var ask: FormAsk
    var values: [String: String]
    private(set) var lastSent = 0

    init(id: Int, ask: FormAsk) {
        self.id = id
        self.ask = ask
        values = Self.values(ask, keeping: [:], clearing: [])
    }

    /// Fields on screen: one tied to a choice only while it is the chosen one. Values of the others
    /// stay and are sent too.
    var shownFields: [FormField] {
        ask.fields.filter { $0.shownBy.isEmpty || values[$0.shownBy] == $0.id }
    }

    func nextEvent(_ op: String) -> Incoming {
        lastSent += 1
        return .formEvent(id: id, rev: lastSent, op: op, values: values)
    }

    func apply(_ new: FormAsk) {
        guard new.rev >= lastSent else { return }  // a reply to an event that newer ones superseded
        if !new.error.isEmpty, new.error != ask.error {  // VoiceOver announces the red error line
            AccessibilityNotification.Announcement(new.error).post()
        }
        // apply `clear` only to a check result: the engine builds the "Checking…" state from the
        // previous one, and its `clear` would erase a key typed after a refusal
        values = Self.values(new, keeping: values, clearing: new.busy.isEmpty ? new.clear : [])
        ask = new
    }

    /// Field values for a state: typed values stay; a missing field has no value; a new field, a
    /// cleared one, or a choice whose old option is gone gets empty or the checked option.
    private static func values(
        _ ask: FormAsk, keeping typed: [String: String], clearing: [String]
    ) -> [String: String] {
        var result: [String: String] = [:]
        for field in ask.fields where result[field.id] == nil {
            let kept = clearing.contains(field.id) ? nil : typed[field.id]
            result[field.id] = kept.flatMap { field.accepts($0) ? $0 : nil } ?? field.initial
        }
        return result
    }
}

extension FormField {
    /// A new field's value: the checked option for a choice, the given text, empty for a secret.
    var initial: String {
        switch kind {
        case .choice: choices.first(where: \.checked)?.key ?? ""
        case .text, .line: value
        case .secret: ""
        }
    }

    /// Whether a previously typed value still fits: for a choice, only a listed option.
    func accepts(_ value: String) -> Bool {
        kind != .choice || choices.contains { $0.key == value }
    }
}

/// A recording whose title is edited in place: its rename key, the title it starts with, the
/// section whose titles are suggested.
struct RenameTarget: Equatable {
    let id: String
    let key: String
    let original: String
    let section: String
    var names: [TitleChoice]?  // a speaker is named: suggest people, not the section's titles
}
