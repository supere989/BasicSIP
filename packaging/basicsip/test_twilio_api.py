"""Offline contract tests for the Twilio HTTPS adapter."""

import base64
import io
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs
from xml.etree import ElementTree as ET

from twilio_api import TwilioAPI, TwilioError


ACCOUNT = "AC" + "a" * 32
OTHER_ACCOUNT = "AC" + "b" * 32
API_KEY = "SK" + "c" * 32
DOMAIN = "SD" + "d" * 32
LIST = "CL" + "e" * 32
IP_ACL = "AL" + "b" * 32
SIP_CREDENTIAL = "CR" + "f" * 32
NUMBER = "PN" + "1" * 32
CALL = "CA" + "2" * 32
SIP_DOMAIN = "example-basic-phone.sip.twilio.com"
SIP_USERNAME = "basicsip-phone"
CALLER_ID = "+15555550123"
API_SECRET = "fake-api-secret"
SIP_PASSWORD = "FakeSipPassword123"
ACCOUNT_PATH = f"/2010-04-01/Accounts/{ACCOUNT}"


def resource(sid, **values):
    return {"sid": sid, "account_sid": ACCOUNT, **values}


class Reply(io.BytesIO):
    def __init__(self, status, payload):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        super().__init__(body)
        self.status = status


class TwilioAPITest(unittest.TestCase):
    def setUp(self):
        self.api = TwilioAPI(ACCOUNT, API_KEY, API_SECRET)
        self.network = patch("twilio_api.http.client.HTTPSConnection")
        self.connection = self.network.start()
        self.addCleanup(self.network.stop)
        self.http = self.connection.return_value

    def replies(self, *replies):
        self.http.getresponse.side_effect = [Reply(status, payload) for status, payload in replies]

    def requests(self):
        return self.http.request.call_args_list

    def assert_write(self, path, params):
        request = self.requests()[-1]
        self.assertEqual(request.args, ("POST", ACCOUNT_PATH + path))
        self.assertEqual(parse_qs(request.kwargs["body"].decode()),
                         {key: [str(value)] for key, value in params.items()})

    def test_restricted_account_probe_uses_scoped_https(self):
        self.replies((200, {"domains": []}))
        self.api.validate_account()
        self.connection.assert_called_once_with("api.twilio.com", timeout=12)
        request = self.requests()[0]
        self.assertEqual(request.args, ("GET", ACCOUNT_PATH + "/SIP/Domains.json?PageSize=100"))
        self.assertIsNone(request.kwargs["body"])
        token = base64.b64encode(f"{API_KEY}:{API_SECRET}".encode()).decode()
        self.assertEqual(request.kwargs["headers"]["Authorization"], f"Basic {token}")

    def test_paginates_only_the_exact_account_collection(self):
        endpoint = ACCOUNT_PATH + "/SIP/Domains.json"
        uri = "https://api.twilio.com" + endpoint + "?PageToken=PA123&Page=1"
        other_domain = "SD" + "1" * 32
        self.replies(
            (200, {"domains": [resource(DOMAIN)], "next_page_uri": uri}),
            (200, {"domains": [resource(other_domain)], "next_page_uri": None}),
        )
        self.assertEqual(self.api.list_domains(), [resource(DOMAIN), resource(other_domain)])
        self.assertEqual(self.requests()[1].args, ("GET", endpoint + "?PageToken=PA123&Page=1"))

    def test_rejects_page_destination_changes_and_loops(self):
        endpoint = ACCOUNT_PATH + "/SIP/Domains.json"
        links = [
            "https://example.invalid" + endpoint + "?Page=1",
            "//api.twilio.com" + endpoint + "?Page=1",
            "http://api.twilio.com" + endpoint + "?Page=1",
            "https://api.twilio.com@evil.invalid" + endpoint + "?Page=1",
            endpoint.replace(ACCOUNT, OTHER_ACCOUNT) + "?Page=1",
            endpoint.replace("/Domains", "/CredentialLists") + "?Page=1",
            endpoint + "?PageSize=100",
        ]
        for link in links:
            with self.subTest(link=link):
                self.http.reset_mock()
                self.replies((200, {"domains": [], "next_page_uri": link}))
                with self.assertRaises(TwilioError):
                    self.api.list_domains()
                self.assertEqual(len(self.requests()), 1)

    def test_rejects_records_from_a_different_account(self):
        self.replies((200, {"domains": [resource(DOMAIN, account_sid=OTHER_ACCOUNT)]}))
        with self.assertRaisesRegex(TwilioError, "unexpected resource"):
            self.api.list_domains()

    def test_domain_creation_enables_tls_srtp_and_registration(self):
        expected = resource(DOMAIN, domain_name=SIP_DOMAIN, secure=True, sip_registration=True)
        self.replies((201, expected))
        self.assertEqual(self.api.create_domain(SIP_DOMAIN, "BasicSIP device"), expected)
        self.assert_write("/SIP/Domains.json", {
            "DomainName": SIP_DOMAIN, "FriendlyName": "BasicSIP device",
            "SipRegistration": "true", "Secure": "true",
        })

    def test_credential_and_mapping_contracts(self):
        self.replies((201, resource(LIST)), (201, resource(SIP_CREDENTIAL)),
                     (200, {"contents": [resource(LIST)]}), (201, resource(LIST)))
        self.assertEqual(self.api.create_credential_list("BasicSIP device"), resource(LIST))
        self.assert_write("/SIP/CredentialLists.json", {"FriendlyName": "BasicSIP device"})
        self.assertEqual(self.api.create_credential(LIST, SIP_USERNAME, SIP_PASSWORD),
                         resource(SIP_CREDENTIAL))
        self.assert_write(f"/SIP/CredentialLists/{LIST}/Credentials.json", {
            "Username": SIP_USERNAME, "Password": SIP_PASSWORD,
        })
        self.assertEqual(self.api.list_mappings(DOMAIN, "Registrations"), [resource(LIST)])
        self.assertEqual(self.requests()[-1].args, (
            "GET", ACCOUNT_PATH + f"/SIP/Domains/{DOMAIN}/Auth/Registrations/"
            "CredentialListMappings.json?PageSize=100",
        ))
        self.assertEqual(self.api.create_mapping(DOMAIN, "Calls", LIST), resource(LIST))
        self.assert_write(f"/SIP/Domains/{DOMAIN}/Auth/Calls/CredentialListMappings.json", {
            "CredentialListSid": LIST,
        })

    def test_only_exact_voice_fields_are_written(self):
        target = "https://example.invalid/twilio/voice"
        self.replies((200, resource(NUMBER)), (200, resource(DOMAIN)))
        self.api.set_number_voice_url(NUMBER, target)
        self.assert_write(f"/IncomingPhoneNumbers/{NUMBER}.json", {
            "VoiceUrl": target, "VoiceMethod": "POST",
        })
        self.api.set_domain_voice_url(DOMAIN, target)
        self.assert_write(f"/SIP/Domains/{DOMAIN}.json", {"VoiceUrl": target, "VoiceMethod": "POST"})

    def test_ip_acl_mappings_are_read_only_and_scoped_to_the_sip_domain(self):
        path = ACCOUNT_PATH + f"/SIP/Domains/{DOMAIN}/Auth/Calls/IpAccessControlListMappings.json"
        self.replies((200, {"contents": [], "next_page_uri": path + "?Page=1"}),
                     (200, {"contents": [resource(IP_ACL)]}))
        self.assertEqual(self.api.list_ip_acl_mappings(DOMAIN), [resource(IP_ACL)])
        self.assertEqual([item.args for item in self.requests()],
                         [("GET", path + "?PageSize=100"), ("GET", path + "?Page=1")])
        self.assertTrue(all(item.kwargs["body"] is None for item in self.requests()))

    def test_ip_acl_mapping_cannot_use_pages_or_resources_from_another_account(self):
        path = ACCOUNT_PATH.replace(ACCOUNT, OTHER_ACCOUNT)
        path += f"/SIP/Domains/{DOMAIN}/Auth/Calls/IpAccessControlListMappings.json"
        self.replies((200, {"contents": [], "next_page_uri": path + "?Page=1"}),
                     (200, {"contents": [resource(IP_ACL, account_sid=OTHER_ACCOUNT)]}))
        with self.assertRaises(TwilioError):
            self.api.list_ip_acl_mappings(DOMAIN)
        with self.assertRaises(TwilioError):
            self.api.list_ip_acl_mappings(DOMAIN)
        self.assertEqual(len(self.requests()), 2)

    def test_bad_input_never_reaches_the_transport(self):
        for make_request in (
            lambda: self.api.get_domain("../IncomingPhoneNumbers"),
            lambda: self.api.create_domain("example.invalid", "BasicSIP device"),
            lambda: self.api.create_credential(LIST, "device@example.invalid", SIP_PASSWORD),
            lambda: self.api.create_credential(LIST, SIP_USERNAME, "short"),
            lambda: self.api.create_mapping(DOMAIN, "../Calls", LIST),
            lambda: self.api.list_ip_acl_mappings("../Domains"),
            lambda: self.api.set_number_voice_url(NUMBER, "https://secret@example.invalid"),
            lambda: self.api.set_number_voice_url(NUMBER, "https://example.invalid/path#secret"),
            lambda: self.api.create_speaking_call(SIP_DOMAIN, SIP_USERNAME + "@extra", CALLER_ID),
            lambda: self.api.create_speaking_call(SIP_DOMAIN, SIP_USERNAME, "sip:invalid"),
        ):
            with self.assertRaises(TwilioError):
                make_request()
        self.assertEqual(self.requests(), [])

    def test_speaking_call_only_dials_secure_sip_with_inline_speech(self):
        self.replies(
            (200, {"incoming_phone_numbers": [resource(NUMBER, phone_number=CALLER_ID,
                                                          capabilities={"voice": True})]}),
            (200, {"domains": [resource(DOMAIN, domain_name=SIP_DOMAIN)]}),
            (200, resource(DOMAIN, domain_name=SIP_DOMAIN, secure=True, sip_registration=True)),
            (201, resource(CALL, status="queued")),
            (200, resource(CALL, status="completed")),
        )
        self.assertEqual(self.api.create_speaking_call(SIP_DOMAIN, SIP_USERNAME, CALLER_ID),
                         resource(CALL, status="queued"))
        request = self.requests()[-1]
        self.assertEqual(request.args, ("POST", ACCOUNT_PATH + "/Calls.json"))
        fields = parse_qs(request.kwargs["body"].decode())
        self.assertEqual(set(fields), {"To", "From", "Twiml", "Timeout", "TimeLimit"})
        self.assertEqual(fields["To"], [f"sip:{SIP_USERNAME}@{SIP_DOMAIN};secure=true"])
        self.assertEqual(fields["From"], [CALLER_ID])
        xml = ET.fromstring(fields["Twiml"][0])
        self.assertEqual(xml.tag, "Response")
        self.assertEqual([item.tag for item in xml], ["Say", "Pause"] * 3 + ["Hangup"])
        self.assertTrue(all("purple bicycle" in item.text for item in xml.findall("Say")))
        self.assertEqual(self.api.get_call(CALL), resource(CALL, status="completed"))

    def test_speaking_call_rejects_nonvoice_caller_and_insecure_domain(self):
        sms_only = {"incoming_phone_numbers": [resource(NUMBER, phone_number=CALLER_ID,
                                                        capabilities={"voice": False, "sms": True})]}
        self.replies((200, sms_only))
        with self.assertRaisesRegex(TwilioError, "caller ID"):
            self.api.create_speaking_call(SIP_DOMAIN, SIP_USERNAME, CALLER_ID)

        voice_number = {"incoming_phone_numbers": [resource(NUMBER, phone_number=CALLER_ID,
                                                            capabilities={"voice": True})]}
        self.replies((200, voice_number),
                     (200, {"domains": [resource(DOMAIN, domain_name=SIP_DOMAIN)]}),
                     (200, resource(DOMAIN, domain_name=SIP_DOMAIN, sip_registration=True)))
        with self.assertRaisesRegex(TwilioError, "secure SIP domain"):
            self.api.create_speaking_call(SIP_DOMAIN, SIP_USERNAME, CALLER_ID)
        self.assertTrue(all(request.args[0] == "GET" for request in self.requests()))

    def test_error_keeps_safe_fields_and_does_not_retry(self):
        self.replies((502, {"code": 20404, "message": "provider echoed " + SIP_PASSWORD}))
        with self.assertRaises(TwilioError) as result:
            self.api.create_credential(LIST, SIP_USERNAME, SIP_PASSWORD)
        self.assertNotIn(SIP_PASSWORD, str(result.exception))
        self.assertEqual(result.exception.status, 502)
        self.assertEqual(result.exception.code, 20404)
        self.assertTrue(result.exception.ambiguous)
        self.assertEqual(len(self.requests()), 1)

    def test_redirect_and_broken_success_are_not_followed(self):
        self.replies((307, b"redirect"), (201, b"invalid JSON"))
        with self.assertRaises(TwilioError) as result:
            self.api.create_domain(SIP_DOMAIN, "BasicSIP device")
        self.assertEqual(result.exception.status, 307)
        self.assertEqual(len(self.requests()), 1)
        with self.assertRaises(TwilioError) as result:
            self.api.create_domain(SIP_DOMAIN, "BasicSIP device")
        self.assertTrue(result.exception.ambiguous)
        self.assertEqual(len(self.requests()), 2)


if __name__ == "__main__":
    unittest.main()
