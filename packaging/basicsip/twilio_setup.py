"""Persistent state and managed phone startup for the Twilio setup wizard."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import resource
import secrets
import ssl
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from twilio_api import TwilioAPI, TwilioError


ACCOUNT = re.compile(r"AC[0-9a-fA-F]{32}\Z")
API_KEY = re.compile(r"SK[0-9a-fA-F]{32}\Z")
NUMBER = re.compile(r"\+[1-9][0-9]{6,14}\Z")
NUMBER_SID = re.compile(r"PN[0-9a-fA-F]{32}\Z")
PROFILE_ID = re.compile(r"[0-9a-f]{32}\Z")
EDGE = re.compile(r"[a-z][a-z0-9-]{1,24}\Z")
TLS_ACTION = "registered-tls"
WALLET_FOLDER = "BasicSIP"
PENDING_STEPS = {"domain", "credential list", "credential", "registration mapping", "outbound mapping"}


class SetupError(Exception):
    """An error safe to show without the request payload or a traceback."""


def setup_root():
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "basicsip" / "twilio"


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_directory(path)


def check_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SetupError("BasicSIP needs a private, user-owned setup directory.")


def lock_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SetupError("BasicSIP needs a private, user-owned lock file.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SetupError("A BasicSIP operation is already running. Try again when it finishes.") from exc
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def exclusive(path):
    fd = lock_file(path)
    try:
        yield
    finally:
        os.close(fd)


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def secure_read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                info.st_mode & 0o077 or info.st_size > 16384):
            raise SetupError("A BasicSIP setup file has unsafe ownership or permissions.")
        return stream.read(16385)


class Wallet:
    """KDE Wallet session-bus adapter. Values travel in D-Bus messages only."""

    def __init__(self):
        try:
            from gi.repository import Gio, GLib
            self.gio, self.glib = Gio, GLib
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self.service = "org.kde.kwalletd6"
            self.path = "/modules/kwalletd6"
            try:
                name = self._call("networkWallet", None, (), "(s)")[0]
            except GLib.Error:
                self.service = "org.kde.kwalletd5"
                self.path = "/modules/kwalletd5"
                name = self._call("networkWallet", None, (), "(s)")[0]
            self.handle = self._call("open", "(sxs)", (name, 0, "BasicSIP"), "(i)", 120000)[0]
            if self.handle < 0:
                raise SetupError("Unlock KWallet to set up or start the Twilio phone.")
        except (ImportError, RuntimeError) as exc:
            raise SetupError("KWallet and Python GObject bindings are required for Twilio setup.") from exc
        except self.glib.Error as exc:
            raise SetupError("Could not open the KWallet session. Check that KWallet is running.") from exc

    def _call(self, method, signature, args, reply, timeout=5000):
        return self.bus.call_sync(
            self.service, self.path, "org.kde.KWallet", method,
            self.glib.Variant(signature, args) if signature else None,
            self.glib.VariantType.new(reply), self.gio.DBusCallFlags.NONE, timeout, None,
        ).unpack()

    def read(self, name):
        try:
            args = (self.handle, WALLET_FOLDER, name, "BasicSIP")
            folder = (self.handle, WALLET_FOLDER, "BasicSIP")
            if (not self._call("hasFolder", "(iss)", folder, "(b)")[0] or
                    not self._call("hasEntry", "(isss)", args, "(b)")[0]):
                return None
            value = self._call("readPassword", "(isss)", args, "(s)")[0]
        except self.glib.Error as exc:
            raise SetupError("Could not read the BasicSIP credential from KWallet.") from exc
        if not value:
            raise SetupError("The BasicSIP credential in KWallet is unreadable.")
        return value

    def store(self, name, value):
        try:
            args = (self.handle, WALLET_FOLDER, "BasicSIP")
            if not self._call("hasFolder", "(iss)", args, "(b)")[0]:
                if not self._call("createFolder", "(iss)", args, "(b)")[0]:
                    raise SetupError("KWallet could not create the BasicSIP folder.")
            result = self._call("writePassword", "(issss)",
                                (self.handle, WALLET_FOLDER, name, value, "BasicSIP"), "(i)")[0]
            if result == 0:
                sync = self.gio.DBusMessage.new_method_call(
                    self.service, self.path, "org.kde.KWallet", "sync")
                sync.set_flags(self.gio.DBusMessageFlags.NO_REPLY_EXPECTED)
                sync.set_body(self.glib.Variant("(is)", (self.handle, "BasicSIP")))
                self.bus.send_message(sync, self.gio.DBusSendMessageFlags.NONE)
        except self.glib.Error as exc:
            raise SetupError("Could not save the BasicSIP credential in KWallet.") from exc
        if result != 0 or self.read(name) != value:
            raise SetupError("BasicSIP could not verify the saved KWallet credential.")


class KwsecretWallet:
    """Optional operator KWallet helper. Secret input and output use pipes."""

    def __init__(self, executable):
        self.path = Path(executable)
        if not self.path.is_absolute() or not self.path.is_file() or not os.access(self.path, os.X_OK):
            raise SetupError("BASICSIP_KWSECRET must identify an absolute executable path.")
        self.env = os.environ.copy()
        address = self.env.get("BASICSIP_KWSECRET_DBUS_ADDRESS")
        if address:
            if (not address.isascii() or not address.isprintable() or ";" in address or
                    not address.startswith(("unix:path=", "unix:abstract="))):
                raise SetupError("The optional KWallet bus override must be a local Unix session bus.")
            self.env["DBUS_SESSION_BUS_ADDRESS"] = address
        self.env.pop("BASICSIP_WALLET_VALUE", None)

    def run(self, arguments, value=None):
        try:
            return subprocess.run([str(self.path), *arguments], input=value or b"",
                                  capture_output=True, env=self.env, timeout=120, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SetupError("Could not complete the requested kwsecret operation.") from exc

    def read(self, name):
        ref = f"{WALLET_FOLDER}/{name}"
        result = self.run(["exec", "-e", f"BASICSIP_WALLET_VALUE={ref}", "--", sys.executable,
                           "-I", "-c", "import os,sys; sys.stdout.write(os.environ['BASICSIP_WALLET_VALUE'])"])
        if result.returncode:
            if result.stderr.strip() == f"kwsecret: MISSING {ref}".encode():
                return None
            raise SetupError("Could not read the BasicSIP credential through kwsecret.")
        try:
            value = result.stdout.decode("utf-8")
        except UnicodeError as exc:
            raise SetupError("The BasicSIP credential in KWallet is unreadable.") from exc
        if not value or len(value) > 256:
            raise SetupError("The BasicSIP credential in KWallet is unreadable.")
        return value

    def store(self, name, value):
        previous = self.read(name)
        if previous == value:
            return
        flags = ["--force"] if previous else []
        result = self.run(["put", WALLET_FOLDER, name, "--stdin", *flags], value.encode())
        if result.returncode or self.read(name) != value:
            raise SetupError("BasicSIP could not save and verify the credential through kwsecret.")


def choose_wallet():
    helper = os.environ.get("BASICSIP_KWSECRET")
    return KwsecretWallet(helper) if helper else Wallet()


def wallet_name(state, kind):
    return f"Twilio {kind} {state['id']}"


def app_id(state):
    return "org.basicsip.BasicSIP.Twilio.p" + state["id"]


def expected_domain(state):
    return "basicsip-" + state["id"][:24] + ".sip.twilio.com"


def expected_user(state):
    return "basicsip-" + state["id"][:20]


def friendly_name(state):
    return "BasicSIP " + state["id"]


def sip_uri(state):
    return f"sip:{expected_user(state)}@{expected_domain(state)};secure=true"


def validate_webhook(url):
    if (not url.isascii() or not url.isprintable() or any(char.isspace() for char in url)
            or "\\" in url or len(url) > 1024):
        raise SetupError("Enter a full HTTPS voice handler URL without spaces.")
    try:
        parts = urlsplit(url)
        valid_port = parts.port in (None, 443)
    except ValueError as exc:
        raise SetupError("Enter a valid protected HTTPS voice handler URL.") from exc
    dns_name = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
    if (parts.scheme != "https" or not parts.hostname or not parts.path.startswith("/") or
            not re.fullmatch(dns_name, parts.hostname) or not valid_port or "@" in parts.netloc or
            parts.fragment or parts.query or not parts.path[1:]):
        raise SetupError("Enter a public HTTPS handler without credentials, query, or fragment.")
    return url


class Setup:
    """Reconcile only resources identified by this local installation's UUID."""

    def __init__(self, root=None, wallet_factory=choose_wallet, api_factory=TwilioAPI):
        self.root = Path(root) if root is not None else setup_root()
        self.wallet_factory = wallet_factory
        self.api_factory = api_factory

    def read(self):
        try:
            check_directory(self.root)
            state = json.loads(secure_read(self.root / "setup.json"))
        except FileNotFoundError:
            return None
        except (ValueError, TypeError) as exc:
            raise SetupError("The BasicSIP setup record could not be read.") from exc
        if (not isinstance(state, dict) or state.get("version") != 1 or
                not PROFILE_ID.fullmatch(str(state.get("id", ""))) or
                not ACCOUNT.fullmatch(str(state.get("account", ""))) or
                not EDGE.fullmatch(str(state.get("edge", ""))) or
                state.get("pending") not in PENDING_STEPS | {None} or
                not (state.get("login") == state["account"] or
                     API_KEY.fullmatch(str(state.get("login", ""))))):
            raise SetupError("The BasicSIP setup record is invalid.")
        return state

    def save(self, state):
        atomic_write(self.root / "setup.json", (json.dumps(state, sort_keys=True) + "\n").encode())

    def check(self, account, login, secret):
        state = self.read()
        account, login = account.strip(), login.strip() or account.strip()
        if not ACCOUNT.fullmatch(account) or not (login == account or API_KEY.fullmatch(login)):
            raise SetupError("Enter the Twilio Account SID and either that SID or an API Key SID.")
        if state and (account != state["account"] or login != state["login"]):
            raise SetupError("This wizard profile is already linked to a different Twilio login.")
        wallet = self.wallet_factory()
        if not secret and state:
            secret = wallet.read(wallet_name(state, "API secret"))
        if not secret:
            raise SetupError("Enter the Twilio Auth Token or API Key secret.")
        if not secret.isascii() or not secret.isprintable() or len(secret) > 256:
            raise SetupError("Enter a valid single-line Twilio credential.")
        api = self.api_factory(account, login, secret)
        api.validate_account()
        return account, login, secret, api, wallet

    def connected(self, state):
        wallet = self.wallet_factory()
        secret = wallet.read(wallet_name(state, "API secret"))
        if not secret:
            raise SetupError("The linked Twilio API credential is missing from KWallet.")
        return self.api_factory(state["account"], state["login"], secret), wallet

    def preview(self, account, login, secret, edge):
        edge = edge.strip().lower()
        if not EDGE.fullmatch(edge):
            raise SetupError("Enter a supported Twilio edge name, such as ashburn.")
        account, login, _, _, _ = self.check(account, login, secret)
        state = self.read()
        if state and state["edge"] != edge:
            raise SetupError("This wizard profile is already linked to a different Twilio edge.")
        return state or {"id": secrets.token_hex(16), "account": account, "login": login, "edge": edge}

    def provision(self, account, login, secret, edge, planned_id):
        edge = edge.strip().lower()
        if not EDGE.fullmatch(edge) or not PROFILE_ID.fullmatch(planned_id):
            raise SetupError("Enter a supported Twilio edge name, such as ashburn.")
        private_directory(self.root)
        with exclusive(self.root / "setup.lock"):
            account, login, secret, api, wallet = self.check(account, login, secret)
            state = self.read()
            if state and state["edge"] != edge:
                raise SetupError("This wizard profile is already linked to a different Twilio edge.")
            if state and state["id"] != planned_id:
                raise SetupError("Another wizard configured this profile. Review the new state first.")
            if not state:
                state = {"version": 1, "id": planned_id, "account": account,
                         "login": login, "edge": edge}
                self.save(state)
            wallet.store(wallet_name(state, "API secret"), secret)

            domains = [item for item in api.list_domains()
                       if item.get("domain_name") == expected_domain(state)]
            domain = self.reconcile(state, "domain", domains,
                                    lambda: api.create_domain(expected_domain(state), friendly_name(state)))
            if not domain.get("sid"):
                raise SetupError("Twilio did not identify the new SIP domain.")
            domain = api.get_domain(domain["sid"])
            self.check_domain(state, domain)
            self.remember(state, "domain", domain)

            lists = [item for item in api.list_credential_lists()
                     if item.get("friendly_name") == friendly_name(state)]
            credential_list = self.reconcile(state, "credential list", lists,
                                             lambda: api.create_credential_list(friendly_name(state)))
            if credential_list.get("friendly_name") != friendly_name(state):
                raise SetupError("The credential list no longer belongs to this wizard.")
            self.remember(state, "list", credential_list)

            self.dedicated_mappings(state, api, "Registrations")
            credentials = api.list_credentials(state["list"])
            if any(item.get("username") != expected_user(state) for item in credentials):
                raise SetupError("The wizard credential list contains another SIP username.")
            password_entry = wallet_name(state, "SIP password")
            password = wallet.read(password_entry)
            if not password:
                if credentials or state.get("credential") or state.get("pending") == "credential":
                    raise SetupError("The existing SIP credential has no matching KWallet password. "
                                     "Restore the saved password before continuing.")
                password = "A1a-" + secrets.token_urlsafe(24)
                wallet.store(password_entry, password)
            credential = self.reconcile(state, "credential", credentials,
                lambda: api.create_credential(state["list"], expected_user(state), password))
            if credential.get("username") != expected_user(state):
                raise SetupError("The SIP username no longer belongs to this wizard.")
            self.remember(state, "credential", credential)
            self.mapping(state, api, "Registrations")
            self.write_phone(state)
            state["ready"] = True
            self.save(state)
            return state

    def reconcile(self, state, step, found, create):
        if len(found) > 1:
            raise SetupError(f"Twilio returned more than one wizard {step}. Review them in Twilio.")
        if found:
            result = found[0]
        else:
            remembered = {"domain": "domain", "credential list": "list", "credential": "credential"}
            if state.get(remembered.get(step)):
                raise SetupError("A previously owned wizard resource is missing. Review it in Twilio.")
            if state.get("pending"):
                raise SetupError(f"A previous Twilio {state['pending']} action may have succeeded. "
                                 "Check Twilio Console before clearing it.")
            state["pending"] = step
            self.save(state)
            try:
                result = create()
            except TwilioError as exc:
                if not exc.ambiguous:
                    state.pop("pending", None)
                    self.save(state)
                raise
        return result

    def remember(self, state, key, item):
        sid = item.get("sid")
        if not sid or (state.get(key) and state[key] != sid):
            raise SetupError("A wizard resource changed ownership. Review the resources in Twilio.")
        pending_steps = {"domain": "domain", "list": "credential list", "credential": "credential"}
        state[key] = sid
        if state.get("pending") == pending_steps[key]:
            state.pop("pending")
        self.save(state)

    @staticmethod
    def check_domain(state, domain):
        if (domain.get("domain_name") != expected_domain(state) or
                domain.get("friendly_name") != friendly_name(state) or
                domain.get("sip_registration") is not True or domain.get("secure") is not True):
            raise SetupError("The wizard domain must belong to this profile and require TLS and SRTP.")

    @staticmethod
    def dedicated_mappings(state, api, purpose):
        mappings = api.list_mappings(state["domain"], purpose)
        if len(mappings) > 1 or any(item.get("sid") != state["list"] for item in mappings):
            raise SetupError("This domain has foreign or duplicate credentials. Review its mappings in Twilio.")
        return mappings

    def mapping(self, state, api, purpose):
        step = {"Registrations": "registration mapping", "Calls": "outbound mapping"}[purpose]
        found = self.dedicated_mappings(state, api, purpose)
        item = self.reconcile(state, step, found,
                              lambda: api.create_mapping(state["domain"], purpose, state["list"]))
        if item.get("sid") != state["list"]:
            raise SetupError("Twilio did not confirm the wizard credential mapping.")
        if state.get("pending") == step:
            state.pop("pending")
        self.save(state)

    def clear_uncertain(self):
        with exclusive(self.root / "setup.lock"):
            state = self.require_state(ready=False)
            state.pop("pending", None)
            state.pop("route_pending", None)
            if state.get("test", {}).get("state") == "request pending":
                state.pop("test")
            self.save(state)

    def require_state(self, ready=True):
        state = self.read()
        if not state or (ready and not state.get("ready")):
            raise SetupError("Finish the dedicated Twilio SIP setup first.")
        return state

    def phone_files(self, state):
        tls = ssl.get_default_verify_paths()
        cafile = tls.cafile or tls.openssl_cafile
        if not cafile or not Path(cafile).is_file() or not cafile.isascii() or not cafile.isprintable():
            raise SetupError("BasicSIP could not find the system TLS CA bundle.")
        user, domain, edge = expected_user(state), expected_domain(state), state["edge"]
        account = (f'"BasicSIP Twilio" <sip:{user}@{domain};transport=tls>;auth_user={user};'
                   f'outbound="sip:sip.{edge}.twilio.com:5061;transport=tls";'
                   'sipnat=outbound;check_origin=yes;regint=600;mediaenc=srtp-mand;'
                   'medianat=stun;stunserver=stun:global.stun.twilio.com:3478;'
                   'answermode=manual;sip_autoanswer=no;sip_autoredirect=no;call_transfer=no;'
                   'inreq_allowed=no;mwi=no\n')
        config = (f"sip_transports tls\nsip_trans_def tls\nsip_verify_server yes\nsip_cafile {cafile}\n"
                  "sip_listen 0.0.0.0:0\naudio_player pulse,\naudio_source pulse,\naudio_alert pulse,\n"
                  "module_path modules\nmodule stdio.so\nmodule opus.so\nmodule g711.so\n"
                  "module auconv.so\nmodule auresamp.so\nmodule pulse.so\nmodule srtp.so\n"
                  "module stun.so\nmodule uuid.so\nmodule_app account.so\nmodule_app menu.so\n"
                  "module_app contact.so\nmodule_app gtk.so\ngtk_use_window yes\ngtk_use_status_icon no\n")
        return {"accounts": account.encode(), "config": config.encode()}

    def write_phone(self, state):
        phone = self.root / "phone"
        private_directory(phone)
        for name, data in self.phone_files(state).items():
            path = phone / name
            try:
                current = secure_read(path)
            except FileNotFoundError:
                atomic_write(path, data)
            else:
                if current != data:
                    raise SetupError("The dedicated phone profile was edited. BasicSIP will not replace it.")

    def start_phone(self, bundle, env):
        state = self.require_state()
        phone = self.root / "phone"
        private_directory(phone)
        fd = lock_file(self.root / "phone.lock")
        try:
            for name, data in self.phone_files(state).items():
                if secure_read(phone / name) != data:
                    raise SetupError("The dedicated phone profile changed. Restore it before starting.")
            password = self.wallet_factory().read(wallet_name(state, "SIP password"))
            if not password or not re.fullmatch(r"[A-Za-z0-9_-]{12,62}", password):
                raise SetupError("The wizard SIP password is unavailable in KWallet.")
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            read_fd, write_fd = os.pipe()
            try:
                os.write(write_fd, password.encode("ascii") + b"\n")
                if read_fd != 0:
                    os.dup2(read_fd, 0)
                else:
                    os.set_inheritable(0, True)
            finally:
                os.close(write_fd)
                if read_fd != 0:
                    os.close(read_fd)
            os.set_inheritable(fd, True)
            for name in ("TWILIO_AUTH_TOKEN", "TWILIO_API_KEY_SECRET", "TWILIO_API_SECRET",
                         "TWILIO_SIP_PASSWORD", "BASICSIP_WALLET_VALUE"):
                env.pop(name, None)
            env["BASICSIP_TWILIO_PROFILE_ID"] = state["id"]
            engine = str(bundle / "bin/basicsip")
            os.chdir(bundle)
            os.execve(engine, [engine, "-c", "-f", str(phone), "-p", str(bundle / "sounds")], env)
        finally:
            os.close(fd)

    def numbers(self):
        state = self.require_state()
        api, _ = self.connected(state)
        return api.list_numbers()

    def speaking(self, caller_id, is_registered):
        if not NUMBER.fullmatch(caller_id):
            raise SetupError("Choose a verified Twilio number as the caller ID.")
        with exclusive(self.root / "setup.lock"):
            state = self.require_state()
            if not is_registered(state):
                raise SetupError("Start the dedicated Twilio phone and wait for TLS registration first.")
            test = state.get("test", {})
            if test.get("state") == "request pending":
                raise SetupError("Check the previous speaking call in Twilio before sending another.")
            api, _ = self.connected(state)
            if test.get("sid"):
                status = api.get_call(test["sid"]).get("status")
                if status not in {"completed", "busy", "failed", "no-answer", "canceled"}:
                    raise SetupError("The previous speaking call is still active. Wait for it to finish.")
            domain = api.get_domain(state["domain"])
            self.check_domain(state, domain)
            if domain.get("sid") != state["domain"] or not is_registered(state):
                raise SetupError("The dedicated Twilio domain or TLS registration changed.")
            state["test"] = {"state": "request pending"}
            self.save(state)
            try:
                call = api.create_speaking_call(expected_domain(state), expected_user(state), caller_id)
            except TwilioError as exc:
                if not exc.ambiguous:
                    state["test"] = {"state": "rejected"}
                    self.save(state)
                raise
            if not call.get("sid"):
                raise SetupError("Twilio did not confirm whether the test call was placed.")
            state["test"] = {"state": "submitted", "sid": call["sid"]}
            self.save(state)

    def call_status(self):
        state = self.require_state()
        test = state.get("test", {})
        if not test.get("sid"):
            return test.get("state", "no test call submitted")
        api, _ = self.connected(state)
        status = api.get_call(test["sid"]).get("status")
        if status not in {"queued", "ringing", "in-progress", "completed", "busy", "failed", "no-answer", "canceled"}:
            return "unknown provider state"
        return status

    @staticmethod
    def route(resource, inbound):
        fields = ["sid", "voice_url", "voice_method", "voice_fallback_url"]
        if inbound:
            fields += ["voice_application_sid", "trunk_sid", "status_callback"]
        else:
            fields += ["voice_status_callback_url", "byoc_trunk_sid"]
        return {key: resource.get(key) or "" for key in fields}

    def route_preview(self, number_sid=""):
        state = self.require_state()
        api, _ = self.connected(state)
        if number_sid:
            if not NUMBER_SID.fullmatch(number_sid):
                raise SetupError("Choose a voice-capable number owned by this Twilio account.")
            number = api.get_number(number_sid)
            if (number.get("sid") != number_sid or
                    number.get("capabilities", {}).get("voice") is not True):
                raise SetupError("Twilio did not confirm the selected voice-capable number.")
            return self.route(number, True)
        domain = api.get_domain(state["domain"])
        self.check_domain(state, domain)
        if domain.get("sid") != state["domain"]:
            raise SetupError("Twilio returned a different SIP domain.")
        return self.route(domain, False)

    def verify_outbound_ownership(self, state, api, require_calls=False):
        domain = api.get_domain(state["domain"])
        self.check_domain(state, domain)
        if domain.get("sid") != state["domain"]:
            raise SetupError("Twilio returned a different SIP domain.")
        route = self.route(domain, False)
        if any(route[key] for key in ("voice_fallback_url", "voice_status_callback_url", "byoc_trunk_sid")):
            raise SetupError("This domain has an alternate voice handler, callback, or trunk. Review it in Twilio.")
        auth = domain.get("auth_type")
        if auth not in (None, "", "CREDENTIAL_LIST"):
            raise SetupError("Outbound setup requires credential-only authentication without IP allowlists.")
        if api.list_ip_acl_mappings(state["domain"]):
            raise SetupError("This domain has a mapped IP allowlist. Review its call authentication in Twilio.")
        if not self.dedicated_mappings(state, api, "Registrations"):
            raise SetupError("Confirm the wizard's dedicated registration mapping before enabling outbound calls.")
        calls = self.dedicated_mappings(state, api, "Calls")
        if (require_calls or calls) and (not calls or auth != "CREDENTIAL_LIST"):
            raise SetupError("Twilio has not confirmed credential-only call authentication. Try again later.")
        credentials = api.list_credentials(state["list"])
        if (len(credentials) != 1 or credentials[0].get("sid") != state["credential"] or
                credentials[0].get("username") != expected_user(state)):
            raise SetupError("Only the wizard SIP credential may use this outbound route.")
        return route, bool(calls)

    def apply_route(self, previous, url, inbound):
        url = validate_webhook(url)
        with exclusive(self.root / "setup.lock"):
            state = self.require_state()
            current = self.route_preview(previous["sid"] if inbound else "")
            if current != previous:
                raise SetupError("The Twilio route changed since preview. Review it again before applying.")
            if current.get("voice_application_sid") or current.get("trunk_sid"):
                raise SetupError("This number already uses an application or trunk. Merge the SIP fragment there.")
            if inbound and (current["voice_fallback_url"] or current["status_callback"]):
                raise SetupError("This number already uses a fallback handler or callback. Keep its existing route.")
            saved = state.setdefault("inbound", {}) if inbound else state
            route_key = current["sid"] if inbound else "outbound_url"
            matches = current["voice_url"] == url and current["voice_method"].upper() == "POST"
            intent = {"sid": current["sid"], "inbound": inbound, "url": url}
            pending = state.get("route_pending")
            if pending and pending != intent:
                raise SetupError("Check the previous Twilio route update before applying another change.")
            if pending and not matches:
                raise SetupError("Twilio has not confirmed the previous route. Check it before retrying.")
            if (current["voice_url"] and current["voice_url"] != saved.get(route_key) and
                    not (pending and matches)):
                raise SetupError("An existing route is managed outside BasicSIP. Keep it and merge the SIP fragment.")
            api, _ = self.connected(state)
            if not inbound:
                verified, calls = self.verify_outbound_ownership(state, api)
                if verified != current:
                    raise SetupError("The Twilio domain changed during verification. Review the route again.")
                if not calls and current["voice_url"] and not matches:
                    raise SetupError("Changing call access would activate the older handler. Confirm or remove it first.")
                # With no previous handler, establish call authentication first.
                # An approved, previously attached handler is safe to re-confirm.
                self.mapping(state, api, "Calls")
                verified, _ = self.verify_outbound_ownership(state, api, require_calls=True)
                if verified != current:
                    raise SetupError("The Twilio domain changed during verification. Review the route again.")
            if not matches:
                update = api.set_number_voice_url if inbound else api.set_domain_voice_url
                state["route_pending"] = intent
                self.save(state)
                try:
                    updated = self.route(update(current["sid"], url), inbound)
                except TwilioError as exc:
                    if not exc.ambiguous:
                        state.pop("route_pending", None)
                        self.save(state)
                    raise
                if (updated["sid"] != current["sid"] or updated["voice_url"] != url or
                        updated["voice_method"].upper() != "POST" or
                        updated.get("voice_application_sid") or updated.get("trunk_sid") or
                        updated["voice_fallback_url"] or updated.get("status_callback")):
                    raise SetupError("Twilio did not confirm the requested route. Review it in Twilio Console.")
                if not inbound:
                    verified, _ = self.verify_outbound_ownership(state, api, require_calls=True)
                    if verified["voice_url"] != url or verified["voice_method"].upper() != "POST":
                        raise SetupError("Twilio did not confirm the restricted outbound route.")
            if not matches or pending:
                saved[route_key] = url
                state.pop("route_pending", None)
                self.save(state)
            return not matches
