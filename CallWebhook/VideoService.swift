import Foundation
import Combine
import AVFoundation
import UIKit
import WebKit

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

    private let defaults: UserDefaults
    private let addressKey = "videoHTTPSAddress"
    private let discoveredAddressKey = "videoDiscoveredHTTPSAddress"
    private let discoveredHAKey = "videoDiscoveredHAInstance"
    private let dataStoreKey = "videoWebsiteDataStoreIdentifier"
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

    private struct Configuration: Equatable {
        let address: String
        let homeAssistant: URL?
    }

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        super.init()
    }

    var savedAddress: String { defaults.string(forKey: addressKey) ?? "" }

    func setVisible(_ visible: Bool) {
        lifecycle.setVisible(visible)
        applyMediaPolicy()
        if visible { prepareIfNeeded() }
    }

    func setActivity(_ activity: VideoAppActivity) {
        lifecycle.setActivity(activity)
        applyMediaPolicy()
        refreshPermissions()
        if case .active = activity, lifecycle.isVisible { prepareIfNeeded() }
    }

    func setPhoneCallInProgress(_ inProgress: Bool) {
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
        cameraObservation = nil
        microphoneObservation = nil
        if let view = webView {
            view.setCameraCaptureState(.none, completionHandler: nil)
            view.setMicrophoneCaptureState(.none, completionHandler: nil)
            view.setAllMediaPlaybackSuspended(true, completionHandler: nil)
            view.stopLoading()
            view.navigationDelegate = nil
            view.uiDelegate = nil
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
