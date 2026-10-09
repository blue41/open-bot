import SwiftUI
import UserNotifications

@main
struct OpenBotApp: App {
    @State private var model: AppModel
    #if os(macOS)
    @State private var server = ServerController()
    #endif
    private let notificationDelegate = ForegroundNotifications()

    init() {
        let m = AppModel()
        _model = State(initialValue: m)
        UNUserNotificationCenter.current().delegate = notificationDelegate
        #if os(macOS)
        // Connect at launch even if no window is open, so the menu bar badge and notifications work.
        Task { @MainActor in if !m.connected { await m.connect() } }
        #endif
    }

    var body: some Scene {
        WindowGroup("Open Bot", id: "main") {
            RootView()
                .environment(model)
                #if os(macOS)
                .environment(server)
                .frame(minWidth: 820, minHeight: 560)
                #endif
        }
        #if os(macOS)
        .defaultSize(width: 1180, height: 800)
        #endif

        #if os(macOS)
        Window("Pair iPhone", id: "pairing") {
            PairingView().environment(model).environment(server).preferredColorScheme(.dark)
        }
        .windowResizability(.contentSize)

        MenuBarExtra {
            MenuBarContent().environment(model).environment(server)
        } label: {
            // The mark normally; a filled alert glyph when something is waiting on you.
            if model.needsYouCount > 0 {
                Image(systemName: "exclamationmark.bubble.fill")
            } else {
                Image("MenuBarMark")
            }
        }
        .menuBarExtraStyle(.window)

        Settings {
            ServerSettingsView().environment(model).environment(server)
        }
        #endif
    }
}

/// Show "needs you" notifications even while Open Bot is the frontmost app.
final class ForegroundNotifications: NSObject, UNUserNotificationCenterDelegate {
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound])
    }
}
