import SwiftUI
import UIKit
import WebKit

@MainActor
struct VideoView: View {
    @ObservedObject var service: VideoService
    let phoneCallInProgress: Bool

    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var scenePhase
    @State private var showingSettings = false
    @State private var isPresented = false

    var body: some View {
        NavigationStack {
            ZStack {
                Color(uiColor: .systemBackground).ignoresSafeArea()
                if let webView = service.webView {
                    VideoWebContent(webView: webView)
                        .id(ObjectIdentifier(webView))
                        .opacity(service.state == .ready || service.state == .loading ? 1 : 0)
                        .allowsHitTesting(service.state == .ready && !phoneCallInProgress)
                }
                switch service.state {
                case .idle, .resolving:
                    loading("Video-Verbindung wird vorbereitet …")
                case .loading:
                    loading("Videooberfläche wird geladen …")
                case .ready:
                    EmptyView()
                case .failed(let message):
                    ContentUnavailableView {
                        Label("Video nicht erreichbar", systemImage: "video.slash")
                    } description: {
                        Text(message)
                    } actions: {
                        Button("Erneut versuchen") { service.retry() }
                            .buttonStyle(.borderedProminent)
                        Button("Video-Einstellungen") { showingSettings = true }
                            .buttonStyle(.bordered)
                    }
                }
                if phoneCallInProgress {
                    Color(uiColor: .systemBackground).ignoresSafeArea()
                    ContentUnavailableView {
                        Label("Telefonanruf läuft", systemImage: "phone.fill")
                    } description: {
                        Text("Kamera und Mikrofon sind für den Telefonanruf freigegeben. Video ist danach wieder verfügbar.")
                    }
                }
            }
            .safeAreaInset(edge: .bottom, spacing: 0) {
                if let notice = service.credentialNotice {
                    Text(notice)
                        .font(.footnote)
                        .padding()
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(.regularMaterial)
                }
                if service.permissionDenied && !phoneCallInProgress {
                    HStack(spacing: 12) {
                        Image(systemName: "camera.fill")
                        Text("Kamera oder Mikrofon ist in iOS gesperrt.")
                            .font(.footnote)
                        Spacer(minLength: 0)
                        Button("Einstellungen", action: openAppSettings)
                            .font(.footnote.weight(.semibold))
                    }
                    .padding()
                    .background(.regularMaterial)
                }
            }
            .navigationTitle("Video")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Schließen") { dismiss() }
                }
                ToolbarItem(placement: .primaryAction) {
                    Menu {
                        Button("Video-Einstellungen", systemImage: "gearshape") { showingSettings = true }
                        Button("Ansicht neu laden", systemImage: "arrow.clockwise") { service.retry() }
                        Button("iOS-Berechtigungen", systemImage: "hand.raised", action: openAppSettings)
                    } label: {
                        Image(systemName: "ellipsis.circle")
                    }
                    .accessibilityLabel("Video-Optionen")
                }
            }
        }
        .sheet(isPresented: $showingSettings) {
            VideoSettingsView(service: service)
        }
        .onAppear {
            isPresented = true
            updateActivity(scenePhase)
            service.setPhoneCallInProgress(phoneCallInProgress)
            service.setVisible(!showingSettings)
            service.refreshPermissions()
        }
        .onDisappear {
            isPresented = false
            service.setVisible(false)
        }
        .onChange(of: scenePhase) { _, phase in updateActivity(phase) }
        .onChange(of: phoneCallInProgress) { _, inProgress in
            service.setPhoneCallInProgress(inProgress)
        }
        .onChange(of: showingSettings) { _, showing in
            service.setVisible(isPresented && !showing)
        }
    }

    private func loading(_ message: String) -> some View {
        VStack(spacing: 16) {
            ProgressView()
            Text(message).foregroundStyle(.secondary)
        }
        .padding()
    }

    private func updateActivity(_ phase: ScenePhase) {
        switch phase {
        case .active: service.setActivity(.active)
        case .inactive: service.setActivity(.inactive)
        case .background: service.setActivity(.background)
        @unknown default: break
        }
    }
}

@MainActor
private struct VideoWebContent: UIViewRepresentable {
    let webView: WKWebView

    func makeUIView(context: Context) -> WKWebView { webView }
    func updateUIView(_ uiView: WKWebView, context: Context) {}

    // The service retains the page and its login. Media lifecycle is explicit;
    // removing this SwiftUI presentation must not reload or destroy the page.
    static func dismantleUIView(_ uiView: WKWebView, coordinator: ()) {}
}

@MainActor
private struct VideoSettingsView: View {
    @ObservedObject var service: VideoService
    @Environment(\.dismiss) private var dismiss
    @State private var address: String
    @State private var error: String?

    init(service: VideoService) {
        self.service = service
        _address = State(initialValue: service.savedAddress)
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("https://dein-home-assistant.example", text: $address)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    if let error {
                        Text(error).font(.footnote).foregroundStyle(.red)
                    }
                } header: {
                    Text("Eigene HTTPS-Adresse")
                } footer: {
                    Text("Leer lassen, um die eingerichtete HTTPS-Adresse von Home Assistant zu verwenden. Bei einer lokalen HTTP-Adresse versucht CallWebhook, die bestätigte öffentliche HTTPS-Adresse zu ermitteln. Du kannst hier auch die vollständige CallWebhook-Videoadresse einfügen.")
                }

                if let endpoint = service.endpoint {
                    Section("Aktuelle Verbindung") {
                        Text(endpoint.origin.absoluteString)
                            .font(.footnote)
                            .textSelection(.enabled)
                        Text(service.addressSource)
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                }

                Section("Anmeldung") {
                    Text("Melde dich in der Videooberfläche mit deinem Video-Zugang an. Dieser Zugang ist von deiner Home-Assistant-Anmeldung getrennt.")
                    if service.hasSavedVideoLogin {
                        Label("Video-Zugang im iPhone-Schlüsselbund gespeichert", systemImage: "key.fill")
                    }
                    Text("Nach erfolgreicher Anmeldung merkt sich CallWebhook Gerätename und Einladungscode sicher für diesen Videodienst und verbindet dich beim Wiederöffnen automatisch. Mit „Abmelden“ in der Videooberfläche wird dieser gespeicherte Zugang gelöscht.")
                        .foregroundStyle(.secondary)
                }

                Section("Kamera und Mikrofon") {
                    Text("Beim Verlassen der Videoansicht und für Telefonanrufe werden Kamera und Mikrofon freigegeben. Bereits erlaubter Zugriff bleibt in den iOS-Einstellungen gespeichert.")
                    Button("CallWebhook in den iOS-Einstellungen öffnen", action: openAppSettings)
                }
            }
            .navigationTitle("Video-Einstellungen")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Abbrechen") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Speichern") {
                        do {
                            try service.saveAddress(address)
                            dismiss()
                        } catch {
                            self.error = error.localizedDescription
                        }
                    }
                }
            }
        }
    }
}

@MainActor
private func openAppSettings() {
    guard let url = URL(string: UIApplication.openSettingsURLString) else { return }
    UIApplication.shared.open(url)
}
