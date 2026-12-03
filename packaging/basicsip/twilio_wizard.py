#!/usr/bin/env python3
"""GTK frontend for the BasicSIP Twilio setup controller."""

import logging
from pathlib import Path
import subprocess
import threading
import time
from urllib.parse import urlsplit

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, Gtk, Pango

from twilio_api import TwilioError
from twilio_setup import (
    TLS_ACTION, Setup, SetupError, app_id, expected_domain, expected_user, sip_uri, validate_webhook,
)


_LOG = logging.getLogger(__name__)
_IN_PROGRESS = {"queued", "ringing", "in-progress"}
_CALL_STATUS = {
    "queued": "Twilio queued the speaking call.",
    "ringing": "The dedicated BasicSIP phone is ringing. Answer it to hear the test.",
    "in-progress": "The call is connected. Listen for the speaking test.",
    "completed": "Twilio reports that the speaking call completed.",
    "busy": "The dedicated phone was busy.",
    "no-answer": "The dedicated phone did not answer the test.",
    "failed": "Twilio could not complete the speaking call.",
    "canceled": "The speaking call was canceled.",
    "rejected": "Twilio rejected the last test request.",
    "request pending": "Twilio may have accepted a previous request. Check the call log before clearing it.",
    "no test call submitted": "No speaking call has been submitted.",
}


def registered_over_tls(state):
    """Read the exact managed profile's registration action without activating it."""
    destination = app_id(state)
    object_path = "/" + destination.replace(".", "/")
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        reply = bus.call_sync(
            destination, object_path, "org.gtk.Actions", "Describe",
            GLib.Variant("(s)", (TLS_ACTION,)), GLib.VariantType.new("((bgav))"),
            Gio.DBusCallFlags.NO_AUTO_START, 1500, None,
        )
    except GLib.Error:
        return False
    _enabled, _parameter, values = reply.unpack()[0]
    return values == [True]


def _label(text=""):
    label = Gtk.Label(label=text)
    label.set_xalign(0)
    label.set_line_wrap(True)
    label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
    label.set_max_width_chars(66)
    return label


def _copy_label():
    label = _label()
    label.set_selectable(True)
    return label


def _page():
    page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=2)
    return page


def _button_row():
    return Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)


def _entry(grid, row, name, *, secret=False):
    entry = Gtk.Entry(hexpand=True)
    label = Gtk.Label.new_with_mnemonic(name)
    label.set_xalign(0)
    label.set_mnemonic_widget(entry)
    grid.attach(label, 0, row, 1, 1)
    grid.attach(entry, 1, row, 1, 1)
    if secret:
        entry.set_visibility(False)
        entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
    return entry


def _voice_host(url):
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    return host or "configured webhook"


class Wizard(Gtk.ApplicationWindow):
    def __init__(self, application):
        super().__init__(application=application, title="BasicSIP · Twilio Setup")
        self.set_default_size(630, 520)
        self.set_border_width(18)
        self.connect("delete-event", self.close_window)
        self.setup = Setup()
        self.state = None
        self.plan = None
        self.route_plan = None
        self.busy = False
        self.registered = False
        self.call_poll = 0
        self.call_poll_until = 0
        self.route_targets = {}

        body = _page()
        self.add(body)
        heading = _label("Set up Twilio")
        heading.get_style_context().add_class("title-2")
        body.pack_start(heading, False, False, 0)
        self.stack = Gtk.Stack()
        nav = Gtk.StackSwitcher(stack=self.stack)
        body.pack_start(nav, False, False, 0)
        body.pack_start(self.stack, True, True, 0)
        self.connection_page()
        self.verification_page()
        self.routing_page()

        footer = _button_row()
        self.spinner = Gtk.Spinner()
        self.status = _label()
        footer.pack_start(self.spinner, False, False, 0)
        footer.pack_start(self.status, True, True, 0)
        body.pack_end(footer, False, False, 0)
        self.show_all()
        self.run_task("Reading the local setup record…", self.initial_state, self.load_state)

    def close_window(self, *_args):
        if self.busy:
            self.status.set_text("Wait for the current operation to finish before closing setup.")
            return True
        if self.call_poll:
            GLib.source_remove(self.call_poll)
            self.call_poll = 0
        return False

    def run_task(self, waiting, work, finish):
        if self.busy:
            return
        self.busy = True
        self.status.set_text(waiting)
        self.spinner.start()
        self.update_actions()

        def worker():
            result = None
            error = None
            try:
                result = work()
            except (SetupError, TwilioError) as exc:
                error = str(exc)
            except Exception as exc:
                _LOG.warning("BasicSIP Twilio wizard operation failed (%s)", type(exc).__name__)
                error = "BasicSIP could not complete this step. Check the local session and try again."
            GLib.idle_add(self.finish_task, error, result, finish)

        threading.Thread(target=worker, daemon=True).start()

    def finish_task(self, error, result, finish):
        self.busy = False
        self.spinner.stop()
        self.status.set_text(error if error else finish(result))
        self.update_actions()
        return GLib.SOURCE_REMOVE

    def add_action(self, row, title, callback, *, primary=False):
        button = Gtk.Button.new_with_mnemonic(title)
        button.connect("clicked", callback)
        if primary:
            button.get_style_context().add_class("suggested-action")
        row.pack_start(button, False, False, 0)
        return button

    def connection_page(self):
        page = _page()
        page.pack_start(_label("Connect a dedicated SIP endpoint. Your API credential and the generated "
                               "SIP password are saved in KWallet."), False, False, 0)
        grid = Gtk.Grid(column_spacing=14, row_spacing=8)
        self.account = _entry(grid, 0, "_Account SID")
        self.login = _entry(grid, 1, "API _Key SID (optional)")
        self.secret = _entry(grid, 2, "Auth token or _API key secret", secret=True)
        self.edge = _entry(grid, 3, "Twilio _edge")
        self.edge.set_text("ashburn")
        self.login.set_placeholder_text("Leave blank to use an Auth Token")
        for field in (self.account, self.login, self.secret, self.edge):
            field.connect("changed", self.invalidate_plan)
        page.pack_start(grid, False, False, 0)
        actions = _button_row()
        self.preview_button = self.add_action(actions, "_Preview setup", self.preview, primary=True)
        self.apply_button = self.add_action(actions, "_Apply setup", self.apply)
        page.pack_start(actions, False, False, 0)
        self.plan_label = _copy_label()
        page.pack_start(self.plan_label, False, False, 0)
        recovery = _button_row()
        self.recovery = self.add_action(recovery, "Clear _uncertain request…", self.clear_uncertain)
        page.pack_end(recovery, False, False, 0)
        self.stack.add_titled(page, "connect", "Connect")

    def verification_page(self):
        page = _page()
        page.pack_start(_label("Start the dedicated Twilio phone and verify TLS registration. Then choose "
                               "an account number for caller ID and ring the dedicated SIP address."),
                        False, False, 0)
        self.registration = _label("Finish setup before starting the phone.")
        page.pack_start(self.registration, False, False, 0)
        phone_actions = _button_row()
        self.start_button = self.add_action(phone_actions, "_Start dedicated phone", self.start_phone,
                                            primary=True)
        self.reg_refresh = self.add_action(phone_actions, "_Check registration", self.refresh_registration)
        page.pack_start(phone_actions, False, False, 0)
        number_actions = _button_row()
        self.numbers_refresh = self.add_action(number_actions, "_Load Twilio numbers", self.load_numbers)
        self.caller = Gtk.ComboBoxText()
        self.caller.get_accessible().set_name("Twilio test caller ID")
        self.caller.connect("changed", self.update_actions)
        number_actions.pack_start(self.caller, True, True, 0)
        page.pack_start(number_actions, False, False, 0)
        call_actions = _button_row()
        self.ring_button = self.add_action(call_actions, "_Ring this phone…", self.ring, primary=True)
        self.call_refresh = self.add_action(call_actions, "Check call _status", self.refresh_call)
        page.pack_start(call_actions, False, False, 0)
        self.call_label = _label()
        page.pack_start(self.call_label, False, False, 0)
        self.stack.add_titled(page, "verify", "Verify")

    def routing_page(self):
        page = _page()
        description = _label("For phone-number calling, deploy the BasicSIP protected Twilio Function "
                             "for the direction you need. Preview the current route before applying it.")
        page.pack_start(description, False, False, 0)
        route_target = _button_row()
        self.route_target = Gtk.ComboBoxText()
        self.route_target.get_accessible().set_name("Twilio call route")
        self.route_target.append("outbound", "Outbound · dedicated SIP domain")
        self.route_target.set_active(0)
        self.route_target.connect("changed", self.invalidate_route)
        route_target.pack_start(self.route_target, True, True, 0)
        self.load_routes = self.add_action(route_target, "_Load numbers", self.load_numbers)
        page.pack_start(route_target, False, False, 0)
        grid = Gtk.Grid(column_spacing=14, row_spacing=8)
        self.handler = _entry(grid, 0, "Protected HTTPS _handler")
        self.handler.set_placeholder_text("https://your-service.twil.io/…")
        self.handler.connect("changed", self.invalidate_route)
        page.pack_start(grid, False, False, 0)
        actions = _button_row()
        self.route_preview_button = self.add_action(actions, "_Preview route", self.preview_route)
        self.route_apply_button = self.add_action(actions, "_Apply route…", self.apply_route, primary=True)
        page.pack_start(actions, False, False, 0)
        self.route_label = _copy_label()
        page.pack_start(self.route_label, False, False, 0)
        self.sip_fragment = _copy_label()
        page.pack_end(self.sip_fragment, False, False, 0)
        self.stack.add_titled(page, "routes", "Call routing")

    def update_actions(self, *_args):
        idle = not self.busy
        ready = bool(self.state and self.state.get("ready"))
        test_pending = bool(self.state and self.state.get("test", {}).get("state") == "request pending")
        uncertain = bool(self.state and (self.state.get("pending") or
                         self.state.get("route_pending") or test_pending))
        for field in (self.account, self.login, self.secret, self.edge):
            field.set_sensitive(idle)
        self.preview_button.set_sensitive(idle and bool(self.account.get_text()))
        self.apply_button.set_sensitive(idle and bool(self.plan))
        self.recovery.set_sensitive(idle and uncertain)
        for control in (self.reg_refresh, self.numbers_refresh, self.caller, self.call_refresh,
                        self.route_target, self.load_routes, self.handler, self.route_preview_button):
            control.set_sensitive(idle and ready)
        self.start_button.set_sensitive(idle and ready and not self.registered)
        self.ring_button.set_sensitive(idle and ready and not test_pending and self.registered and
                                       bool(self.caller.get_active_id()))
        self.route_apply_button.set_sensitive(idle and ready and bool(self.route_plan))

    def initial_state(self):
        state = self.setup.read()
        return state, bool(state and state.get("ready") and registered_over_tls(state))

    def load_state(self, result):
        state, self.registered = result
        self.state = state
        if not state:
            return "Enter your Twilio account details, then preview the setup."
        self.account.set_text(state["account"])
        self.login.set_text(state["login"] if state["login"] != state["account"] else "")
        self.edge.set_text(state["edge"])
        self.secret.set_placeholder_text("Leave blank to use the saved KWallet credential")
        self.numbers_and_sip_labels()
        if state.get("ready"):
            self.plan_label.set_text("Dedicated SIP endpoint ready. Preview again to verify or resume setup.")
            return "Open Verify to start or check the dedicated phone."
        return "A dedicated profile is reserved. Preview again to continue setup."

    def numbers_and_sip_labels(self):
        if not self.state or not self.state.get("ready"):
            return
        self.registration.set_text("Registered over TLS" if self.registered else
                                   "Waiting for the dedicated phone to register over TLS.")
        self.sip_fragment.set_text("To keep another system’s route, add this destination there.\n"
                                   f"<Sip>{sip_uri(self.state)}</Sip>")

    def invalidate_plan(self, *_args):
        self.plan = None
        self.plan_label.set_text("")
        # The connection page initializes its entries before the other pages.
        if hasattr(self, "route_apply_button"):
            self.update_actions()

    def connection_inputs(self):
        return tuple(field.get_text() for field in (self.account, self.login, self.secret, self.edge))

    def preview(self, _button):
        parameters = self.connection_inputs()
        self.plan = None

        def show_preview(state):
            self.plan = state
            intent = ("Check and reuse the resources already linked to this profile." if state.get("version")
                      else "Create a dedicated SIP domain, credential list, and device login if needed.")
            self.plan_label.set_text(f"{intent}\nDomain  {expected_domain(state)}\n"
                                     f"SIP username  {expected_user(state)}\n"
                                     f"Edge  {state['edge']}\nTLS signaling and SRTP media")
            return "Review the endpoint, then choose Apply setup."

        self.run_task("Checking the Twilio credential and preparing a preview…",
                      lambda: self.setup.preview(*parameters), show_preview)

    def apply(self, _button):
        if not self.plan:
            return
        parameters = self.connection_inputs()
        identifier = self.plan["id"]
        reuse = bool(self.plan.get("ready"))

        def applied(result):
            state, error = result
            self.load_state((state, self.registered))
            self.secret.set_text("")
            if error:
                return error
            self.plan_label.set_text("Dedicated SIP endpoint confirmed.")
            self.stack.set_visible_child_name("verify")
            return ("The existing Twilio endpoint is ready." if reuse else
                    "The dedicated Twilio endpoint is ready. Start the phone to verify registration.")

        def provision():
            try:
                return self.setup.provision(*parameters, identifier), None
            except (SetupError, TwilioError) as exc:
                return self.setup.read(), str(exc)

        self.run_task("Reconciling the dedicated Twilio resources…", provision, applied)

    def confirm(self, title, detail, action, callback):
        dialog = Gtk.MessageDialog(transient_for=self, modal=True,
                                   message_type=Gtk.MessageType.QUESTION, text=title)
        dialog.format_secondary_text(detail)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button(action, Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        def response(window, value):
            window.destroy()
            if value == Gtk.ResponseType.OK:
                callback()

        dialog.connect("response", response)
        dialog.show_all()

    def check_registration(self):
        return bool(self.state and registered_over_tls(self.state))

    def registration_updated(self, registered):
        self.registered = registered
        self.numbers_and_sip_labels()
        return "Registered over TLS." if registered else "The dedicated phone is waiting for registration."

    def refresh_registration(self, _button):
        self.run_task("Checking the dedicated phone’s registration…",
                      self.check_registration, self.registration_updated)

    def start_phone(self, _button):
        def launch():
            if self.check_registration():
                return True
            launcher = Path(__file__).resolve().parent.parent / "basicsip"
            child = subprocess.Popen(
                [str(launcher), "--twilio-phone"], start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            threading.Thread(target=child.wait, daemon=True).start()
            limit = time.monotonic() + 23
            while time.monotonic() < limit:
                if self.check_registration():
                    return True
                if child.poll() is not None:
                    raise SetupError("The dedicated phone did not start. Check KWallet and the local audio "
                                     "session. If it is already open, use Check registration.")
                time.sleep(1)
            return False

        self.run_task("Starting the dedicated phone and waiting for TLS registration…", launch,
                      self.registration_updated)

    def load_numbers(self, _button):
        def loaded(numbers):
            active_call = self.caller.get_active_id()
            active_route = self.route_target.get_active_id()
            self.caller.remove_all()
            self.route_target.remove_all()
            self.route_target.append("outbound", "Outbound · dedicated SIP domain")
            self.route_targets = {}
            for number in numbers:
                number_id, display = number["sid"], number["phone_number"]
                self.caller.append(display, display)
                self.route_target.append(number_id, f"Inbound · {display}")
                self.route_targets[number_id] = display
            if not self.caller.set_active_id(active_call or ""):
                self.caller.set_active(0)
            if not self.route_target.set_active_id(active_route or ""):
                self.route_target.set_active(0)
            return ("Choose an owned Twilio voice number." if numbers else
                    "This account has no available voice number for caller ID or incoming routing.")

        self.run_task("Loading owned Twilio voice numbers…", self.setup.numbers, loaded)

    def refresh_call(self, _button=None):
        def load():
            return self.setup.call_status(), self.setup.read()

        def loaded(result):
            status, self.state = result
            text = _CALL_STATUS.get(status, "Twilio has no verified status for the speaking call yet.")
            self.call_label.set_text(text)
            if status not in _IN_PROGRESS:
                self.cancel_call_poll()
            return text

        self.run_task("Checking Twilio’s status for the speaking call…", load, loaded)

    def cancel_call_poll(self):
        if self.call_poll:
            GLib.source_remove(self.call_poll)
            self.call_poll = 0

    def poll_call(self):
        if time.monotonic() >= self.call_poll_until:
            self.call_poll = 0
            return GLib.SOURCE_REMOVE
        if not self.busy and self.stack.get_visible_child_name() == "verify":
            self.refresh_call()
        return GLib.SOURCE_CONTINUE

    def ring(self, _button):
        caller = self.caller.get_active_id()
        if not caller or not self.registered:
            return

        def place():
            try:
                self.setup.speaking(caller, registered_over_tls)
            except TwilioError as exc:
                if not exc.ambiguous:
                    raise
                return self.setup.read(), "request pending"
            return self.setup.read(), "queued"

        def submitted(result):
            self.state, status = result
            text = _CALL_STATUS[status]
            self.call_label.set_text(text)
            if status in _IN_PROGRESS:
                self.cancel_call_poll()
                self.call_poll_until = time.monotonic() + 110
                self.call_poll = GLib.timeout_add_seconds(3, self.poll_call)
            return text

        self.confirm("Place one Twilio speaking call?",
                     f"From {caller}\nTo {sip_uri(self.state)}\n"
                     "Twilio usage charges may apply. Answer in the dedicated BasicSIP window.",
                     "Place call", lambda: self.run_task("Requesting the speaking call…", place, submitted))

    def clear_uncertain(self, _button):
        def work():
            self.setup.clear_uncertain()
            return self.setup.read()

        def loaded(state):
            self.state = state
            return "The uncertain request was cleared. Preview setup or check the call status again."

        self.confirm("Clear the local uncertainty record?",
                     "Check Twilio Console first and proceed only after confirming the previous "
                     "request did not create a resource, update a route, or place a call.", "Clear request",
                     lambda: self.run_task("Clearing the local uncertainty record…", work, loaded))

    def invalidate_route(self, *_args):
        self.route_plan = None
        self.route_label.set_text("")
        self.update_actions()

    def preview_route(self, _button):
        target = self.route_target.get_active_id()
        inbound = target != "outbound"
        if not target:
            return
        url = self.handler.get_text().strip()
        destination = self.route_targets[target] if inbound else expected_domain(self.state)
        self.route_plan = None

        def load_route():
            if url:
                validate_webhook(url)
            return self.setup.route_preview(target if inbound else ""), self.setup.read()

        def show_route(result):
            current, self.state = result
            current_url = current["voice_url"]
            host = _voice_host(current_url) if current_url else "no voice webhook"
            saved = (self.state.get("inbound", {}).get(target) if inbound else
                     self.state.get("outbound_url"))
            intent = {"sid": current["sid"], "inbound": inbound, "url": url}
            pending = self.state.get("route_pending")
            pending_matches = (pending == intent and current_url == url and
                               current["voice_method"].upper() == "POST")
            if current.get("voice_application_sid") or current.get("trunk_sid"):
                detail = "This number uses a TwiML application or trunk. Keep that route and add the SIP destination there."
            elif (current.get("voice_fallback_url") or current.get("status_callback") or
                  current.get("voice_status_callback_url") or current.get("byoc_trunk_sid")):
                detail = "This route has a fallback, callback, or trunk. Review it in Twilio before changing the handler."
            elif pending and not pending_matches:
                detail = "Check the prior Twilio route update before applying another change."
            elif current_url and current_url != saved and not pending_matches:
                detail = "This webhook is managed elsewhere. Keep that route and add the SIP destination there."
            elif not url:
                detail = "Enter your protected handler URL to preview attaching it."
            else:
                detail = f"Proposed HTTPS handler  {url}\nMethod  POST"
                self.route_plan = (current, url, inbound, destination)
            self.route_label.set_text(f"Route  {destination}\nCurrent  {host}\n{detail}")
            return "Review the current and proposed route."

        self.run_task("Reading the current Twilio voice route…", load_route, show_route)

    def apply_route(self, _button):
        if not self.route_plan:
            return
        previous, url, inbound, destination = self.route_plan

        def work():
            try:
                changed = self.setup.apply_route(previous, url, inbound)
            except (SetupError, TwilioError) as exc:
                return False, self.setup.read(), str(exc)
            return changed, self.setup.read(), None

        def applied(result):
            changed, self.state, error = result
            self.route_plan = None
            if error:
                self.route_label.set_text("")
                return error
            self.route_label.set_text(f"Route confirmed for {destination}.\nHandler  {_voice_host(url)}")
            return "Twilio confirmed the updated route." if changed else "The route already matches the proposal."

        self.confirm("Apply the protected voice route?",
                     f"Route  {destination}\nHTTPS handler  {url}\nMethod  POST\n"
                     "By applying, you confirm that you administer this protected handler and restrict "
                     "its outbound destinations to an approved allowlist where applicable.",
                     "Apply route", lambda: self.run_task("Applying the reviewed Twilio route…", work, applied))


class Application(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="org.basicsip.BasicSIP.Twilio.Setup")

    def do_activate(self):
        window = self.get_active_window()
        if window is None:
            window = Wizard(self)
        window.present()


if __name__ == "__main__":
    raise SystemExit(Application().run(None))
