import Foundation

@main
struct HACallPresenceTests {
    static func main() {
        let a = UUID(), b = UUID()
        var p = IncomingHAPresence()
        func active(_ incoming: SIPHACallPhase, sip: SIPHACallPhase = .idle,
                    native: Bool = false, ringing: Bool = false) -> Bool {
            HACallPresence(nativeInProgress: native, nativeConnected: native,
                           sip: sip, incoming: incoming).active(includeRinging: ringing)
        }
        precondition(!active(.idle))
        p.begin(a)
        precondition(!active(p.phase))
        precondition(active(p.phase, ringing: true))
        p.connected(b)
        precondition(p.phase == .dialingOrRinging)
        p.connected(a)
        precondition(active(p.phase)) // Incoming accepted, even when both other observers miss it.
        p.end(b)
        precondition(active(p.phase))
        p.end(a)
        precondition(!active(p.phase))
        precondition(active(p.phase, sip: .connected)) // Outgoing SIP preserved.
        precondition(active(p.phase, native: true)) // Native call preserved.
        p.begin(b)
        p.connected(a)
        p.end(a)
        precondition(p.id == b && p.phase == .dialingOrRinging)
        p.connected(b)
        precondition(active(p.phase))
        p.end(b)
        precondition(!active(p.phase))
        print("HA presence: incoming/declined/connected/outgoing/stale UUID tests passed")
    }
}
