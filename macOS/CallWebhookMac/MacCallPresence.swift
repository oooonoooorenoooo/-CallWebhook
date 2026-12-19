import Foundation
import Combine

private final class PresenceNoRedirect: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

@MainActor
final class MacCallPresence: ObservableObject {
    @Published private(set) var status = "HA: nicht eingerichtet"
    private var desired = false
    private var confirmed: Bool?
    private var dirty = false
    private var started = false
    private var heartbeat: Timer?
    private var pending: Task<Void, Never>?

    func start() {
        guard !started else { return }
        started = true
        let timer = Timer(timeInterval: 20, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self, self.started else { return }
                if self.desired || self.confirmed != self.desired {
                    self.refresh()
                }
            }
        }
        RunLoop.main.add(timer, forMode: .common)
        heartbeat = timer
        refresh()
    }

    func setConnected(_ connected: Bool) {
        guard desired != connected else { return }
        desired = connected
        refresh()
    }

    func refresh() {
        guard started else { return }
        dirty = true
        sendIfNeeded()
    }

    private func sendIfNeeded() {
        guard started, pending == nil, dirty else { return }
        dirty = false
        let active = desired
        pending = Task { @MainActor in
            defer {
                self.pending = nil
                self.sendIfNeeded()
            }
            do {
                let configuration = MacConfiguration.load()
                guard !configuration.homeAssistant.isEmpty, let token = MacSecrets.get("ha"), !token.isEmpty else {
                    confirmed = nil
                    status = "HA: URL/Token fehlt"
                    return
                }
                let request = try MacCallPresenceRequest.make(base: configuration.homeAssistant, token: token, connected: active)
                let config = URLSessionConfiguration.ephemeral
                config.timeoutIntervalForRequest = 8
                config.timeoutIntervalForResource = 10
                let session = URLSession(configuration: config, delegate: PresenceNoRedirect(), delegateQueue: nil)
                defer { session.finishTasksAndInvalidate() }
                let (_, response) = try await session.data(for: request)
                guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
                    confirmed = nil
                    status = "HA: HTTP \((response as? HTTPURLResponse)?.statusCode ?? 0)"
                    return
                }
                confirmed = active
                status = active ? "HA: Gespräch aktiv" : "HA: kein Gespräch"
            } catch {
                confirmed = nil
                status = "HA: Status nicht bestätigt"
            }
        }
    }

    func finish() async {
        heartbeat?.invalidate()
        heartbeat = nil
        desired = false
        refresh()
        // Serialize OFF behind a possibly outstanding ON; the HA lease also
        // expires after a crash, network failure or forced termination.
        while let task = pending {
            await task.value
        }
        started = false
    }
}
