"""Static regression checks for HA presence reporting; no calls or HA writes."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1] / "CallWebhook"

class HACallPresenceTests(unittest.TestCase):
    def setUp(self):
        self.monitor = (ROOT / "CallMonitor.swift").read_text()
        self.sip = (ROOT / "SIPService.swift").read_text()

    def test_sip_lifecycle_drives_ha_even_without_callkit(self):
        self.assertIn("@Published private(set) var haCallPhase", self.sip)
        self.assertIn("SIPService.shared.$haCallPhase", self.monitor)
        self.assertIn(".removeDuplicates()", self.monitor)
        self.assertIn("self?.evaluateAndSend()", self.monitor)
        outgoing = self.sip.split("func call(_ number:", 1)[1].split("func sendDTMF", 1)[0]
        self.assertIn("core.callkitEnabled = false", outgoing)
        self.assertIn("setHACallPhase(.dialingOrRinging)", outgoing)
        self.assertIn('state.contains("streamsrunning") || state == "connected" {\n            setHACallPhase(.connected)', self.sip)
        self.assertIn('state.contains("error") {\n            setHACallPhase(.idle)', self.sip)
        self.assertIn('state == "end" || state.contains("released") {\n            setHACallPhase(.idle)', self.sip)
        self.assertIn("finishHistory(reason: incoming ? \"declined\" : \"cancelled\")\n        setHACallPhase(.idle)", self.sip)

    def test_sources_are_combined_and_mode_preserved(self):
        self.assertIn("!$0.hasEnded && (ringingMode || $0.hasConnected)", self.monitor)
        self.assertIn("ringingMode ? sipPhase != .idle : sipPhase == .connected", self.monitor)
        self.assertIn("let nowActive = nativeActive || sipActive", self.monitor)
        self.assertIn("guard force || nowActive != active", self.monitor)
        self.assertIn("api/services/input_boolean/", self.monitor)
        self.assertIn("await previous?.value", self.monitor)

    def test_periodic_sip_iteration_does_not_publish_unchanged_phase(self):
        self.assertIn("guard haCallPhase != phase else { return }", self.sip)

if __name__ == "__main__":
    unittest.main()
