#if os(macOS)
import AppKit
import Foundation
import Observation

/// Starts/stops the Open Bot server by running the project's `run.sh` (same script you use in
/// the terminal), so the server keeps running after this app quits.
@MainActor @Observable
final class ServerController {
    var projectPath: String { didSet { UserDefaults.standard.set(projectPath, forKey: "projectPath") } }
    var allowLAN: Bool { didSet { UserDefaults.standard.set(allowLAN, forKey: "allowLAN") } }
    var running = false
    var statusLine = "Checking…"
    var lastOutput = ""
    var busy = false

    init() {
        projectPath = UserDefaults.standard.string(forKey: "projectPath") ?? (NSHomeDirectory() + "/dev/Shadow-bot")
        allowLAN = UserDefaults.standard.bool(forKey: "allowLAN")
    }

    var scriptPath: String { (projectPath as NSString).appendingPathComponent("run.sh") }
    var scriptFound: Bool { FileManager.default.isExecutableFile(atPath: scriptPath) }

    func refresh() async {
        guard scriptFound else { running = false; statusLine = "run.sh not found in \(projectPath)"; return }
        let (_, out) = await run("status")
        running = out.contains("Running (pid")
        statusLine = out.split(separator: "\n").first.map(String.init) ?? out
    }

    func start() async { await perform("start") }
    func stop() async { await perform("stop") }
    func restart() async { await perform("restart") }

    private func perform(_ cmd: String) async {
        busy = true
        let (_, out) = await run(cmd)
        lastOutput = out.trimmingCharacters(in: .whitespacesAndNewlines)
        busy = false
        await refresh()
    }

    private func run(_ cmd: String) async -> (Int32, String) {
        let script = scriptPath, dir = projectPath
        // A .app gets a near-empty PATH; run.sh needs lsof (/usr/sbin), curl, ps.
        let env = ["PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin",
                   "HOME": NSHomeDirectory(), "LANG": "en_US.UTF-8",
                   "OPENBOT_HOST": allowLAN ? "0.0.0.0" : "127.0.0.1",
                   "OPENBOT_LAUNCHED_BY": "app"]  // so the server can name the app macOS asks about
        return await withCheckedContinuation { cont in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/bash")
            p.arguments = [script, cmd]
            p.currentDirectoryURL = URL(fileURLWithPath: dir)
            p.environment = env
            let pipe = Pipe()
            p.standardOutput = pipe
            p.standardError = pipe
            p.terminationHandler = { proc in
                let data = pipe.fileHandleForReading.readDataToEndOfFile()
                cont.resume(returning: (proc.terminationStatus, String(decoding: data, as: UTF8.self)))
            }
            do { try p.run() } catch { cont.resume(returning: (-1, "Couldn't run run.sh: \(error.localizedDescription)")) }
        }
    }
}
#endif
