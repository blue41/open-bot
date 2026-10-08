import Foundation

struct APIError: LocalizedError {
    let status: Int
    let detail: String
    var errorDescription: String? { status == 401 ? "The server rejected the access token." : detail }
}

/// Talks to the Open Bot server. The access token (needed off this Mac) always travels in the
/// Authorization header, never in a URL, including for the live event stream.
final class APIClient: @unchecked Sendable {
    let base: URL
    let token: String?
    private let session: URLSession

    init(base: URL, token: String?) {
        self.base = base
        self.token = token?.isEmpty == false ? token : nil
        let cfg = URLSessionConfiguration.default
        cfg.timeoutIntervalForRequest = 60  // server sends an SSE keepalive every 20s
        cfg.waitsForConnectivity = false
        session = URLSession(configuration: cfg)
    }

    private func url(_ path: String, query: [String: String] = [:]) -> URL {
        var c = URLComponents(url: base, resolvingAgainstBaseURL: false)!
        c.path = (c.path.hasSuffix("/") ? String(c.path.dropLast()) : c.path) + path
        if !query.isEmpty { c.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) } }
        return c.url!
    }

    private func request(_ method: String, _ path: String, body: [String: Any]? = nil, query: [String: String] = [:]) -> URLRequest {
        var r = URLRequest(url: url(path, query: query))
        r.httpMethod = method
        if let token { r.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization") }
        if let body {
            r.setValue("application/json", forHTTPHeaderField: "Content-Type")
            r.httpBody = try? JSONSerialization.data(withJSONObject: body)
        }
        return r
    }

    func call<T: Decodable>(_ method: String = "GET", _ path: String, body: [String: Any]? = nil, query: [String: String] = [:], as type: T.Type = T.self) async throws -> T {
        let (data, resp) = try await session.data(for: request(method, path, body: body, query: query))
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
