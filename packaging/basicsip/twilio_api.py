"""Account-scoped Twilio REST operations for the BasicSIP setup wizard."""

import base64
import http.client
import json
import logging
import re
from urllib.parse import urlencode, urlsplit
from xml.etree import ElementTree as ET


_HOST = "api.twilio.com"
_TIMEOUT = 12
_MAX_BODY = 2 * 1024 * 1024
_MAX_PAGES = 20
_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.sip\.twilio\.com")
_USERNAME = re.compile(r"[a-zA-Z0-9_.-]{1,32}")
_PHONE = re.compile(r"\+[1-9][0-9]{1,14}")
_LOG = logging.getLogger(__name__)


class TwilioError(RuntimeError):
    """A provider error with a safe display message and no raw response data."""

    def __init__(self, message, *, status=None, code=None, ambiguous=False):
        self.status = status
        self.code = code
        self.ambiguous = ambiguous
        super().__init__(message)


def _sid(value, prefix):
    return isinstance(value, str) and re.fullmatch(prefix + r"[0-9a-fA-F]{32}", value)


def _require_sid(value, prefix):
    if not _sid(value, prefix):
        raise TwilioError(f"Enter a valid Twilio {prefix} identifier.")
    return value


def _match(pattern, value, message):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise TwilioError(message)
    return value


def _visible_ascii(value, length):
    return isinstance(value, str) and 0 < len(value) <= length and all(
        32 <= ord(char) <= 126 for char in value
    )


def _friendly_name(value):
    if not _visible_ascii(value, 64) or not value.strip():
        raise TwilioError("Enter a Twilio resource name between 1 and 64 characters.")
    return value


def _voice_url(value):
    if not _visible_ascii(value, 2048) or " " in value or "\\" in value:
        raise TwilioError("Enter a valid HTTPS voice webhook URL.")
    try:
        url = urlsplit(value)
        valid_port = url.port is None or 1 <= url.port <= 65535
    except ValueError:
        raise TwilioError("Enter a valid HTTPS voice webhook URL.") from None
    if (url.scheme != "https" or not url.hostname or "@" in url.netloc or
            "#" in value or not valid_port):
        raise TwilioError("Enter a valid HTTPS voice webhook URL.")
    return value


def _pagination_query(path, value):
    if not _visible_ascii(value, 4096) or " " in value or "#" in value:
        raise TwilioError("Twilio returned an invalid collection page.")
    try:
        next_page = urlsplit(value)
    except ValueError:
        raise TwilioError("Twilio returned an invalid collection page.") from None
    origin = next_page.scheme, next_page.netloc
    if (origin not in {("", ""), ("https", _HOST)} or
            next_page.path != path or not next_page.query):
        raise TwilioError("Twilio returned an invalid collection page.")
    return next_page.query


def _test_speech():
    response = ET.Element("Response")
    speech = "This is the Basic SIP speaking test. A purple bicycle is parked by the garden."
    for _ in range(3):
        ET.SubElement(response, "Say", voice="Polly.Joanna-Neural", language="en-US").text = speech
        ET.SubElement(response, "Pause", length="3")
    ET.SubElement(response, "Hangup")
    return ET.tostring(response, encoding="unicode")


class TwilioAPI:
    """Use the Twilio US1 REST origin and the supplied account's resources."""

    def __init__(self, account_sid, username, secret):
        self.account_sid = _require_sid(account_sid, "AC")
        if username != account_sid and not _sid(username, "SK"):
            raise TwilioError("Enter an API Key SID or use the Account SID for an Auth Token.")
        if not _visible_ascii(secret, 512) or not secret.strip():
            raise TwilioError("Enter the Twilio API Key Secret or Auth Token.")
        token = base64.b64encode(f"{username}:{secret}".encode("ascii")).decode("ascii")
        self._authorization = f"Basic {token}"
        self._account_path = f"/2010-04-01/Accounts/{account_sid}"

    def _request(self, method, path, fields=None):
        headers = {"Accept": "application/json", "Authorization": self._authorization}
        body = None
        if fields is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urlencode(fields).encode("ascii")
        # Use HTTPS directly. Redirects are treated as errors and never followed.
        conn = http.client.HTTPSConnection(_HOST, timeout=_TIMEOUT)
        is_write = method == "POST"
        try:
            conn.request(method, self._account_path + path, body=body, headers=headers)
            response = conn.getresponse()
            status = response.status
            raw = response.read(_MAX_BODY + 1)
        except (OSError, http.client.HTTPException):
            _LOG.debug("Twilio %s transport failed", method)
            raise TwilioError("Could not complete the request to Twilio.", ambiguous=is_write) from None
        finally:
            conn.close()

        _LOG.debug("Twilio %s HTTP %d", method, status)
        payload = None
        if len(raw) <= _MAX_BODY:
            try:
                payload = json.loads(raw)
            except (ValueError, UnicodeError):
                pass
        if not 200 <= status < 300:
            code = payload.get("code") if isinstance(payload, dict) else None
            if type(code) is not int or not 0 < code < 1000000:
                code = None
            detail = f" (Twilio error {code})" if code else ""
            raise TwilioError(f"Twilio returned HTTP {status}{detail}.", status=status, code=code,
                              ambiguous=is_write and (status >= 500 or status == 408))
        if not isinstance(payload, dict):
            raise TwilioError("Twilio returned an unreadable response.", ambiguous=is_write)
        return payload

    def _record(self, record, prefix, *, sid=None, ambiguous=False):
        if (not isinstance(record, dict) or not _sid(record.get("sid"), prefix) or
                record.get("account_sid") != self.account_sid or
                (sid is not None and record["sid"] != sid)):
            raise TwilioError("Twilio returned an unexpected resource identity.", ambiguous=ambiguous)
        return record

    def _get(self, path, prefix, sid):
        record = self._request("GET", f"{path}/{_require_sid(sid, prefix)}.json")
        return self._record(record, prefix, sid=sid)

    def _post(self, path, prefix, fields, *, sid=None):
        return self._record(self._request("POST", path, fields), prefix, sid=sid, ambiguous=True)

    def _list(self, path, key, prefix):
        path += ".json"
        all_records = []
        visited = set()
        query = "PageSize=100"
        for _ in range(_MAX_PAGES):
            if query in visited:
                break
            visited.add(query)
            page = self._request("GET", f"{path}?{query}")
            values = page.get(key)
            if not isinstance(values, list):
                raise TwilioError("Twilio returned an unexpected collection.")
            all_records.extend(self._record(record, prefix) for record in values)
            link = page.get("next_page_uri")
            if link is None:
                return all_records
            query = _pagination_query(self._account_path + path, link)
        raise TwilioError("Twilio did not finish listing account resources within the page limit.")

    def validate_account(self):
        # A restricted credential can discover the SIP inventory without Accounts read access.
        self.list_domains()

    def list_domains(self):
        return self._list("/SIP/Domains", "domains", "SD")

    def get_domain(self, sid):
        return self._get("/SIP/Domains", "SD", sid)

    def create_domain(self, domain, friendly_name):
        return self._post("/SIP/Domains.json", "SD", {
            "DomainName": _match(_DOMAIN, domain, "Enter a Twilio SIP domain name."),
            "FriendlyName": _friendly_name(friendly_name),
            "SipRegistration": "true",
            "Secure": "true",
        })

    def set_domain_voice_url(self, domain_sid, url):
        path = f"/SIP/Domains/{_require_sid(domain_sid, 'SD')}.json"
        return self._post(path, "SD", {"VoiceUrl": _voice_url(url), "VoiceMethod": "POST"},
                          sid=domain_sid)

    def list_credential_lists(self):
        return self._list("/SIP/CredentialLists", "credential_lists", "CL")

    def get_credential_list(self, sid):
        return self._get("/SIP/CredentialLists", "CL", sid)

    def create_credential_list(self, friendly_name):
        return self._post("/SIP/CredentialLists.json", "CL", {
            "FriendlyName": _friendly_name(friendly_name),
        })

    def list_credentials(self, list_sid):
        path = f"/SIP/CredentialLists/{_require_sid(list_sid, 'CL')}/Credentials"
        return self._list(path, "credentials", "CR")

    def create_credential(self, list_sid, username, password):
        path = f"/SIP/CredentialLists/{_require_sid(list_sid, 'CL')}/Credentials.json"
        _match(_USERNAME, username, "Enter a valid SIP username.")
        if (not _visible_ascii(password, 512) or len(password) < 12 or
                not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password) or
                not re.search(r"[0-9]", password)):
            raise TwilioError("Use at least 12 characters with mixed case and a digit for SIP.")
        return self._post(path, "CR", {"Username": username, "Password": password})

    @staticmethod
    def _mapping_path(domain_sid, purpose):
        if purpose not in ("Registrations", "Calls"):
            raise TwilioError("Choose registration or call authentication.")
        return (f"/SIP/Domains/{_require_sid(domain_sid, 'SD')}/Auth/{purpose}"
                "/CredentialListMappings")

    def list_mappings(self, domain_sid, purpose):
        return self._list(self._mapping_path(domain_sid, purpose), "contents", "CL")

    def list_ip_acl_mappings(self, domain_sid):
        path = (f"/SIP/Domains/{_require_sid(domain_sid, 'SD')}"
                "/Auth/Calls/IpAccessControlListMappings")
        return self._list(path, "contents", "AL")

    def create_mapping(self, domain_sid, purpose, list_sid):
        path = self._mapping_path(domain_sid, purpose) + ".json"
        return self._post(path, "CL", {"CredentialListSid": _require_sid(list_sid, "CL")},
                          sid=list_sid)

    def list_numbers(self):
        numbers = self._list("/IncomingPhoneNumbers", "incoming_phone_numbers", "PN")
        return [number for number in numbers
                if isinstance(number.get("capabilities"), dict) and
                number["capabilities"].get("voice") is True and
                isinstance(number.get("phone_number"), str) and
                _PHONE.fullmatch(number["phone_number"])]

    def get_number(self, number_sid):
        return self._get("/IncomingPhoneNumbers", "PN", number_sid)

    def set_number_voice_url(self, number_sid, url):
        path = f"/IncomingPhoneNumbers/{_require_sid(number_sid, 'PN')}.json"
        return self._post(path, "PN", {"VoiceUrl": _voice_url(url), "VoiceMethod": "POST"},
                          sid=number_sid)

    def list_caller_ids(self):
        return sorted({number["phone_number"] for number in self.list_numbers()})

    def create_speaking_call(self, sip_domain, sip_username, caller_id):
        _match(_DOMAIN, sip_domain, "Choose a Twilio SIP domain for the test call.")
        _match(_USERNAME, sip_username, "Enter a valid SIP username.")
        _match(_PHONE, caller_id, "Choose a Twilio voice number for caller ID.")
        if caller_id not in self.list_caller_ids():
            raise TwilioError("The test caller ID must be a voice number on this Twilio account.")
        domains = [domain for domain in self.list_domains() if domain.get("domain_name") == sip_domain]
        if len(domains) != 1:
            raise TwilioError("The test call requires a SIP domain on this Twilio account.")
        domain = self.get_domain(domains[0]["sid"])
        if (domain.get("domain_name") != sip_domain or domain.get("sip_registration") is not True or
                domain.get("secure") is not True):
            raise TwilioError("The test call requires a secure SIP domain with registration enabled.")
        return self._post("/Calls.json", "CA", {
            "To": f"sip:{sip_username}@{sip_domain};secure=true",
            "From": caller_id,
            "Twiml": _test_speech(),
            "Timeout": 45,
            "TimeLimit": 60,
        })

    def get_call(self, call_sid):
        return self._get("/Calls", "CA", call_sid)
