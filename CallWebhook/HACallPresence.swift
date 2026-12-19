import Foundation

/// Only state reporting; never controls or terminates a call.
enum SIPHACallPhase: Equatable {
    case idle
    case dialingOrRinging
    case connected
}

struct HACallPresence {
    let nativeInProgress: Bool
    let nativeConnected: Bool
    let sip: SIPHACallPhase
    let incoming: SIPHACallPhase

    var inProgress: Bool {
        nativeInProgress || sip != .idle || incoming != .idle
    }

    func active(includeRinging: Bool) -> Bool {
        includeRinging ? inProgress :
            (nativeConnected || sip == .connected || incoming == .connected)
    }
}

/// Tracks the one incoming CallKit UUID. Delayed callbacks for old calls
/// must neither mark a new call connected nor clear its status.
struct IncomingHAPresence {
    private(set) var id: UUID?
    private(set) var phase: SIPHACallPhase = .idle

    mutating func begin(_ id: UUID) {
        guard self.id == nil else { return }
        self.id = id
        phase = .dialingOrRinging
    }

    mutating func connected(_ id: UUID) {
        guard self.id == id else { return }
        phase = .connected
    }

    mutating func end(_ id: UUID) {
        guard self.id == id else { return }
        self.id = nil
        phase = .idle
    }
}
