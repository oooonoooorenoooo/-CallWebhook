import Foundation

@main
struct IncomingAnswerGateTests {
    static func main() {
        let a = UUID(), b = UUID(), answerA = UUID(), answerB = UUID()
        let now = Date(), later = now.addingTimeInterval(2), earlier = now.addingTimeInterval(-1)
        var gate = IncomingAnswerGate()
        gate.open(a)
        precondition(gate.begin(call: a, action: answerA))
        precondition(!gate.begin(call: a, action: answerB))
        precondition(gate.canAccept(call: a, action: answerA, now: now, deadline: later, completed: false))
        precondition(!gate.canAccept(call: a, action: answerA, now: now, deadline: earlier, completed: false))
        precondition(!gate.canAccept(call: a, action: answerA, now: now, deadline: later, completed: true))
        precondition(gate.shouldAbortAnswer(call: a, action: answerA, completed: false))
        precondition(!gate.shouldAbortAnswer(call: a, action: answerA, completed: true))
        gate.markAccepted(call: a, action: answerA)
        precondition(!gate.shouldAbortAnswer(call: a, action: answerA, completed: false))
        gate.close(a)
        gate.open(b)
        precondition(gate.begin(call: b, action: answerB))
        precondition(!gate.shouldAbortAnswer(call: a, action: answerA, completed: false))
        precondition(!gate.canAccept(call: a, action: answerA, now: now, deadline: later, completed: false))
        precondition(gate.shouldAbortAnswer(call: b, action: answerB, completed: false))
        gate.close(a)
        precondition(gate.waiting(call: b, action: answerB))
        gate.close(b)
        precondition(!gate.shouldAbortAnswer(call: b, action: answerB, completed: false))
        print("Incoming answer deadline, stale callbacks, accepted call and current timeout tests passed")
    }
}
