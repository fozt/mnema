import AppKit
import Carbon.HIToolbox

/// A key in the panel and what to do with it. Shortcuts match the physical key (keyCode): in the
/// Russian layout ⌘F arrives as a Cyrillic letter.
enum PanelKey: Equatable {
    case escape  // clear search, close it, close the panel
    case find  // ⌘F
    case settings  // ⌘,
    case quit  // ⌘Q
    case type(String)  // a letter without ⌘⌃⌥ outside a text field: starts a search with it
    case pass

    enum Result: Equatable {
        case handled, closePanel, pass
    }

    /// editing: focus is in a text field, so letters go there, not to a new search.
    static func of(
        keyCode: UInt16, characters: String?, modifiers: NSEvent.ModifierFlags, editing: Bool
    ) -> PanelKey {
        let mods = modifiers.intersection([.command, .control, .option, .shift])
        if Int(keyCode) == kVK_Escape { return .escape }
        if mods == .command {
            switch Int(keyCode) {
            case kVK_ANSI_F: return .find
            case kVK_ANSI_Comma: return .settings
            case kVK_ANSI_Q: return .quit
            default: return .pass
            }
        }
        guard !editing, mods.isDisjoint(with: [.command, .control, .option]),
            let text = characters, text.count == 1, let scalar = text.unicodeScalars.first,
            !CharacterSet.controlCharacters.contains(scalar),
            !CharacterSet.whitespacesAndNewlines.contains(scalar),
            !(0xF700...0xF8FF).contains(scalar.value)  // arrows and function keys
        else { return .pass }
        return .type(text)
    }
}

/// Keys of the open panel through one local NSEvent monitor: onExitCommand needs focus, menu item
/// shortcuts work only while the menu is closed, and a menu bar app has no main menu.
@MainActor
final class PanelKeys {
    weak var window: NSWindow?  // the panel window (WindowReader); other windows are left alone
    private var monitor: Any?
    private var clicks: Any?

    /// A MenuBarExtra window grows by itself but never shrinks: when a filter leaves fewer
    /// recordings, the window is fitted to the panel with its top kept at the menu bar.
    func fit(height: CGFloat) {
        DispatchQueue.main.async { [weak self] in
            guard let window = self?.window, height > 0 else { return }
            let content = window.contentRect(forFrameRect: window.frame)
            guard abs(content.height - height) > 0.5 else { return }
            var frame = window.frameRect(forContentRect: NSRect(
                x: content.minX, y: content.maxY - height, width: content.width, height: height))
            frame.origin.y = window.frame.maxY - frame.height
            window.setFrame(frame, display: true)
        }
    }

    func install(store: Store) {
        remove()
        monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self, weak store] event in
            let (code, characters, modifiers, number) = (
                event.keyCode, event.characters, event.modifierFlags, event.windowNumber
            )
            let result = MainActor.assumeIsolated { () -> PanelKey.Result in
                guard let self, let store, let window = self.window, window.windowNumber == number else {
                    return .pass
                }
                let key = PanelKey.of(
                    keyCode: code, characters: characters, modifiers: modifiers,
                    editing: window.firstResponder is NSText)
                let result = store.press(key)
                if result == .closePanel { window.close() }
                return result
            }
            return result == .pass ? event : nil
        }
        // a click outside the title being edited ends the edit (what was typed is kept); a click
        // on one of its suggestions picks it
        clicks = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) {
            [weak self, weak store] event in
            let picked = MainActor.assumeIsolated { () -> Bool in
                guard let self, let store, let window = self.window, event.window === window,
                    store.titleEditing || store.renaming != nil
                else { return false }
                let point = Self.topLeft(event, window)
                if event.type == .leftMouseDown, store.pickSuggestion(at: point) {
                    window.makeFirstResponder(nil)
                    return true
                }
                if Self.inEditedField(event, window) || store.inSuggestions(point) { return false }
                window.makeFirstResponder(nil)
                return false
            }
            return picked ? nil : event
        }
    }

    func remove() {
        if let monitor { NSEvent.removeMonitor(monitor) }
        if let clicks { NSEvent.removeMonitor(clicks) }
        monitor = nil
        clicks = nil
    }

    /// The click lands in the text field that has the keyboard (its field editor's owner).
    private static func inEditedField(_ event: NSEvent, _ window: NSWindow) -> Bool {
        guard let editor = window.firstResponder as? NSTextView,
            let field = editor.delegate as? NSView,
            let content = window.contentView,
            let hit = content.hitTest(content.superview?.convert(event.locationInWindow, from: nil) ?? .zero)
        else { return false }
        return hit === field || hit.isDescendant(of: field)
    }

    /// The click point from the top left of the window's content, as SwiftUI's global frames.
    private static func topLeft(_ event: NSEvent, _ window: NSWindow) -> CGPoint {
        let height = window.contentView?.bounds.height ?? 0
        return CGPoint(x: event.locationInWindow.x, y: height - event.locationInWindow.y)
    }
}
