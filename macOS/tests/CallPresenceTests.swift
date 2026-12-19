import Foundation

@main
struct MacCallPresenceTests {
    static func main() throws {
        for active in [true, false] {
            let r = try MacCallPresenceRequest.make(base: "http://192.168.178.26:8123", token: "test-token", connected: active)
            precondition(r.url?.path == "/api/services/script/mac_call_status_aktualisieren")
            precondition(r.httpMethod == "POST")
            precondition(r.value(forHTTPHeaderField: "Authorization") == "Bearer test-token")
            let body = try JSONSerialization.jsonObject(with: r.httpBody!) as! [String: Bool]
            precondition(body == ["active": active])
        }
        for bad in ["http://example.org", "http://192.168.1.1.example.org", "https://user:pass@example.org", "https://example.org?x=1", "file:///tmp/config"] {
            do {
                _ = try MacCallPresenceRequest.make(base: bad, token: "test", connected: false)
                fatalError("Unsafe HA URL accepted")
            } catch {}
        }
        _ = try MacCallPresenceRequest.make(base: "https://example.org", token: "test", connected: true)
        print("Mac call presence request tests passed")
    }
}
