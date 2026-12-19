import Foundation

/// Tracks one CallKit answer action, not merely the presence of any SIP call.
struct IncomingAnswerGate {
    private(set) var callID: UUID?
    private(set) var pendingAction: UUID?
    private(set) var accepted = false

    mutating func open(_ id: UUID) {
        callID = id
        pendingAction = nil
        accepted = false
    }

    mutating func close(_ id: UUID) {
        guard callID == id else { return }
        callID = nil
        pendingAction = nil
        accepted = false
    }

    mutating func begin(call id: UUID, action: UUID) -> Bool {
        guard callID == id, pendingAction == nil, !accepted else { return false }
        pendingAction = action
        return true
    }

    func waiting(call id: UUID, action: UUID) -> Bool {
        callID == id && pendingAction == action && !accepted
    }

    func canAccept(call id: UUID, action: UUID, now: Date, deadline: Date, completed: Bool) -> Bool {
        waiting(call: id, action: action) && !completed && now < deadline
    }

    mutating func markAccepted(call id: UUID, action: UUID) {
        guard waiting(call: id, action: action) else { return }
        accepted = true
        pendingAction = nil
    }

    func shouldAbortAnswer(call id: UUID, action: UUID, completed: Bool) -> Bool {
        waiting(call: id, action: action) && !completed
    }
}
