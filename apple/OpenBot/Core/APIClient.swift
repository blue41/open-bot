import CryptoKit
import Foundation
import Security

struct APIError: LocalizedError {
    let status: Int
    let detail: String
    var errorDescription: String? { status == 401 ? "The server rejected the access token." : detail }
}

/// Certificate pinning for the server's self-signed HTTPS certificate (LAN mode). The first
/// connection trusts and remembers the certificate's SHA-256 fingerprint (compare it with the
/// Mac's Pair iPhone window); after that, any other certificate is refused.
final class CertPinner: NSObject, URLSessionDelegate, @unchecked Sendable {
    static let account = "server-cert-sha256"
    private(set) var mismatch: String?   // the fingerprint the server presented, when it wasn't the pinned one

    static var pinned: String? { Keychain.get(account) }
    static func forget() { Keychain.set("", for: account) }

    static func fingerprint(_ cert: SecCertificate) -> String {
        let der = SecCertificateCopyData(cert) as Data
        return SHA256.hash(data: der).map { String(format: "%02X", $0) }.joined(separator: ":")
    }

    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge) async
        -> (URLSession.AuthChallengeDisposition, URLCredential?) {
        guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust,
              let trust = challenge.protectionSpace.serverTrust,
              let leaf = (SecTrustCopyCertificateChain(trust) as? [SecCertificate])?.first else {
            return (.performDefaultHandling, nil)
        }
        let fp = Self.fingerprint(leaf)
        if let pinned = Self.pinned {
            guard pinned == fp else { mismatch = fp; return (.cancelAuthenticationChallenge, nil) }
        } else {
            Keychain.set(fp, for: Self.account)  // trust on first connect
        }
        return (.useCredential, URLCredential(trust: trust))
    }
}

/// Talks to the Open Bot server. The access token (needed off this Mac) always travels in the
/// Authorization header, never in a URL, including for the live event stream. Off this Mac the
/// server is HTTPS only, so the token and anything typed (like a password) are encrypted.
final class APIClient: @unchecked Sendable {
    let base: URL
    let token: String?
    private let session: URLSession
    private let pinner = CertPinner()

    init(base: URL, token: String?) {
        self.base = base
        self.token = token?.isEmpty == false ? token : nil
        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 60  // server sends an SSE keepalive every 20s
        cfg.waitsForConnectivity = false
        session = URLSession(configuration: cfg, delegate: pinner, delegateQueue: nil)
    }

    private func pinError(_ error: Error) -> Error {
        guard let fp = pinner.mismatch else { return error }
        return APIError(status: 0, detail: "The server's certificate changed (now \(fp.prefix(23))…). If you reinstalled or moved the server, tap Forget certificate and connect again; otherwise something may be intercepting the connection.")
    }

    private func url(_ path: String, query: [String: String] = [:]) -> URL {
        var c = URLComponents(url: base, resolvingAgainstBaseURL: false)!
        c.path = (c.path.hasSuffix("/") ? String(c.path.dropLast()) : c.path) + path
        if !query.isEmpty { c.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) } }
        return c.url!
    }

    private func request(_ method: String, _ path: String, body: [String: Any]? = nil, query: [String: String] = [:],
                         timeout: TimeInterval? = nil) -> URLRequest {
        var r = URLRequest(url: url(path, query: query))
        r.httpMethod = method
        if let timeout { r.timeoutInterval = timeout }
        if let token { r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
        if let body {
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
            r.httpBody = try? JSONSerialization.data(withJSONObject: body)
        }
        return r
    }

    func call<T: Decodable>(_ method: String = "GET", _ path: String, body: [String: Any]? = nil, query: [String: String] = [:],
                            timeout: TimeInterval? = nil, as type: T.Type = T.self) async throws -> T {
        let data: Data, resp: URLResponse
        do { (data, resp) = try await session.data(for: request(method, path, body: body, query: query, timeout: timeout)) }
        catch { throw pinError(error) }
        let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
        guard (200..<300).contains(status) else {
            let detail = (try? JSONDecoder().decode(JSONValue.self, from: data))?["detail"]?.string
            throw APIError(status: status, detail: detail ?? "HTTP \(status)")
        }
        return try JSONDecoder().decode(T.self, from: data)
    }

    @discardableResult
    func send(_ method: String, _ path: String, body: [String: Any]? = nil, query: [String: String] = [:]) async throws -> JSONValue {
        try await call(method, path, body: body, query: query, as: JSONValue.self)
    }

    /// Server-sent events for one channel ('bot:<id>', 'group:<id>', 'sidebar').
    func events(channel: String) -> AsyncThrowingStream<JSONValue, Error> {
        let req = request("GET", "/api/events", query: ["channel": channel])
        let session = self.session
        return AsyncThrowingStream { cont in
            let task = Task {
                do {
                    let (bytes, resp) = try await session.bytes(for: req)
                    let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
                    guard status == 200 else { throw APIError(status: status, detail: "Event stream failed (HTTP \(status))") }
                    for try await line in bytes.lines {
                        guard line.hasPrefix("data: ") else { continue }  // skips keepalives and `event: hello`
                        if let v = try? JSONDecoder().decode(JSONValue.self, from: Data(line.dropFirst(6).utf8)) {
                            cont.yield(v)
                        }
                    }
                    cont.finish()
                } catch {
                    cont.finish(throwing: error)
                }
            }
            cont.onTermination = { _ in task.cancel() }
        }
    }
}
