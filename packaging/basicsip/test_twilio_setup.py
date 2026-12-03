"""Exercise wizard safety with a fake provider and wallet, without live resources."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from twilio_api import TwilioError
from twilio_setup import KwsecretWallet, Setup, SetupError, exclusive, expected_user, wallet_name


ACCOUNT = "AC" + "a" * 32
DOMAIN = "SD" + "d" * 32
CREDENTIAL_LIST = "CL" + "c" * 32
CREDENTIAL = "CR" + "b" * 32
IP_ACL = "AL" + "f" * 32
NUMBER = "PN" + "e" * 32
CALL = "CA" + "f" * 32
PHONE = "+12025550123"
HANDLER = "https://voice.example.invalid/approved"


class FakeWallet(dict):
    read = dict.get
    store = dict.__setitem__


class FakeTwilio:
    def __init__(self):
        self.domain = None
        self.credential_list = None
        self.credentials = []
        self.mappings = {"Registrations": [], "Calls": []}
        self.ip_acls = []
        self.writes = []
        self.lose_list_reply = False
        self.lose_call_reply = False
        self.lose_route_reply = False
        self.lose_calls_mapping_reply = False
        self.add_acl_after_calls_mapping = False
        self.call_status = "queued"
        self.number = {"sid": NUMBER, "phone_number": PHONE, "capabilities": {"voice": True},
                       "voice_url": "", "voice_method": "POST", "trunk_sid": None,
                       "voice_application_sid": None}

    def validate_account(self):
        pass

    def list_domains(self):
        return [dict(self.domain)] if self.domain else []

    def get_domain(self, sid):
        return dict(self.domain)

    def create_domain(self, domain, friendly_name):
        self.writes.append("domain")
        self.domain = {"sid": DOMAIN, "domain_name": domain, "friendly_name": friendly_name,
                       "sip_registration": True, "secure": True, "voice_url": "", "voice_method": "POST",
                       "auth_type": None}
        return dict(self.domain)

    def list_credential_lists(self):
        return [dict(self.credential_list)] if self.credential_list else []

    def create_credential_list(self, friendly_name):
        self.writes.append("list")
        self.credential_list = {"sid": CREDENTIAL_LIST, "friendly_name": friendly_name}
        if self.lose_list_reply:
            raise TwilioError("Uncertain request", ambiguous=True)
        return dict(self.credential_list)

    def list_credentials(self, list_sid):
        return list(self.credentials)

    def create_credential(self, list_sid, username, password):
        self.writes.append("credential")
        credential = {"sid": CREDENTIAL, "username": username}
        self.credentials.append(credential)
        return credential

    def list_mappings(self, domain_sid, purpose):
        return list(self.mappings[purpose])

    def list_ip_acl_mappings(self, domain_sid):
        return list(self.ip_acls)

    def create_mapping(self, domain_sid, purpose, list_sid):
        self.writes.append(purpose)
        if purpose == "Calls":
            if self.lose_calls_mapping_reply:
                raise TwilioError("Uncertain request", ambiguous=True)
            self.domain["auth_type"] = "CREDENTIAL_LIST"
            if self.add_acl_after_calls_mapping:
                self.ip_acls.append({"sid": IP_ACL})
        self.mappings[purpose].append({"sid": list_sid})
        return {"sid": list_sid}

    def list_numbers(self):
        return [dict(self.number)]

    def get_number(self, sid):
        return dict(self.number)

    def set_number_voice_url(self, sid, url):
        self.writes.append("inbound route")
        self.number["voice_url"] = url
        if self.lose_route_reply:
            raise TwilioError("Uncertain request", ambiguous=True)
        return dict(self.number)

    def set_domain_voice_url(self, sid, url):
        self.writes.append("outbound route")
        self.domain["voice_url"] = url
        return dict(self.domain)

    def create_speaking_call(self, domain, username, number):
        self.writes.append("speaking call")
        if self.lose_call_reply:
            raise TwilioError("Uncertain request", ambiguous=True)
        return {"sid": CALL}

    def get_call(self, sid):
        return {"sid": sid, "status": self.call_status}


class SetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.root = self.home / "isolated"
        self.wallet, self.api = FakeWallet(), FakeTwilio()
        self.secret = secrets.token_urlsafe(30)
        self.setup = Setup(self.root, lambda: self.wallet, lambda *args: self.api)

    def preview(self):
        return self.setup.preview(ACCOUNT, ACCOUNT, self.secret, "ashburn")

    def provision(self, preview=None, secret=None):
        return self.setup.provision(ACCOUNT, ACCOUNT, self.secret if secret is None else secret,
                                    "ashburn", (preview or self.preview())["id"])

    def test_plan_is_read_only_and_setup_reuses_same_resources(self):
        preview = self.preview()
        self.assertFalse(self.root.exists())
        self.assertEqual(self.api.writes, [])
        state = self.provision(preview)
        first = list(self.api.writes)
        self.assertEqual(first, ["domain", "list", "credential", "Registrations"])
        self.assertEqual(self.provision(preview, secret=""), state)
        self.assertEqual(self.api.writes, first)
        phone = self.root / "phone"
        accounts, config = (phone / "accounts").read_text(), (phone / "config").read_text()
        self.assertIn("sip_transports tls", config)
        self.assertIn("sip_verify_server yes", config)
        self.assertIn("mediaenc=srtp-mand", accounts)
        self.assertNotIn("auth_pass", accounts)
        for path in (phone / "accounts", phone / "config", self.root / "setup.json"):
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            for value in self.wallet.values():
                self.assertNotIn(value, path.read_text())
        self.assertEqual(self.api.mappings["Calls"], [])

    def test_missing_wallet_password_cannot_rotate_existing_sip_credential(self):
        state = self.provision()
        del self.wallet[wallet_name(state, "SIP password")]
        with self.assertRaisesRegex(SetupError, "existing SIP credential"):
            self.provision(state)
        self.assertEqual(self.api.writes.count("credential"), 1)

    def test_recovers_visible_credential_list_after_lost_response(self):
        preview = self.preview()
        self.api.lose_list_reply = True
        with self.assertRaises(TwilioError):
            self.provision(preview)
        self.assertEqual(self.setup.read()["pending"], "credential list")
        self.assertTrue(self.provision(preview, secret="")["ready"])
        self.assertEqual(self.api.writes, ["domain", "list", "credential", "Registrations"])

    def test_uncertain_creation_never_repeats_post_when_absent(self):
        preview = self.preview()
        self.api.lose_list_reply = True
        with self.assertRaises(TwilioError):
            self.provision(preview)
        self.api.credential_list = None
        with self.assertRaisesRegex(SetupError, "may have succeeded"):
            self.provision(preview)
        self.assertEqual(self.api.writes.count("list"), 1)

    def test_later_preview_cannot_change_linked_account(self):
        state = self.provision()
        with self.assertRaisesRegex(SetupError, "different Twilio login"):
            self.setup.preview("AC" + "b" * 32, "", self.secret, "ashburn")
        with self.assertRaisesRegex(SetupError, "different Twilio edge"):
            self.setup.preview(ACCOUNT, "", self.secret, "dublin")
        self.assertEqual(self.setup.read(), state)

    def test_existing_custom_profile_and_edited_managed_file_are_preserved(self):
        general = self.home / ".basicsip"
        general.mkdir()
        (general / "accounts").write_text("existing profile remains authoritative")
        state = self.provision()
        managed = self.root / "phone/config"
        managed.write_text("external change")
        with self.assertRaisesRegex(SetupError, "edited"):
            self.provision(state)
        self.assertEqual(managed.read_text(), "external change")
        self.assertEqual((general / "accounts").read_text(), "existing profile remains authoritative")

    def test_duplicate_process_and_symlink_profile_fail_closed(self):
        state = self.provision()
        with exclusive(self.root / "setup.lock"):
            with self.assertRaisesRegex(SetupError, "already running"):
                self.provision(state)
        link = self.home / "redirected"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(SetupError, "private"):
            Setup(link).read()

    def test_false_registration_and_uncertain_call_cannot_submit_second_call(self):
        self.provision()
        with self.assertRaisesRegex(SetupError, "TLS registration"):
            self.setup.speaking(PHONE, lambda state: False)
        self.assertNotIn("speaking call", self.api.writes)
        self.api.lose_call_reply = True
        with self.assertRaises(TwilioError):
            self.setup.speaking(PHONE, lambda state: True)
        self.assertEqual(self.setup.call_status(), "request pending")
        with self.assertRaisesRegex(SetupError, "previous speaking call"):
            self.setup.speaking(PHONE, lambda state: True)
        self.assertEqual(self.api.writes.count("speaking call"), 1)
        self.assertNotIn("inbound route", self.api.writes)

    def test_submitted_test_waits_until_previous_call_finishes(self):
        self.provision()
        self.setup.speaking(PHONE, lambda state: True)
        with self.assertRaisesRegex(SetupError, "still active"):
            self.setup.speaking(PHONE, lambda state: True)
        self.api.call_status = "completed"
        self.assertEqual(self.setup.call_status(), "completed")

    def test_confirmed_inbound_stale_preview_and_ordinary_repeat(self):
        self.provision()
        previous = self.setup.route_preview(NUMBER)
        self.api.number["voice_application_sid"] = "AP" + "e" * 32
        with self.assertRaisesRegex(SetupError, "changed since preview"):
            self.setup.apply_route(previous, HANDLER, True)
        with self.assertRaisesRegex(SetupError, "application or trunk"):
            self.setup.apply_route(self.setup.route_preview(NUMBER), HANDLER, True)
        self.api.number["voice_application_sid"] = None
        self.assertTrue(self.setup.apply_route(previous, HANDLER, True))
        self.assertFalse(self.setup.apply_route(self.setup.route_preview(NUMBER), HANDLER, True))
        self.assertEqual(self.api.writes.count("inbound route"), 1)

    def test_confirmed_inbound_lost_reply_can_be_reconciled_without_second_post(self):
        self.provision()
        self.api.lose_route_reply = True
        with self.assertRaises(TwilioError):
            self.setup.apply_route(self.setup.route_preview(NUMBER), HANDLER, True)
        self.assertFalse(self.setup.apply_route(self.setup.route_preview(NUMBER), HANDLER, True))
        self.assertEqual(self.setup.read()["inbound"][NUMBER], HANDLER)
        self.assertEqual(self.api.writes.count("inbound route"), 1)

    def test_number_with_only_fallback_or_callback_keeps_existing_route(self):
        self.provision()
        before = list(self.api.writes)
        for key in ("voice_fallback_url", "status_callback"):
            with self.subTest(key=key):
                self.api.number[key] = HANDLER
                with self.assertRaisesRegex(SetupError, "fallback handler or callback"):
                    self.setup.apply_route(self.setup.route_preview(NUMBER), HANDLER, True)
                self.assertEqual(self.api.writes, before)
                self.assertEqual(self.api.number["voice_url"], "")
                self.api.number.pop(key)

    def test_unowned_route_with_equal_url_is_not_adopted(self):
        self.provision()
        self.api.domain["voice_url"] = HANDLER
        with self.assertRaisesRegex(SetupError, "managed outside BasicSIP"):
            self.setup.apply_route(self.setup.route_preview(), HANDLER, False)
        self.assertNotIn("outbound route", self.api.writes)
        self.assertEqual(self.api.mappings["Calls"], [])

    def test_foreign_outbound_mappings_and_credentials_are_rejected(self):
        state = self.provision()
        self.api.mappings["Calls"] = [{"sid": "CL" + "f" * 32}]
        with self.assertRaisesRegex(SetupError, "foreign or duplicate credentials"):
            self.setup.apply_route(self.setup.route_preview(), HANDLER, False)
        self.api.mappings["Calls"] = []
        self.api.credentials.append({"sid": "CR" + "f" * 32, "username": expected_user(state) + "1"})
        with self.assertRaisesRegex(SetupError, "Only the wizard"):
            self.setup.apply_route(self.setup.route_preview(), HANDLER, False)
        self.assertNotIn("outbound route", self.api.writes)

    def test_first_outbound_route_follows_verified_calls_mapping_and_repeat_is_no_op(self):
        self.provision()
        self.assertTrue(self.setup.apply_route(self.setup.route_preview(), HANDLER, False))
        self.assertEqual(self.api.writes[-2:], ["Calls", "outbound route"])
        self.assertFalse(self.setup.apply_route(self.setup.route_preview(), HANDLER, False))
        self.assertEqual(self.api.writes.count("Calls"), 1)

    def test_ip_acl_or_unknown_auth_mode_blocks_all_route_writes(self):
        self.provision()
        before = list(self.api.writes)
        for auth in ("IP_ACL", "CREDENTIAL_LIST,IP_ACL", "IP_ACL,CREDENTIAL_LIST", "OTHER"):
            with self.subTest(auth=auth):
                self.api.domain["auth_type"] = auth
                with self.assertRaisesRegex(SetupError, "credential-only"):
                    self.setup.apply_route(self.setup.route_preview(), HANDLER, False)
                self.assertEqual(self.api.writes, before)
        self.api.domain["auth_type"] = "CREDENTIAL_LIST"
        self.api.ip_acls = [{"sid": IP_ACL}]
        with self.assertRaisesRegex(SetupError, "mapped IP allowlist"):
            self.setup.apply_route(self.setup.route_preview(), HANDLER, False)
        self.assertEqual(self.api.writes, before)

    def test_alternate_voice_targets_block_all_route_writes(self):
        self.provision()
        before = list(self.api.writes)
        for key in ("voice_fallback_url", "voice_status_callback_url", "byoc_trunk_sid"):
            with self.subTest(key=key):
                self.api.domain[key] = HANDLER
                with self.assertRaisesRegex(SetupError, "alternate voice handler"):
                    self.setup.apply_route(self.setup.route_preview(), HANDLER, False)
                self.assertEqual(self.api.writes, before)
                self.api.domain.pop(key)

    def test_ambiguous_calls_mapping_never_installs_handler_and_can_reconcile(self):
        self.provision()
        self.api.lose_calls_mapping_reply = True
        previous = self.setup.route_preview()
        with self.assertRaises(TwilioError):
            self.setup.apply_route(previous, HANDLER, False)
        self.assertEqual(self.setup.read()["pending"], "outbound mapping")
        self.assertEqual(self.api.domain["voice_url"], "")
        with self.assertRaisesRegex(SetupError, "may have succeeded"):
            self.setup.apply_route(previous, HANDLER, False)
        self.assertEqual(self.api.writes.count("Calls"), 1)

        self.api.mappings["Calls"] = [{"sid": CREDENTIAL_LIST}]
        self.api.domain["auth_type"] = "CREDENTIAL_LIST"
        self.assertTrue(self.setup.apply_route(previous, HANDLER, False))
        self.assertEqual(self.api.writes.count("Calls"), 1)
        self.assertNotIn("pending", self.setup.read())

    def test_acl_appearing_after_credential_mapping_blocks_handler_installation(self):
        self.provision()
        self.api.add_acl_after_calls_mapping = True
        with self.assertRaisesRegex(SetupError, "mapped IP allowlist"):
            self.setup.apply_route(self.setup.route_preview(), HANDLER, False)
        self.assertIn("Calls", self.api.writes)
        self.assertNotIn("outbound route", self.api.writes)
        self.assertEqual(self.api.domain["voice_url"], "")

    def test_registration_reconcile_rejects_foreign_lists_and_extra_users(self):
        state = self.provision()
        before = list(self.api.writes)
        self.api.mappings["Registrations"].append({"sid": "CL" + "f" * 32})
        with self.assertRaisesRegex(SetupError, "foreign or duplicate credentials"):
            self.provision(state)
        self.api.mappings["Registrations"].pop()
        self.api.credentials.append({"sid": "CR" + "f" * 32, "username": "another-user"})
        with self.assertRaisesRegex(SetupError, "another SIP username"):
            self.provision(state)
        self.assertEqual(self.api.writes, before)

    def test_kwsecret_helper_passes_value_through_pipes_only(self):
        helper = self.home / "kwsecret"
        helper.write_text("")
        helper.chmod(0o700)
        bus = "unix:path=/tmp/basic-private-wallet"
        name = "Twilio SIP password " + "a" * 32
        ref = "BasicSIP/" + name
        missing = subprocess.CompletedProcess([], 1, b"", f"kwsecret: MISSING {ref}\n".encode())
        saved = subprocess.CompletedProcess([], 0, b"OK", b"")
        read = subprocess.CompletedProcess([], 0, self.secret.encode(), b"")
        with patch.dict("os.environ", {"BASICSIP_KWSECRET_DBUS_ADDRESS": bus}, clear=True), \
                patch("twilio_setup.subprocess.run", side_effect=[missing, saved, read]) as run:
            KwsecretWallet(str(helper)).store(name, self.secret)
        for args, kwargs in run.call_args_list:
            self.assertNotIn(self.secret, json.dumps(args))
            self.assertNotIn(self.secret, json.dumps(kwargs["env"]))
            self.assertEqual(kwargs["env"]["DBUS_SESSION_BUS_ADDRESS"], bus)
        self.assertEqual(run.call_args_list[1].kwargs["input"], self.secret.encode())

    def test_dedicated_engine_gets_sip_password_via_stdin_only(self):
        state = self.provision()
        password = self.wallet[wallet_name(state, "SIP password")]
        env = {"TWILIO_AUTH_TOKEN": self.secret, "BASICSIP_WALLET_VALUE": password}
        captured = []

        def attach_pipe(read_fd, output_fd):
            self.assertEqual(output_fd, 0)
            captured.append(os.read(read_fd, 64))

        with patch("twilio_setup.os.dup2", side_effect=attach_pipe), \
                patch("twilio_setup.os.chdir"), patch("twilio_setup.resource.setrlimit"), \
                patch("twilio_setup.os.execve", side_effect=RuntimeError("test stop")) as launch:
            with self.assertRaisesRegex(RuntimeError, "test stop"):
                self.setup.start_phone(self.home / "bundle", env)
        self.assertTrue(captured == [password.encode() + b"\n"], "Wrong password on stdin")
        _, arguments, child_env = launch.call_args.args
        self.assertNotIn("-s", arguments)
        self.assertTrue(self.secret not in child_env.values() and password not in child_env.values())
        self.assertEqual(child_env["BASICSIP_TWILIO_PROFILE_ID"], state["id"])


if __name__ == "__main__":
    unittest.main()
