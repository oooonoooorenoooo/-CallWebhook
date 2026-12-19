import AVFoundation
import CallKit
import Combine
import OSLog

@MainActor
final class IncomingCallProvider: NSObject, CXProviderDelegate, ObservableObject {
    static let shared = IncomingCallProvider()
    private let provider: CXProvider
    private let controller = CXCallController()
    private let logger = Logger(subsystem: "de.reno.CallWebhook", category: "IncomingCall")
    private var callID: UUID?
    @Published private(set) var haPresence = IncomingHAPresence()
    private var waitingForSIP = false
    private var answerGate = IncomingAnswerGate()
    private var finished: [UUID: Date] = [:]
    var currentCallID: UUID? { callID }
    var hasCall: Bool { callID != nil }

    private override init() {
        let config = CXProviderConfiguration()
        config.supportsVideo = false
        config.maximumCallGroups = 1
        config.maximumCallsPerCallGroup = 1
        config.supportedHandleTypes = [.phoneNumber, .generic]
        provider = CXProvider(configuration: config)
        super.init()
        provider.setDelegate(self, queue: .main)
    }

    func isWaiting(for id: UUID) -> Bool { callID == id && waitingForSIP }

    func report(caller: String, id: UUID = UUID(), line: Int? = nil, completion: @escaping () -> Void = {}) {
        if callID == id {
            // Every VoIP delivery must reach CallKit, even a duplicate APNs delivery.
            // CallKit rejects the existing UUID; keep the already active call intact.
            let duplicate = CXCallUpdate()
            duplicate.remoteHandle = CXHandle(type: .generic, value: caller)
            provider.reportNewIncomingCall(with: id, update: duplicate) { _ in completion() }
            return
        }
        let busy = callID != nil || finished[id] != nil
        LocalCallHistory.shared.begin(id: id, number: caller, incoming: true, line: line)
        if !busy {
            callID = id; waitingForSIP = true; answerGate.open(id)
            haPresence.begin(id)
        }
        let update = CXCallUpdate()
        update.remoteHandle = CXHandle(type: .generic, value: caller)
        update.hasVideo = false
        update.supportsHolding = false
        update.supportsGrouping = false
        update.supportsUngrouping = false
        provider.reportNewIncomingCall(with: id, update: update) { error in
            // Always complete PushKit after reporting, including failed/stale calls.
            completion()
            Task { @MainActor in
                if busy {
                    LocalCallHistory.shared.end(id, reason: "declined")
                    if error == nil { self.provider.reportCall(with: id, endedAt: Date(), reason: .failed) }
                    VoIPPushService.shared.finish(id)
                } else if error != nil, self.callID == id, !self.answerGate.accepted {
                    self.logger.error("report_failed id=\(id.uuidString, privacy: .public)")
                    self.abortIncoming(id)
                }
            }
        }
    }

    // Push and SIP carry the same ID. Declined/expired calls must not ring again.
    func attachSIP(caller: String, id: UUID?, line: Int? = nil) -> Bool {
        finished = finished.filter { Date().timeIntervalSince($0.value) < 120 }
        if let id, finished[id] != nil { return false }
        if let current = callID {
            guard id == current else { return false }
            LocalCallHistory.shared.setLine(current, line: line)
            waitingForSIP = false
            return true
        }
        report(caller: caller, id: id ?? UUID(), line: line)
        waitingForSIP = false
        return true
    }

    func answer() {
        guard let callID else { return }
        controller.request(CXTransaction(action: CXAnswerCallAction(call: callID))) { error in
            if error != nil {
                Task { @MainActor in
                    guard self.callID == callID, !self.answerGate.accepted else { return }
                    // A rejected transaction must not terminate an otherwise ringing call.
                    self.logger.error("answer_transaction_rejected id=\(callID.uuidString, privacy: .public)")
                }
            }
        }
    }

    func end(id: UUID, failed: Bool = false, answeredElsewhere: Bool = false, recordHistory: Bool = true) {
        guard callID == id else { return }
        ended(failed: failed, answeredElsewhere: answeredElsewhere, recordHistory: recordHistory)
    }

    func ended(failed: Bool = false, answeredElsewhere: Bool = false, recordHistory: Bool = true) {
        guard let id = callID else { return }
        if recordHistory {
            LocalCallHistory.shared.end(id, reason: answeredElsewhere ? "answered_elsewhere" : (failed ? "failed" : nil))
        }
        finished[id] = Date()
        answerGate.close(id)
        haPresence.end(id)
        callID = nil
        waitingForSIP = false
        VoIPPushService.shared.finish(id)
        let reason: CXCallEndedReason = answeredElsewhere ? .answeredElsewhere : (failed ? .failed : .remoteEnded)
        provider.reportCall(with: id, endedAt: Date(), reason: reason)
        logger.notice("callkit_ended id=\(id.uuidString, privacy: .public) elsewhere=\(answeredElsewhere, privacy: .public)")
    }

    private func abortIncoming(_ id: UUID) {
        guard callID == id else { return }
        ended(failed: true)
        SIPService.shared.hangupIncoming(id: id)
    }

    private func failAnswerIfCurrent(_ action: CXAnswerCallAction) {
        guard answerGate.waiting(call: action.callUUID, action: action.uuid) else { return }
        if !action.isComplete && Date() < action.timeoutDate { action.fail() }
        logger.notice("answer_aborted id=\(action.callUUID.uuidString, privacy: .public)")
        abortIncoming(action.callUUID)
    }

    nonisolated func providerDidReset(_ provider: CXProvider) {
        Task { @MainActor in
            guard let id = self.callID else { return }
            self.logger.notice("provider_reset id=\(id.uuidString, privacy: .public)")
            self.abortIncoming(id)
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXAnswerCallAction) {
        Task { @MainActor in
            guard !action.isComplete, Date() < action.timeoutDate,
                  self.answerGate.begin(call: action.callUUID, action: action.uuid) else {
                if !action.isComplete && Date() < action.timeoutDate { action.fail() }
                return
            }
            self.logger.notice("answer_requested id=\(action.callUUID.uuidString, privacy: .public)")
            do {
                // Never accept after CallKit's actual deadline. Leave a small
                // margin for the synchronous SIP accept/CallKit fulfill pair.
                let deadline = min(Date().addingTimeInterval(12), action.timeoutDate.addingTimeInterval(-0.25))
                while self.isWaiting(for: action.callUUID),
                      self.answerGate.waiting(call: action.callUUID, action: action.uuid),
                      Date() < deadline {
                    try await Task.sleep(for: .milliseconds(50))
                }
                guard !self.waitingForSIP,
                      self.answerGate.canAccept(call: action.callUUID, action: action.uuid,
                          now: Date(), deadline: deadline, completed: action.isComplete) else {
                    self.failAnswerIfCurrent(action); return
                }
                let allowed = await withCheckedContinuation { continuation in
                    AVAudioApplication.requestRecordPermission { continuation.resume(returning: $0) }
                }
                // A permission sheet/late callback may outlive this call.
                guard allowed, self.answerGate.canAccept(call: action.callUUID, action: action.uuid,
                        now: Date(), deadline: deadline, completed: action.isComplete) else {
                    self.failAnswerIfCurrent(action); return
                }
                try SIPService.shared.answerIncoming(id: action.callUUID)
                self.answerGate.markAccepted(call: action.callUUID, action: action.uuid)
                if self.callID == action.callUUID, !action.isComplete && Date() < action.timeoutDate {
                    action.fulfill()
                    // SIP accept and CallKit fulfill succeeded for this exact UUID.
                    // Report HA presence independently of the observer snapshot.
                    self.haPresence.connected(action.callUUID)
                    self.logger.notice("answer_fulfilled id=\(action.callUUID.uuidString, privacy: .public)")
                }
            } catch {
                self.failAnswerIfCurrent(action)
            }
        }
    }

    nonisolated func provider(_ provider: CXProvider, perform action: CXEndCallAction) {
        Task { @MainActor in
            guard self.callID == action.callUUID, !action.isComplete, Date() < action.timeoutDate else {
                if !action.isComplete && Date() < action.timeoutDate { action.fail() }
                return
            }
            let id = action.callUUID
            self.logger.notice("end_requested id=\(id.uuidString, privacy: .public)")
            LocalCallHistory.shared.end(id, reason: self.answerGate.accepted ? nil : "declined")
            self.finished[id] = Date()
            self.answerGate.close(id)
            self.haPresence.end(id)
            self.callID = nil
            self.waitingForSIP = false
            VoIPPushService.shared.finish(id)
            // Never terminate an unrelated/new SIP call.
            SIPService.shared.hangupIncoming(id: id)
            if !action.isComplete && Date() < action.timeoutDate { action.fulfill() }
        }
    }

    nonisolated func provider(_ provider: CXProvider, timedOutPerforming action: CXAction) {
        Task { @MainActor in
            // Apple specifies that timed-out actions must not be fulfilled/failed.
            // Ignore timeouts for completed actions, previous calls and already
            // accepted calls. A real, pending answer timeout ends only its own call.
            if let answer = action as? CXAnswerCallAction {
                let abort = self.answerGate.shouldAbortAnswer(call: answer.callUUID,
                    action: answer.uuid, completed: answer.isComplete)
                self.logger.notice("answer_timeout id=\(answer.callUUID.uuidString, privacy: .public) abort=\(abort, privacy: .public)")
                if abort { self.abortIncoming(answer.callUUID) }
            } else if let end = action as? CXEndCallAction, !end.isComplete, self.callID == end.callUUID {
                self.logger.notice("end_timeout id=\(end.callUUID.uuidString, privacy: .public)")
                // This was an explicit end request for this exact call.
                self.ended()
                SIPService.shared.hangupIncoming(id: end.callUUID)
            }
        }
    }
    nonisolated func provider(_ provider: CXProvider, didActivate audioSession: AVAudioSession) {
        Task { @MainActor in SIPService.shared.activateCallAudio(true) }
    }
    nonisolated func provider(_ provider: CXProvider, didDeactivate audioSession: AVAudioSession) {
        Task { @MainActor in SIPService.shared.activateCallAudio(false) }
    }
}
