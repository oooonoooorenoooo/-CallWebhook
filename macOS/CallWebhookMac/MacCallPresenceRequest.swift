import Foundation

// Fixed, dedicated HA service; never write the iPhone helper or send a webhook.
enum MacCallPresenceRequest {
    static func make(base: String, token: String, connected: Bool) throws -> URLRequest {
        guard !token.isEmpty, let url = URL(string: base),
              let host = url.host?.lowercased(), !host.isEmpty,
              url.user == nil, url.password == nil, url.query == nil, url.fragment == nil,
              url.scheme == "https" || (url.scheme == "http" && isLocal(host)) else {
            throw URLError(.badURL)
        }
        var request = URLRequest(url: url.appendingPathComponent("api/services/script/mac_call_status_aktualisieren"), timeoutInterval: 8)
        request.httpMethod = "POST"
        request.setValue("Bearer " + token, forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: ["active": connected])
        return request
    }

    private static func isLocal(_ host: String) -> Bool {
        if host == "localhost" || host.hasSuffix(".local") { return true }
        let segments = host.split(separator: ".", omittingEmptySubsequences: false)
        guard segments.count == 4, segments.allSatisfy({ !$0.isEmpty && $0.allSatisfy({ $0.isASCII && $0.isNumber }) }) else { return false }
        let parts = segments.compactMap { Int($0) }
        guard parts.count == 4, parts.allSatisfy({ (0...255).contains($0) }) else { return false }
        return parts[0] == 10 || parts[0] == 127 ||
            (parts[0] == 192 && parts[1] == 168) ||
            (parts[0] == 172 && (16...31).contains(parts[1]))
    }
}
