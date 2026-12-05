# iPhone video client

The iPhone app opens the existing CallWebhook Video service from **Zifferblatt → Video** or **Extras → Video öffnen**. Its five tab identifiers, telephone routing and mailbox behavior stay intact.

The service page is `/api/callwebhook/push-relay/video/`. It must be available over HTTPS with a valid certificate. The app uses the configured HTTPS Home Assistant origin or an authenticated `operator: true` discovery response from that Home Assistant. An optional HTTPS address in Video settings supports installations where discovery is unavailable. The common APNs relay URL is not assumed to be the user's video server.

## Login and foreground availability

The existing page asks once for a device name and invitation code. After a successful login, its `callwebhookCredentials` message supplies those two values to the app. The app validates them and saves them in an origin-specific Keychain account. Home Assistant credentials are never passed to the video web view. The video device's own explicit logout deletes its saved login.

The web view and its website store persist across screen presentations. After the first successful setup, the app restores video presence on a foreground app launch even before the Video screen is opened. Explicit logout disables that automatic start. The updated web client exposes `cwConnectVideo({name, code})` for automatic login/recovery and `cwEndVideo()` for ending a call without logging the service out. For the original client, the app uses the actual existing login form and `end()` function as compatibility paths. Neither path fabricates a device token or opts into an undocumented native push/CallKit protocol.

Incoming video calls can open the video view while the iPhone app is in the foreground. This implementation does not register a new background video push service. iOS may suspend WebKit when the app is in the background.

## Media and trust boundaries

Media permission and script messages are accepted only from the configured HTTPS origin, exact video page and main frame. Camera/microphone permission remains controlled by iOS. Visibility and telephone-call guards prevent capture while Video is closed or a telephone call is being set up. This includes Siri/CarPlay's separate dialer.

An `.inactive` scene alone does not interrupt video, because a permission dialog can cause that state. Real background, page close and telephone-call transitions apply the corresponding media policy. The video integration does not override `AVAudioSession`; existing SIP/CallKit audio management remains in charge of telephone calls.

## Validation

`check-mailbox.yml` executes the Foundation-only URL, credential and lifecycle tests, the existing mailbox tests, and a complete unsigned iPhone build with Xcode 27.2. These checks do not replace a real two-device video call. The Home Assistant web-client update has separate executable recovery and installer tests.
