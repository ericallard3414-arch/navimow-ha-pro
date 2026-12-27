"""Offline regression tests for private-cloud authentication (no HA or network)."""

import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


# Import the real API/const modules without executing HA's integration setup.
PACKAGE = "_navimow_auth_test_integration"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "navimow_ha_pro")]
sys.modules[PACKAGE] = package
const = importlib.import_module(f"{PACKAGE}.const")
passport = importlib.import_module(f"{PACKAGE}.api.passport")
client = importlib.import_module(f"{PACKAGE}.api.client")

ORE = "api-passport-ore.willand.com"
US_LEGACY = "api-passport-us.ninebot.com"
ORE_LEGACY = "api-passport-ore.ninebot.com"
VERSION_REJECTED = {"resultCode": "90060", "resultDesc": "App version too low"}
WRONG_PASSWORD = {"resultCode": "90001", "resultDesc": "Invalid credentials"}
NOT_HERE = {"resultCode": "00002", "resultDesc": "Account not found"}
SUCCESS = {
    "resultCode": "90000",
    "data": {"access_token": "new-access", "refresh_token": "new-refresh"},
}


class PassportTests(unittest.TestCase):
    def test_north_american_host_priority_and_alias(self):
        self.assertEqual(const.passport_hosts("us"), (ORE, US_LEGACY, ORE_LEGACY))
        self.assertEqual(const.passport_hosts("ore"), const.passport_hosts("us"))
        self.assertLess(const.ALL_PASSPORT_HOSTS.index(ORE), const.ALL_PASSPORT_HOSTS.index(US_LEGACY))
        self.assertEqual(const.passport_hosts("fra")[0], "api-passport-fra.willand.com")
        self.assertEqual(const.passport_hosts("sg")[0], "api-passport-sg.willand.com")
        self.assertEqual(const.passport_hosts("bj")[0], "api-passport-bj.willand.com")
        self.assertEqual(passport.APP_VERSION, "403000003")

    @patch.object(passport, "_post", return_value={**SUCCESS, "data": {**SUCCESS["data"], "region": "ore"}})
    def test_login_uses_confirmed_host_and_preserves_region(self, post):
        tokens = passport.login("test@example.invalid", "test-password", "ore")
        post.assert_called_once()
        self.assertEqual(post.call_args.args[2], ORE)
        self.assertEqual(tokens.region, "us")
        self.assertEqual(tokens.account_region, "ore")

    @patch.object(passport, "_post", side_effect=[VERSION_REJECTED, SUCCESS])
    def test_login_falls_back_on_version_rejection(self, post):
        tokens = passport.login("test@example.invalid", "test-password", "us")
        self.assertEqual(tokens.access_token, "new-access")
        self.assertEqual([c.args[2] for c in post.call_args_list], [ORE, US_LEGACY])

    @patch.object(passport, "_post", side_effect=[NOT_HERE, SUCCESS])
    def test_login_still_falls_back_on_account_not_found(self, post):
        passport.login("test@example.invalid", "test-password", "us")
        self.assertEqual([c.args[2] for c in post.call_args_list], [ORE, US_LEGACY])

    @patch.object(passport, "_post", return_value=WRONG_PASSWORD)
    def test_bad_credentials_stop_immediately(self, post):
        with self.assertRaises(passport.PassportAuthError) as err:
            passport.login("test@example.invalid", "bad-password", "us")
        self.assertEqual(err.exception.code, "90001")
        post.assert_called_once()

    @patch.object(passport, "lookup_region", return_value=None)
    @patch.object(passport, "_post", return_value=VERSION_REJECTED)
    def test_exhausted_login_preserves_version_error(self, post, lookup):
        with self.assertRaises(passport.PassportAuthError) as err:
            passport.login("test@example.invalid", "test-password", "us")
        self.assertEqual(err.exception.code, "90060")
        self.assertEqual(post.call_count, 3)
        lookup.assert_called_once()

    @patch.object(passport, "_post", side_effect=[VERSION_REJECTED, SUCCESS])
    def test_refresh_uses_regional_fallback_and_preserves_identity(self, post):
        old = passport.Tokens("old-a", "old-r", "uuid", "us", "ore")
        new = passport.refresh(old)
        self.assertEqual([c.args[2] for c in post.call_args_list], [ORE, US_LEGACY])
        self.assertEqual(new, passport.Tokens("new-access", "new-refresh", "uuid", "us", "ore"))

    @patch.object(passport, "_post", return_value=WRONG_PASSWORD)
    def test_refresh_does_not_retry_other_authentication_errors(self, post):
        with self.assertRaises(passport.PassportAuthError) as err:
            passport.refresh(passport.Tokens("old-a", "old-r", region="us"))
        self.assertEqual(err.exception.code, "90001")
        post.assert_called_once()

    @patch.object(passport, "_post", return_value=VERSION_REJECTED)
    def test_refresh_fallback_is_bounded(self, post):
        with self.assertRaises(passport.PassportAuthError) as err:
            passport.refresh(passport.Tokens("old-a", "old-r", region="us"))
        self.assertEqual(err.exception.code, "90060")
        self.assertEqual(post.call_count, 3)


class CloudSessionTests(unittest.TestCase):
    def setUp(self):
        self.cloud = client.NavimowCloudClient(
            "test-device", tokens=passport.Tokens("old-a", "old-r", region="us"),
            uid="old-uid", region="us",
        )

    def test_session_expiry_refreshes_and_retries_with_new_identity(self):
        new = passport.Tokens("new-access", "new-refresh", "uuid", "us", "ore")
        with patch.object(passport, "refresh", return_value=new) as refresh, patch.object(
            self.cloud, "_raw", side_effect=[
                {"code": 401903, "desc": "Session expired"},
                {"code": 1, "data": {"uid": "new-uid"}},
                {"code": 1, "data": {"height": 65}},
            ],
        ) as raw:
            self.assertEqual(self.cloud.call("/test/settings"), {"height": 65})
        refresh.assert_called_once()
        self.assertEqual(raw.call_count, 3)
        self.assertEqual(raw.call_args_list[1].args[0], "/user/user/login")
        self.assertEqual(raw.call_args_list[2].args[1]["access_token"], "new-access")
        self.assertEqual(raw.call_args_list[2].args[1]["uid"], "new-uid")

    def test_retry_failure_reports_new_business_error(self):
        with patch.object(self.cloud, "_reauth") as reauth, patch.object(
            self.cloud, "_raw", side_effect=[
                {"code": 401903, "desc": "Session expired"},
                {"code": 5001, "desc": "Mower unavailable"},
            ],
        ) as raw:
            with self.assertRaises(client.NavimowError) as err:
                self.cloud.call("/test/settings")
        self.assertNotIsInstance(err.exception, client.NavimowAuthError)
        self.assertEqual(err.exception.code, 5001)
        self.assertEqual(err.exception.desc, "Mower unavailable")
        reauth.assert_called_once()
        self.assertEqual(raw.call_count, 2)

    def test_repeated_expiry_is_not_retried_indefinitely(self):
        with patch.object(self.cloud, "_reauth") as reauth, patch.object(
            self.cloud, "_raw", return_value={"code": 401903, "desc": "Session expired"}
        ) as raw:
            with self.assertRaises(client.NavimowAuthError) as err:
                self.cloud.call("/test/settings")
        self.assertEqual(err.exception.code, 401903)
        reauth.assert_called_once()
        self.assertEqual(raw.call_count, 2)

    def test_failed_passport_refresh_is_reported_as_auth_error(self):
        with patch.object(passport, "refresh", side_effect=passport.PassportAuthError("90060", "App version too low")), patch.object(
            self.cloud, "_raw", return_value={"code": 401903, "desc": "Session expired"}
        ) as raw:
            with self.assertRaises(client.NavimowAuthError) as err:
                self.cloud.call("/test/settings")
        self.assertEqual(err.exception.code, "90060")
        self.assertIn("passport refresh failed", err.exception.desc)
        raw.assert_called_once()


if __name__ == "__main__":
    unittest.main()
