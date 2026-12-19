import AppKit

/// The items of More (the panel's ⋯) after Settings…: the engine's footer with Delete audio…
/// before its first divider.
enum MoreItems {
    static func of(_ panel: PanelModel) -> [ButtonModel] {
        var items = panel.footer
        if let cleanup = panel.cleanup {
            items.insert(cleanup, at: items.firstIndex { $0.divider } ?? items.endIndex)
        }
        return items
    }
}

/// Right click (or Control-click) on the menu bar icon: the same menu as More in the panel.
@MainActor
enum StatusMenu {
    private static var monitor: Any?

    static func start(store: Store) {
        guard monitor == nil else { return }
        monitor = NSEvent.addLocalMonitorForEvents(matching: [.rightMouseDown, .leftMouseDown]) { event in
            let context = event.type == .rightMouseDown || event.modifierFlags.contains(.control)
            guard context, let panel = store.panel,
                let button = StatusTooltip.find(in: event.window?.contentView)
            else { return event }
            show(menu(panel: panel, store: store), under: button, store: store)
            return nil
        }
    }

    static func menu(panel: PanelModel, store: Store) -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false
        menu.addItem(item(L("Settings…"), key: ",") { store.openSettings() })
        menu.addItem(.separator())
        for model in MoreItems.of(panel) {
            if model.divider { menu.addItem(.separator()) }
            let entry = item(model.title, key: model.key == "quit" ? "q" : "") { store.send(model.key) }
            entry.isEnabled = model.enabled
            menu.addItem(entry)
        }
        return menu
    }

    private static func show(_ menu: NSMenu, under button: NSStatusBarButton, store: Store) {
        store.keys.window?.orderOut(nil)  // an open panel would stay over the menu
        let below = button.isFlipped ? button.bounds.height + 6 : -6
        menu.popUp(positioning: nil, at: NSPoint(x: 0, y: below), in: button)
    }

    private static func item(_ title: String, key: String, run: @escaping () -> Void) -> NSMenuItem {
        let action = Action(run)
        let entry = NSMenuItem(title: title, action: #selector(Action.fire), keyEquivalent: key)
        entry.target = action
        entry.representedObject = action  // the item keeps its target alive
        return entry
    }

    private final class Action: NSObject {
        let run: () -> Void
        init(_ run: @escaping () -> Void) { self.run = run }
        @objc func fire() { run() }
    }
}
