import Foundation
import Combine
import AVFoundation
import UIKit
import WebKit
import CryptoKit

enum VideoLoadState: Equatable {
    case idle, resolving, loading, ready
    case failed(String)
}

/// Owns the video page across presentations. Video authentication stays inside
/// that page; the app never passes its HA access token into WebKit.
@MainActor
final class VideoService: NSObject, ObservableObject {
    @Published private(set) var state: VideoLoadState = .idle
    @Published private(set) var webView: WKWebView?
    @Published private(set) var endpoint: VideoEndpoint?
    @Published private(set) var addressSource = ""
    @Published private(set) var permissionDenied = false
    @Published private(set) var hasIncomingCall = false
    @Published private(set) var incomingCaller = ""
    @Published private(set) var hasSavedVideoLogin = false
    @Published private(set) var credentialNotice: String?

    private let defaults: UserDefaults
    private let addressKey = "videoHTTPSAddress"
    private let discoveredAddressKey = "videoDiscoveredHTTPSAddress"
    private let discoveredHAKey = "videoDiscoveredHAInstance"
    private let dataStoreKey = "videoWebsiteDataStoreIdentifier"
    private let autoConnectKey = "videoAutoConnectEnabled"
    private var lifecycle = VideoLifecycle()
    private var configuration: Configuration?
    private var resolutionTask: Task<Void, Never>?
    private var resolutionRevision = 0
    private var mediaTask: Task<Void, Never>?
    private var mediaRevision = 0
    private var resumeCamera = false
    private var resumeMicrophone = false
    private var cameraObservation: NSKeyValueObservation?
    private var microphoneObservation: NSKeyValueObservation?
    private var pageNeedsReload = false
    private var documentAllowsMedia = false
    private var activeNavigation: WKNavigation?
    private var videoCallID = ""
    private var explicitlyLoggedOut = false
    private var restoringLogin = false
    private var restoreRevision = 0

    private struct Configuration: Equatable {
        let address: String
        let homeAssistant: URL?
    }

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        super.init()
    }

    var savedAddress: String { defaults.string(forKey: addressKey) ?? "" }

    /// Re-establish video presence while the app is in the foreground, including
    /// after an app relaunch. A hidden page never receives capture permission.
    func startIfConfigured() {
        guard defaults.bool(forKey: autoConnectKey), !lifecycle.isInBackground else { return }
        prepareIfNeeded()
        restoreVideoLogin()
    }

    func setVisible(_ visible: Bool) {
        if lifecycle.isVisible && !visible { endVideoCall() }
        lifecycle.setVisible(visible)
        applyMediaPolicy()
        if visible {
            prepareIfNeeded()
            restoreVideoLogin()
        }
    }

    func setActivity(_ activity: VideoAppActivity) {
        lifecycle.setActivity(activity)
        applyMediaPolicy()
        refreshPermissions()
        if case .active = activity {
            if lifecycle.isVisible { prepareIfNeeded() }
            else { startIfConfigured() }
            restoreVideoLogin()
        }
    }

    func setPhoneCallInProgress(_ inProgress: Bool) {
        if inProgress && !lifecycle.phoneCallInProgress { endVideoCall() }
        lifecycle.setPhoneCallInProgress(inProgress)
        applyMediaPolicy()
    }

    func saveAddress(_ input: String) throws {
        let value = input.trimmingCharacters(in: .whitespacesAndNewlines)
        if value.isEmpty {
            defaults.removeObject(forKey: addressKey)
        } else {
            let validated = try VideoEndpoint(userInput: value)
            defaults.set(validated.origin.absoluteString, forKey: addressKey)
        }
        resolve(forceRefresh: true)
    }

    func retry() { resolve(forceRefresh: true) }

    func refreshPermissions() {
        permissionDenied = [AVCaptureDevice.authorizationStatus(for: .video),
                            AVCaptureDevice.authorizationStatus(for: .audio)]
            .contains { $0 == .denied || $0 == .restricted }
    }

    private func prepareIfNeeded() {
        let current = Configuration(address: savedAddress, homeAssistant: HomeAssistantConnection.configuredBase)
        guard current != configuration || webView == nil || pageNeedsReload else { return }
        if state == .resolving && current == configuration { return }
        resolve(forceRefresh: false)
    }

    private func resolve(forceRefresh: Bool) {
        let current = Configuration(address: savedAddress, homeAssistant: HomeAssistantConnection.configuredBase)
        configuration = current
        resolutionTask?.cancel()
        resolutionRevision += 1
        let revision = resolutionRevision
        activeNavigation = nil
        documentAllowsMedia = false
        restoreRevision += 1
        restoringLogin = false
        webView?.stopLoading()
        state = .resolving
        applyMediaPolicy()
        resolutionTask = Task { [weak self] in
            guard let self else { return }
            do {
                let result = try await self.resolveEndpoint(current, refreshDiscovery: forceRefresh)
                try Task.checkCancellation()
                guard revision == self.resolutionRevision else { return }
                self.addressSource = result.source
                self.load(result.endpoint)
            } catch is CancellationError {
                return
            } catch {
                guard revision == self.resolutionRevision else { return }
                let message = (error as? VideoAddressError)?.errorDescription
                    ?? "Die Video-Adresse konnte nicht ermittelt werden. Bitte Home Assistant prüfen oder eine eigene HTTPS-Adresse in den Video-Einstellungen eintragen."
                self.fail(message)
            }
        }
    }

    private func resolveEndpoint(_ config: Configuration, refreshDiscovery: Bool) async throws
        -> (endpoint: VideoEndpoint, source: String) {
        if !config.address.isEmpty {
            return (try VideoEndpoint(userInput: config.address), "Eigene HTTPS-Adresse")
        }
        guard let ha = config.homeAssistant, let scheme = ha.scheme?.lowercased(),
              ["https", "http"].contains(scheme), ha.host != nil,
              ha.user == nil, ha.password == nil, ha.query == nil, ha.fragment == nil else {
            throw VideoAddressError.invalidAddress
        }
        if scheme == "https" {
            return (try VideoEndpoint(userInput: ha.absoluteString), "Eingerichtetes Home Assistant")
        }
        let cached: VideoEndpoint?
        if defaults.string(forKey: discoveredHAKey) == ha.absoluteString,
           let address = defaults.string(forKey: discoveredAddressKey) {
            cached = try? VideoEndpoint(userInput: address)
        } else {
            cached = nil
        }
        if !refreshDiscovery, let cached {
            return (cached, "Von diesem Home Assistant bestätigte HTTPS-Adresse")
        }
        do {
            // This authenticated request stays in the existing native HA client.
            // The public page itself is loaded without HA authorization headers.
            let (data, status) = try await HomeAssistantConnection.request(
                base: ha, path: "api/callwebhook/push-relay/host", timeout: 35)
            guard status == 200 else { throw VideoAddressError.untrustedDiscovery }
            let endpoint = try VideoEndpoint.discover(from: data)
            try Task.checkCancellation()
            defaults.set(ha.absoluteString, forKey: discoveredHAKey)
            defaults.set(endpoint.origin.absoluteString, forKey: discoveredAddressKey)
            return (endpoint, "Von diesem Home Assistant bestätigte HTTPS-Adresse")
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            // Keep a previously authenticated discovery usable from outside the
            // home network, where the configured local HA URL may be unreachable.
            if let cached { return (cached, "Von diesem Home Assistant bestätigte HTTPS-Adresse") }
            throw VideoAddressError.untrustedDiscovery
        }
    }

    private func load(_ target: VideoEndpoint) {
        if endpoint != target || webView == nil {
            retireWebView()
            endpoint = target
            let config = WKWebViewConfiguration()
            let identifier = defaults.string(forKey: dataStoreKey).flatMap(UUID.init(uuidString:)) ?? UUID()
            defaults.set(identifier.uuidString, forKey: dataStoreKey)
            config.websiteDataStore = WKWebsiteDataStore(forIdentifier: identifier)
            config.allowsInlineMediaPlayback = true
            config.mediaTypesRequiringUserActionForPlayback = []
            config.preferences.javaScriptCanOpenWindowsAutomatically = false
            let messages = VideoScriptMessages(service: self)
            config.userContentController.add(messages, name: "callwebhookCredentials")
            config.userContentController.add(messages, name: "callwebhookVideo")
            let view = WKWebView(frame: .zero, configuration: config)
            view.navigationDelegate = self
            view.uiDelegate = self
            view.allowsBackForwardNavigationGestures = false
            view.allowsLinkPreview = false
            view.scrollView.backgroundColor = .systemBackground
            webView = view
            // A permission prompt can finish after the view was closed or a call
            // started. Enforce the latest policy when capture actually activates.
            cameraObservation = view.observe(\.cameraCaptureState, options: [.new]) { [weak self] _, _ in
                Task { @MainActor [weak self] in self?.captureStateChanged() }
            }
            microphoneObservation = view.observe(\.microphoneCaptureState, options: [.new]) { [weak self] _, _ in
                Task { @MainActor [weak self] in self?.captureStateChanged() }
            }
        }
        guard let view = webView else { return }
        pageNeedsReload = false
        documentAllowsMedia = false
        state = .loading
        var request = URLRequest(url: target.pageURL)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = 30
        activeNavigation = view.load(request)
        applyMediaPolicy()
    }

    private func retireWebView() {
        activeNavigation = nil
        documentAllowsMedia = false
        mediaRevision += 1
        mediaTask = nil
        restoreRevision += 1
        restoringLogin = false
        explicitlyLoggedOut = false
        hasSavedVideoLogin = false
        credentialNotice = nil
        clearVideoCall()
        cameraObservation = nil
        microphoneObservation = nil
        if let view = webView {
            view.setCameraCaptureState(.none, completionHandler: nil)
            view.setMicrophoneCaptureState(.none, completionHandler: nil)
            view.setAllMediaPlaybackSuspended(true, completionHandler: nil)
            view.stopLoading()
            view.navigationDelegate = nil
            view.uiDelegate = nil
            view.configuration.userContentController.removeScriptMessageHandler(forName: "callwebhookCredentials")
            view.configuration.userContentController.removeScriptMessageHandler(forName: "callwebhookVideo")
        }
        resumeCamera = false
        resumeMicrophone = false
        webView = nil
    }

    private func captureStateChanged() {
        guard let view = webView, !(lifecycle.permitsMedia && documentAllowsMedia) else { return }
        let states = [view.cameraCaptureState, view.microphoneCaptureState]
        if states.contains(.active) || ((lifecycle.mustStopCapture || !documentAllowsMedia) && states.contains(.muted)) {
            applyMediaPolicy()
        }
    }

    private func applyMediaPolicy() {
        guard let view = webView else { return }
        mediaRevision += 1
        let revision = mediaRevision
        let previous = mediaTask
        mediaTask = Task { [weak self, weak view] in
            // Serialize WebKit mutations so an old background completion cannot
            // undo a newer foreground/telephone-call decision.
            await previous?.value
            guard let self, let view, view === self.webView, revision == self.mediaRevision else { return }
            if !self.lifecycle.permitsMedia || !self.documentAllowsMedia {
                let stop = self.lifecycle.mustStopCapture || !self.documentAllowsMedia
                if stop {
                    self.resumeCamera = false
                    self.resumeMicrophone = false
                } else {
                    self.resumeCamera = self.resumeCamera || view.cameraCaptureState == .active
                    self.resumeMicrophone = self.resumeMicrophone || view.microphoneCaptureState == .active
                }
                let state: WKMediaCaptureState = stop ? .none : .muted
                if view.cameraCaptureState != .none { await view.setCameraCaptureState(state) }
                if view.microphoneCaptureState != .none { await view.setMicrophoneCaptureState(state) }
                await view.setAllMediaPlaybackSuspended(true)
            } else {
                await view.setAllMediaPlaybackSuspended(false)
                guard self.lifecycle.permitsMedia, self.documentAllowsMedia, view === self.webView else { return }
                if self.resumeCamera && view.cameraCaptureState == .muted {
                    await view.setCameraCaptureState(.active)
                }
                guard self.lifecycle.permitsMedia, self.documentAllowsMedia, view === self.webView else { return }
                if self.resumeMicrophone && view.microphoneCaptureState == .muted {
                    await view.setMicrophoneCaptureState(.active)
                }
                self.resumeCamera = false
                self.resumeMicrophone = false
            }
        }
    }

    private func fail(_ message: String) {
        documentAllowsMedia = false
        pageNeedsReload = true
        state = .failed(message)
        applyMediaPolicy()
    }

    private func isCurrentNavigation(_ navigation: WKNavigation?) -> Bool {
        guard let navigation, let activeNavigation else { return false }
        return navigation === activeNavigation
    }

    private func credentialAccount(for endpoint: VideoEndpoint) -> String {
        let digest = SHA256.hash(data: Data(endpoint.origin.absoluteString.utf8))
        return "video-login-" + digest.map { String(format: "%02x", $0) }.joined()
    }

    private func trustedPage(_ view: WKWebView) -> VideoEndpoint? {
        guard view === webView, documentAllowsMedia, let endpoint, let url = view.url,
              endpoint.trustsNavigation(url, isMainFrame: true) else { return nil }
        return endpoint
    }

    fileprivate func receiveVideoMessage(_ message: WKScriptMessage) {
        guard let view = message.webView, let endpoint = trustedPage(view),
              let frameURL = message.frameInfo.request.url,
              endpoint.trustsNavigation(frameURL, isMainFrame: message.frameInfo.isMainFrame),
              endpoint.trustsMediaOrigin(scheme: message.frameInfo.securityOrigin.protocol,
                  host: message.frameInfo.securityOrigin.host, port: message.frameInfo.securityOrigin.port,
                  isMainFrame: message.frameInfo.isMainFrame),
              let body = message.body as? [String: Any] else { return }

        if message.name == "callwebhookCredentials" {
            guard let login = VideoSavedLogin(message: body) else { return }
            do {
                let data = try JSONEncoder().encode(login)
                try SetupKeychain.set(String(decoding: data, as: UTF8.self), account: credentialAccount(for: endpoint))
                explicitlyLoggedOut = false
                defaults.set(true, forKey: autoConnectKey)
                hasSavedVideoLogin = true
                credentialNotice = nil
            } catch {
                credentialNotice = "Der Video-Zugang konnte nicht im Schlüsselbund gespeichert werden. Bitte bei Bedarf erneut in der Videooberfläche anmelden."
            }
            return
        }
        guard message.name == "callwebhookVideo", let type = body["type"] as? String else { return }
        switch type {
        case "restore":
            restoreVideoLogin()
        case "logout":
            explicitlyLoggedOut = true
            defaults.set(false, forKey: autoConnectKey)
            restoreRevision += 1
            restoringLogin = false
            SetupKeychain.delete(account: credentialAccount(for: endpoint))
            hasSavedVideoLogin = false
            credentialNotice = nil
            clearVideoCall()
        case "incoming":
            guard let call = videoCallIdentifier(body["call"]) else { return }
            videoCallID = call
            if lifecycle.phoneCallInProgress {
                endVideoCall()
                return
            }
            incomingCaller = String((body["name"] as? String ?? "Videoanruf").prefix(80))
            hasIncomingCall = true
        case "ended":
            if videoCallID.isEmpty || videoCallIdentifier(body["call"]) == videoCallID { clearVideoCall() }
        case "connected", "answer":
            if let call = videoCallIdentifier(body["call"]), videoCallID.isEmpty || call == videoCallID {
                videoCallID = call
                hasIncomingCall = false
            }
        default:
            break
        }
    }

    private func videoCallIdentifier(_ value: Any?) -> String? {
        guard let value = value as? String, !value.isEmpty, value.utf16.count <= 256,
              value.rangeOfCharacter(from: .controlCharacters) == nil else { return nil }
        return value
    }

    private func clearVideoCall() {
        videoCallID = ""
        hasIncomingCall = false
        incomingCaller = ""
    }

    private func restoreVideoLogin() {
        guard !explicitlyLoggedOut, !restoringLogin, !lifecycle.isInBackground,
              let view = webView, let endpoint = trustedPage(view),
              let saved = SetupKeychain.get(account: credentialAccount(for: endpoint)),
              let decoded = try? JSONDecoder().decode(VideoSavedLogin.self, from: Data(saved.utf8)),
              let login = VideoSavedLogin(name: decoded.name, code: decoded.code) else { return }
        hasSavedVideoLogin = true
        restoringLogin = true
        let revision = restoreRevision
        // Named arguments keep invitation codes out of JavaScript source strings.
        // The fallback uses the actual original client form, only while that
        // form is shown and idle, even if the native presentation is closed.
        let script = """
        if (location.origin !== expectedOrigin || location.pathname !== expectedPath) return false;
        if (typeof window.cwConnectVideo === 'function') {
            return await window.cwConnectVideo({name, code});
        }
        const form = document.getElementById('login');
        const nameField = document.getElementById('name');
        const codeField = document.getElementById('code');
        const button = form?.querySelector('button[type="submit"]');
        if (!(form instanceof HTMLFormElement) || form.hidden ||
            !(nameField instanceof HTMLInputElement) || !(codeField instanceof HTMLInputElement) ||
            !button || button.disabled) return false;
        nameField.value = name;
        codeField.value = code;
        form.requestSubmit();
        return true;
        """
        view.callAsyncJavaScript(script, arguments: ["name": login.name, "code": login.code,
            "expectedOrigin": endpoint.origin.absoluteString, "expectedPath": VideoEndpoint.pagePath],
            in: nil, in: .page) { [weak self] _ in
                guard let self, revision == self.restoreRevision else { return }
                self.restoringLogin = false
            }
    }

    private func endVideoCall() {
        clearVideoCall()
        guard let view = webView, let endpoint = trustedPage(view) else { return }
        // End the call and pending capture without logging the video device out.
        // Native capture controls still run even if WebKit cannot execute JS.
        let script = """
        if (location.origin !== expectedOrigin || location.pathname !== expectedPath) return false;
        if (typeof window.cwEndVideo === 'function') { await window.cwEndVideo(); return true; }
        if (typeof window.end === 'function') { await window.end(); return true; }
        return false;
        """
        view.callAsyncJavaScript(script, arguments: ["expectedOrigin": endpoint.origin.absoluteString,
            "expectedPath": VideoEndpoint.pagePath], in: nil, in: .page) { _ in }
    }
}

/// WKUserContentController retains its handlers; this proxy must not retain the
/// service that owns the web view.
@MainActor
private final class VideoScriptMessages: NSObject, WKScriptMessageHandler {
    weak var service: VideoService?
    init(service: VideoService) {
        self.service = service
        super.init()
    }
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        service?.receiveVideoMessage(message)
    }
}

extension VideoService: WKNavigationDelegate, WKUIDelegate {
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard webView === self.webView, let endpoint, let url = navigationAction.request.url,
              endpoint.trustsNavigation(url, isMainFrame: navigationAction.targetFrame?.isMainFrame == true) else {
            if webView === self.webView && state == .loading && navigationAction.targetFrame?.isMainFrame == true {
                fail("Die Videooberfläche verweist auf eine andere Adresse. Bitte die HTTPS-Adresse in den Video-Einstellungen prüfen.")
            }
            decisionHandler(.cancel)
            return
        }
        guard state != .resolving else { decisionHandler(.cancel); return }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationResponse: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        guard webView === self.webView, let endpoint, let url = navigationResponse.response.url,
              endpoint.trustsNavigation(url, isMainFrame: navigationResponse.isForMainFrame) else {
            decisionHandler(.cancel)
            return
        }
        if let response = navigationResponse.response as? HTTPURLResponse,
           !(200..<300).contains(response.statusCode) {
            switch response.statusCode {
            case 404:
                fail("Diese Home-Assistant-Adresse stellt die CallWebhook-Videooberfläche noch nicht bereit. Bitte die Video-Einstellungen und den installierten Videodienst prüfen.")
            case 502, 503:
                fail("Der Videodienst ist noch nicht erreichbar oder nicht gestartet. Bitte später erneut versuchen.")
            default:
                fail("Die Videooberfläche konnte nicht geladen werden (HTTP \(response.statusCode)).")
            }
            decisionHandler(.cancel)
            return
        }
        guard navigationResponse.canShowMIMEType,
              navigationResponse.response.mimeType?.lowercased() == "text/html" else {
            fail("Die Adresse liefert keine CallWebhook-Videooberfläche. Bitte die HTTPS-Adresse prüfen.")
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        guard webView === self.webView, state != .resolving else { return }
        activeNavigation = navigation
        documentAllowsMedia = false
        state = .loading
        applyMediaPolicy()
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        guard webView === self.webView, isCurrentNavigation(navigation), let endpoint,
              let url = webView.url, endpoint.trustsNavigation(url, isMainFrame: true) else { return }
        // The new trusted document is now visible. Its scripts may legitimately
        // request capture before all subresources finish loading.
        documentAllowsMedia = true
        applyMediaPolicy()
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard webView === self.webView, isCurrentNavigation(navigation) else { return }
        documentAllowsMedia = true
        state = .ready
        refreshPermissions()
        applyMediaPolicy()
        restoreVideoLogin()
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        guard isCurrentNavigation(navigation) else { return }
        navigationFailed(webView, error: error)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        guard isCurrentNavigation(navigation) else { return }
        navigationFailed(webView, error: error)
    }

    private func navigationFailed(_ view: WKWebView, error: Error) {
        guard view === webView, (error as NSError).code != NSURLErrorCancelled else { return }
        fail("Die sichere Verbindung zur Videooberfläche konnte nicht aufgebaut werden. Bitte Internetverbindung, HTTPS-Adresse und Zertifikat prüfen.")
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        guard webView === self.webView else { return }
        pageNeedsReload = true
        fail("Die Videoansicht wurde vom System beendet. Bitte die Ansicht erneut laden.")
    }

    func webView(_ webView: WKWebView, requestMediaCapturePermissionFor origin: WKSecurityOrigin,
                 initiatedByFrame frame: WKFrameInfo, type: WKMediaCaptureType,
                 decisionHandler: @escaping (WKPermissionDecision) -> Void) {
        guard webView === self.webView, lifecycle.permitsMedia, documentAllowsMedia, let endpoint,
              let page = webView.url, endpoint.trustsNavigation(page, isMainFrame: true),
              endpoint.trustsMediaOrigin(scheme: origin.protocol, host: origin.host,
                                        port: origin.port, isMainFrame: frame.isMainFrame),
              endpoint.trustsMediaOrigin(scheme: frame.securityOrigin.protocol, host: frame.securityOrigin.host,
                                        port: frame.securityOrigin.port, isMainFrame: frame.isMainFrame) else {
            decisionHandler(.deny)
            return
        }
        switch type {
        case .camera, .microphone, .cameraAndMicrophone: decisionHandler(.prompt)
        @unknown default: decisionHandler(.deny)
        }
    }
}
