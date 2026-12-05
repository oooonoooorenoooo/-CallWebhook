import Foundation

/// No WebKit instance, network request, camera or microphone is created here.
@main
struct VideoURLPolicyTests {
    static let relayPath = "/api/callwebhook/push-relay"
    static let pagePath = relayPath + "/video/"
    static let origin = "https://video.example.test"

    static func main() throws {
        try acceptedAddressesResolveToOnePage()
        rejectedAddressesCannotCarryCredentialsOrChangeTheRoute()
        try discoveryRequiresTheOperatorButNotPushAvailability()
        try navigationStaysOnTheExactMainFramePage()
        try mediaPermissionRequiresTheSameOriginAndMainFrame()
        permissionDialogKeepsTheForegroundSessionEligible()
        backgroundNeedsAnActualForegroundTransition()
        closingTheViewAndTelephoneCallsKeepMediaSuspended()
        try successfulLoginStoresOnlyTheActualCredentialFields()
        invalidLoginMessagesCannotEnterTheKeychain()
        print("Video URL, media-origin, lifecycle and credential policy tests passed")
    }

    static func url(_ value: String) -> URL {
        guard let value = URL(string: value) else {
            preconditionFailure("Invalid URL in test fixture: \(value)")
        }
        return value
    }

    static func rejects<Value>(_ description: String, _ operation: () throws -> Value) {
        do {
            _ = try operation()
            preconditionFailure("Expected rejection: \(description)")
        } catch { }
    }

    static func acceptedAddressesResolveToOnePage() throws {
        let expected = try VideoEndpoint(userInput: origin)
        precondition(expected.origin.absoluteString == origin)
        precondition(expected.pageURL.absoluteString == origin + pagePath)
        for address in [origin, origin + "/", origin + relayPath, origin + relayPath + "/",
                        origin + pagePath, origin + String(pagePath.dropLast()),
                        "HTTPS://VIDEO.EXAMPLE.TEST:443" + pagePath,
                        "  \(origin)\(relayPath)\n"] {
            let endpoint = try VideoEndpoint(userInput: address)
            precondition(endpoint == expected, "Address did not resolve to the canonical page: \(address)")
        }

        let custom = try VideoEndpoint(userInput: "https://video.example.test:8443" + relayPath)
        precondition(custom.origin.port == 8443)
        precondition(custom.pageURL.absoluteString == "https://video.example.test:8443" + pagePath)
        precondition(custom != expected, "A different HTTPS port is a different origin")

        let ipv6 = try VideoEndpoint(userInput: "https://[2001:db8::1]:8443" + pagePath)
        precondition(ipv6.trustsMediaOrigin(scheme: "https", host: "2001:db8::1", port: 8443, isMainFrame: true))
        precondition(ipv6.trustsMediaOrigin(scheme: "https", host: "[2001:db8::1]", port: 8443, isMainFrame: true))
        precondition(!ipv6.trustsMediaOrigin(scheme: "https", host: "2001:db8::2", port: 8443, isMainFrame: true))
    }

    static func rejectedAddressesCannotCarryCredentialsOrChangeTheRoute() {
        for address in ["", "video.example.test", "//video.example.test", "http://video.example.test",
                        "file:///video/", "javascript:alert(1)", "https://",
                        "https://user:password@video.example.test", "https://user@video.example.test",
                        origin + "?token=synthetic", origin + "?", origin + "#fragment", origin + "#",
                        origin + "/video/", origin + "/api/", origin + pagePath + "app.js",
                        origin + relayPath + "/../video/", origin + "/api%2Fcallwebhook/push-relay",
                        origin + relayPath + "/%76ideo/", origin + "\\video\\",
                        "https://video.example.test:0", "https://video.example.test:65536",
                        "https://video.\nexample.test"] {
            rejects(address) { try VideoEndpoint(userInput: address) }
        }
        rejects("Discovery may not silently accept a page URL") {
            try VideoEndpoint(operatorPublicURL: origin + pagePath)
        }
    }

    static func discoveryRequiresTheOperatorButNotPushAvailability() throws {
        let expected = try VideoEndpoint(userInput: origin)
        for availability in ["true", "false"] {
            let body = """
                {"operator":true,"available":\(availability),"public_url":"\(origin)\(relayPath)"}
                """
            let discovered = try VideoEndpoint.discover(from: Data(body.utf8))
            precondition(discovered == expected, "Video discovery must not depend on APNs push availability")
        }
        for body in ["{}", "not JSON", "[]",
                     "{\"operator\":false,\"available\":true,\"public_url\":\"\(origin)\(relayPath)\"}",
                     "{\"operator\":\"true\",\"public_url\":\"\(origin)\(relayPath)\"}",
                     "{\"public_url\":\"\(origin)\(relayPath)\"}",
                     "{\"operator\":true}",
                     "{\"operator\":true,\"public_url\":\"http://video.example.test\"}",
                     "{\"operator\":true,\"public_url\":\"\(origin)\(relayPath)?token=synthetic\"}"] {
            rejects("Untrusted discovery response") { try VideoEndpoint.discover(from: Data(body.utf8)) }
        }
    }

    static func navigationStaysOnTheExactMainFramePage() throws {
        let endpoint = try VideoEndpoint(userInput: origin)
        for address in [origin + pagePath, origin + pagePath + "#controls",
                        "https://VIDEO.EXAMPLE.TEST:443" + pagePath] {
            precondition(endpoint.trustsNavigation(url(address), isMainFrame: true), address)
        }
        precondition(!endpoint.trustsNavigation(endpoint.pageURL, isMainFrame: false),
                     "An embedded frame must not inherit the main page's navigation grant")
        for address in ["https://other.example.test" + pagePath,
                        "https://video.example.test.attacker.test" + pagePath,
                        "https://video.example.test:0" + pagePath,
                        "https://video.example.test:8443" + pagePath,
                        "http://video.example.test" + pagePath,
                        "https://user:password@video.example.test" + pagePath,
                        origin, origin + relayPath, origin + String(pagePath.dropLast()),
                        origin + pagePath + "app.js", origin + pagePath + "../",
                        origin + relayPath + "/%76ideo/", origin + pagePath + "?",
                        origin + pagePath + "?token=synthetic", "about:blank", "file:///video/"] {
            precondition(!endpoint.trustsNavigation(url(address), isMainFrame: true),
                         "Navigation escaped the trusted page: \(address)")
        }
    }

    static func mediaPermissionRequiresTheSameOriginAndMainFrame() throws {
        let endpoint = try VideoEndpoint(userInput: origin)
        for port in [0, 443] {
            precondition(endpoint.trustsMediaOrigin(scheme: "HTTPS", host: "VIDEO.EXAMPLE.TEST",
                                                   port: port, isMainFrame: true))
        }
        for (scheme, host, port, mainFrame) in [
            ("http", "video.example.test", 443, true),
            ("https", "video.example.test.attacker.test", 443, true),
            ("https", "other.example.test", 443, true),
            ("https", "", 443, true),
            ("https", "video.example.test", 8443, true),
            ("https", "video.example.test", -1, true),
            ("https", "video.example.test", 443, false)
        ] {
            precondition(!endpoint.trustsMediaOrigin(scheme: scheme, host: host, port: port, isMainFrame: mainFrame),
                         "Untrusted media origin was granted: \(scheme)://\(host):\(port), mainFrame=\(mainFrame)")
        }

        let custom = try VideoEndpoint(userInput: "https://video.example.test:8443")
        precondition(custom.trustsMediaOrigin(scheme: "https", host: "video.example.test", port: 8443, isMainFrame: true))
        for port in [0, 443, 8444] {
            precondition(!custom.trustsMediaOrigin(scheme: "https", host: "video.example.test", port: port, isMainFrame: true),
                         "The default port must not alias an explicitly configured nonstandard port")
        }
    }

    static func permissionDialogKeepsTheForegroundSessionEligible() {
        var state = VideoLifecycle()
        precondition(!state.permitsMedia, "Constructing a video service must not start capture")
        state.setVisible(true)
        state.setActivity(.active)
        precondition(state.permitsMedia)
        let beforeDialog = state
        state.setActivity(.inactive)
        precondition(state == beforeDialog && state.permitsMedia,
                     "A native permission dialog must not suspend an otherwise active video session")
        state.setActivity(.active)
        precondition(state == beforeDialog && state.permitsMedia)
    }

    static func backgroundNeedsAnActualForegroundTransition() {
        var state = VideoLifecycle()
        state.setVisible(true)
        state.setActivity(.active)
        state.setActivity(.background)
        precondition(!state.permitsMedia)
        let background = state
        state.setActivity(.inactive)
        precondition(state == background && !state.permitsMedia,
                     "Returning through inactive must not resume a backgrounded session early")
        state.setVisible(true)
        precondition(!state.permitsMedia, "A repeated appear event cannot override background suspension")
        state.setActivity(.active)
        precondition(state.permitsMedia)
    }

    static func closingTheViewAndTelephoneCallsKeepMediaSuspended() {
        var state = VideoLifecycle()
        state.setVisible(true)
        precondition(state.permitsMedia)
        state.setPhoneCallInProgress(true)
        precondition(!state.permitsMedia)
        state.setActivity(.inactive)
        state.setActivity(.active)
        precondition(!state.permitsMedia, "App activation must not override an ongoing telephone call")
        state.setVisible(false)
        state.setPhoneCallInProgress(false)
        precondition(!state.permitsMedia, "Ending a telephone call must not capture from a closed video view")
        state.setVisible(true)
        precondition(state.permitsMedia)

        state.setActivity(.background)
        state.setPhoneCallInProgress(true)
        state.setPhoneCallInProgress(false)
        precondition(!state.permitsMedia, "Ending a telephone call must not override background suspension")
        state.setVisible(false)
        state.setActivity(.active)
        precondition(!state.permitsMedia)
        state.setVisible(true)
        precondition(state.permitsMedia, "Reopening an eligible foreground session may resume its media")
    }

    static func successfulLoginStoresOnlyTheActualCredentialFields() throws {
        let message: [String: Any] = ["name": "  Mein iPhone  ", "code": "  synthetic-invitation  ",
            "token": "must-not-be-persisted", "device_token": "also-not-persisted", "platform": "ios"]
        guard let login = VideoSavedLogin(message: message) else {
            preconditionFailure("The successful client's name/code fields must be accepted")
        }
        precondition(login.name == "Mein iPhone" && login.code == "synthetic-invitation")
        let encoded = try JSONEncoder().encode(login)
        let object = try JSONSerialization.jsonObject(with: encoded) as! [String: Any]
        precondition(Set(object.keys) == ["name", "code"], "Never persist session or native-push metadata")
        let decoded = try JSONDecoder().decode(VideoSavedLogin.self, from: encoded)
        precondition(decoded == login)

        precondition(VideoSavedLogin(name: String(repeating: "n", count: 40),
                                     code: String(repeating: "c", count: 64)) != nil)
        precondition(VideoSavedLogin(name: String(repeating: "📱", count: 20), code: "synthetic") != nil)
        precondition(VideoSavedLogin(name: String(repeating: "📱", count: 21), code: "synthetic") == nil,
                     "The actual HTML maxlength is measured in UTF-16 code units")
        precondition(VideoSavedLogin(name: "iPhone", code: String(repeating: "📱", count: 32)) != nil)
        precondition(VideoSavedLogin(name: "iPhone", code: String(repeating: "📱", count: 33)) == nil)
    }

    static func invalidLoginMessagesCannotEnterTheKeychain() {
        let invalid: [[String: Any]] = [[:], ["name": "iPhone"], ["code": "synthetic"],
            ["name": 42, "code": "synthetic"], ["name": "iPhone", "code": true],
            ["name": "", "code": "synthetic"], ["name": "iPhone", "code": "  "],
            ["name": "Bad\nName", "code": "synthetic"], ["name": "iPhone", "code": "bad\u{0000}code"],
            ["name": String(repeating: "n", count: 41), "code": "synthetic"],
            ["name": "iPhone", "code": String(repeating: "c", count: 65)]]
        for message in invalid {
            precondition(VideoSavedLogin(message: message) == nil,
                         "Malformed or oversized bridge credentials must not be persisted")
        }
    }
}
