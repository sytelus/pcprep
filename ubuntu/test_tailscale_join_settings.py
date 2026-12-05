"""Check tailnet and device scoping, verification and manual fallback without credentials."""

import io
import json
import os
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from unittest.mock import call, patch

import tailscale_join_settings as join


class ApiRequestTest(unittest.TestCase):
    @patch.dict(os.environ, {"TS_API_TOKEN": "fixture-token"})
    @patch.object(join, "build_opener")
    def test_uses_bearer_header_and_never_redirects_it(self, build):
        build.return_value.open.side_effect = [io.BytesIO(b'{"magicDNS":false}'), io.BytesIO(b"")]
        path = "tailnet/tailnetABC/dns/preferences"
        self.assertEqual(join.api_request(path), {"magicDNS": False})
        join.api_request(path, {"magicDNS": True})
        read, write = (op.args[0] for op in build.return_value.open.call_args_list)
        self.assertEqual(read.full_url, "https://api.tailscale.com/api/v2/" + path)
        self.assertEqual(read.get_method(), "GET")
        self.assertEqual(read.get_header("Authorization"), "Bearer fixture-token")
        self.assertEqual(write.get_method(), "POST")
        self.assertEqual(json.loads(write.data), {"magicDNS": True})
        handler = build.call_args.args[0]
        self.assertIsNone(handler.redirect_request(read, None, 302, "", {}, "https://other.invalid"))


class JoinSettingsTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(redirect_stdout(io.StringIO()))
        self.messages = stack.enter_context(redirect_stderr(io.StringIO()))
        stack.enter_context(patch.dict(os.environ, {"TS_API_TOKEN": "fixture"}))
        self.api = stack.enter_context(patch.object(join, "api_request"))
        self.status = {
            "BackendState": "Running",
            "Self": {"Online": True, "ID": "nodeABC", "DNSName": "box.example.ts.net.",
                     "TailscaleIPs": ["100.64.0.1"]},
            "CurrentTailnet": {"Name": "test", "StableID": "tailnetABC", "MagicDNSEnabled": False},
        }
        self.dns = "tailnet/tailnetABC/dns/preferences"
        self.device = "device/nodeABC"

    def run_settings(self):
        return join.admin_settings(self.status, "box")

    def test_changes_are_scoped_and_read_back(self):
        self.api.side_effect = [
            {"magicDNS": False}, None, {"magicDNS": True},
            {"keyExpiryDisabled": False}, None, {"keyExpiryDisabled": True},
        ]
        self.assertEqual(self.run_settings(), 0)
        self.assertEqual(self.api.call_args_list, [
            call(self.dns), call(self.dns, {"magicDNS": True}), call(self.dns),
            call(self.device), call(self.device + "/key", {"keyExpiryDisabled": True}), call(self.device),
        ])

    def test_no_writes_when_both_settings_are_already_correct(self):
        self.api.side_effect = [{"magicDNS": True}, {"keyExpiryDisabled": True}]
        self.assertEqual(self.run_settings(), 0)
        self.assertEqual(self.api.call_args_list, [call(self.dns), call(self.device)])

    def test_no_token_or_expiry_date_is_not_proof_of_disabled_expiry(self):
        del os.environ["TS_API_TOKEN"]
        self.assertEqual(self.run_settings(), 2)
        self.api.assert_not_called()
        self.assertIn("/admin/dns", self.messages.getvalue())
        self.assertIn("box.example.ts.net (100.64.0.1)", self.messages.getvalue())
        self.assertIn("Disable key expiry", self.messages.getvalue())

    def test_denied_dns_scope_still_configures_device_expiry(self):
        self.api.side_effect = [ValueError("HTTP 403"), {"keyExpiryDisabled": False}, None,
                                {"keyExpiryDisabled": True}]
        self.assertEqual(self.run_settings(), 2)
        self.assertIn("HTTP 403", self.messages.getvalue())
        self.assertNotIn("/admin/machines", self.messages.getvalue())
        self.assertIn(call(self.device + "/key", {"keyExpiryDisabled": True}), self.api.call_args_list)

    def test_does_not_guess_tailnet_or_accept_an_unverified_write(self):
        del self.status["CurrentTailnet"]["StableID"]
        self.api.side_effect = [{"keyExpiryDisabled": False}, None, {"keyExpiryDisabled": False}]
        self.assertEqual(self.run_settings(), 2)
        self.assertEqual(self.api.call_args_list, [
            call(self.device), call(self.device + "/key", {"keyExpiryDisabled": True}), call(self.device),
        ])
        self.assertIn("stable tailnet ID", self.messages.getvalue())
        self.assertIn("API did not confirm", self.messages.getvalue())

    def test_locally_enabled_dns_skips_dns_api_and_missing_field_requires_manual_check(self):
        self.status["CurrentTailnet"]["MagicDNSEnabled"] = True
        self.api.return_value = {}
        self.assertEqual(self.run_settings(), 2)
        self.api.assert_called_once_with(self.device)
        self.assertNotIn("/admin/dns", self.messages.getvalue())

    def test_disconnected_status_cannot_change_admin_settings(self):
        self.status["Self"]["Online"] = False
        with self.assertRaisesRegex(ValueError, "online connection"):
            self.run_settings()
        self.api.assert_not_called()


if __name__ == "__main__":
    unittest.main()
