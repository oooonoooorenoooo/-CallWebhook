import Foundation

enum VideoAddressError: LocalizedError, Equatable {
    case httpsRequired
    case invalidAddress
    case untrustedDiscovery

    var errorDescription: String? {
        switch self {
        case .httpsRequired:
            return "Für Video wird eine HTTPS-Adresse mit gültigem Zertifikat benötigt."
        case .invalidAddress:
            return "Bitte die HTTPS-Adresse von Home Assistant oder die vollständige CallWebhook-Videoadresse ohne Zugangsdaten, Suchparameter oder Sprungmarke eingeben."
        case .untrustedDiscovery:
            return "Home Assistant hat keine eigene öffentliche HTTPS-Adresse für Video bestätigt."
        }
    }
}

/// The existing HA integration exposes exactly this page and its own video login.
/// No Home Assistant credential belongs in this URL or in the web view.
struct VideoEndpoint: Equatable {
    static let relayPath = "/api/callwebhook/push-relay"
    static let pagePath = relayPath + "/video/"

    let origin: URL
    let pageURL: URL

    init(userInput: String) throws {
        try self.init(input: userInput, acceptsPagePath: true)
    }

    init(operatorPublicURL: String) throws {
        try self.init(input: operatorPublicURL, acceptsPagePath: false)
    }

    private init(input: String, acceptsPagePath: Bool) throws {
        let value = input.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty, !value.contains("\\"),
              value.rangeOfCharacter(from: .controlCharacters) == nil,
              var components = URLComponents(string: value) else {
            throw VideoAddressError.invalidAddress
        }
        guard components.scheme?.lowercased() == "https" else {
            throw VideoAddressError.httpsRequired
        }
        guard let host = components.host, !host.isEmpty,
              host.rangeOfCharacter(from: .whitespacesAndNewlines) == nil,
              components.user == nil, components.password == nil,
              components.query == nil, components.fragment == nil,
              components.port.map({ (1...65535).contains($0) }) ?? true else {
            throw VideoAddressError.invalidAddress
        }
        var allowedPaths: Set<String> = ["", "/", Self.relayPath, Self.relayPath + "/"]
        if acceptsPagePath {
            allowedPaths.insert(Self.pagePath)
            allowedPaths.insert(String(Self.pagePath.dropLast()))
        }
        guard allowedPaths.contains(components.percentEncodedPath) else {
            throw VideoAddressError.invalidAddress
        }
        components.scheme = "https"
        components.host = host.lowercased()
        if components.port == 443 { components.port = nil }
        components.path = ""
        guard let origin = components.url else { throw VideoAddressError.invalidAddress }
        components.path = Self.pagePath
        guard let pageURL = components.url else { throw VideoAddressError.invalidAddress }
        self.origin = origin
        self.pageURL = pageURL
    }

    /// Only an authenticated response from the configured operator HA may supply
    /// a different HTTPS origin. Push availability is deliberately irrelevant.
    static func discover(from data: Data) throws -> VideoEndpoint {
        struct Response: Decodable {
            let isOperator: Bool?
            let publicURL: String?
            enum CodingKeys: String, CodingKey {
                case isOperator = "operator"
                case publicURL = "public_url"
            }
        }
        guard let response = try? JSONDecoder().decode(Response.self, from: data),
              response.isOperator == true, let address = response.publicURL else {
            throw VideoAddressError.untrustedDiscovery
        }
        return try VideoEndpoint(operatorPublicURL: address)
    }

    func trustsNavigation(_ url: URL, isMainFrame: Bool) -> Bool {
        guard isMainFrame, let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              components.user == nil, components.password == nil, components.query == nil,
              components.port.map({ (1...65535).contains($0) }) ?? true,
              components.percentEncodedPath == Self.pagePath else { return false }
        return trustsMediaOrigin(scheme: components.scheme ?? "", host: components.host ?? "",
                                 port: components.port ?? 443, isMainFrame: true)
    }

    func trustsMediaOrigin(scheme: String, host: String, port: Int, isMainFrame: Bool) -> Bool {
        guard isMainFrame, scheme.lowercased() == "https", port >= 0,
              canonicalHost(host) == canonicalHost(origin.host ?? "") else { return false }
        // WKSecurityOrigin uses zero when no explicit port is present.
        return (port == 0 ? 443 : port) == (origin.port ?? 443)
    }

    private func canonicalHost(_ host: String) -> String {
        host.lowercased().trimmingCharacters(in: CharacterSet(charactersIn: "[]"))
    }
}

enum VideoAppActivity {
    case active, inactive, background
}

/// The real video client reports these fields only after a successful login.
/// Session tokens and optional device/push metadata are deliberately excluded.
struct VideoSavedLogin: Codable, Equatable {
    let name: String
    let code: String

    init?(name: String, code: String) {
        let name = name.trimmingCharacters(in: .whitespacesAndNewlines)
        let code = code.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty, !code.isEmpty, name.utf16.count <= 40, code.utf16.count <= 64,
              name.rangeOfCharacter(from: .controlCharacters) == nil,
              code.rangeOfCharacter(from: .controlCharacters) == nil else { return nil }
        self.name = name
        self.code = code
    }

    init?(message: [String: Any]) {
        guard let name = message["name"] as? String, let code = message["code"] as? String else { return nil }
        self.init(name: name, code: code)
    }
}

/// Permission dialogs make the scene inactive. Only a genuine background
/// transition, leaving the video screen, or a telephone call pauses its media.
struct VideoLifecycle: Equatable {
    private(set) var isVisible = false
    private(set) var isInBackground = false
    private(set) var phoneCallInProgress = false

    var permitsMedia: Bool { isVisible && !isInBackground && !phoneCallInProgress }
    var mustStopCapture: Bool { !isVisible || phoneCallInProgress }

    mutating func setVisible(_ value: Bool) { isVisible = value }
    mutating func setPhoneCallInProgress(_ value: Bool) { phoneCallInProgress = value }

    mutating func setActivity(_ activity: VideoAppActivity) {
        switch activity {
        case .active: isInBackground = false
        case .background: isInBackground = true
        case .inactive: break
        }
    }
}
