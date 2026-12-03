"""Check the installed desktop launchers on an isolated X server and D-Bus."""

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import tempfile
import time

from gi.repository import Gio, GLib


CLI = "/usr/bin/basicsip"
APP = "org.basicsip.BasicSIP"


@contextmanager
def child(args, env, log):
    with log.open("w") as stream:
        with subprocess.Popen([CLI, *args], env=env, stdin=subprocess.PIPE,
                              stdout=stream, stderr=subprocess.STDOUT) as process:
            try:
                yield process
            except Exception:
                print(log.read_text(), end="")
                raise
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


def wait_window(process, bus, name, title):
    deadline = time.monotonic() + 15
    while process.poll() is None and time.monotonic() < deadline:
        owns_name, = bus.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
            "NameHasOwner", GLib.Variant("(s)", (name,)), GLib.VariantType.new("(b)"),
            Gio.DBusCallFlags.NONE, 1000, None).unpack()
        if owns_name:
            windows = subprocess.check_output(["xwininfo", "-root", "-tree"],
                                               text=True, timeout=3)
            for line in windows.splitlines():
                if title in line and line.lstrip().startswith("0x"):
                    window = line.split()[0]
                    properties = subprocess.check_output(["xwininfo", "-id", window],
                                                          text=True, timeout=3)
                    if "Map State: IsViewable" in properties:
                        return
        time.sleep(0.05)
    raise RuntimeError(f"Did not observe the installed {title} window on X11 and D-Bus.")


def main():
    with tempfile.TemporaryDirectory(prefix="basicsip-deb-smoke-") as temp:
        home = Path(temp)
        env = dict(os.environ, HOME=temp, XDG_CONFIG_HOME=str(home / "config"),
                   XDG_DATA_HOME=str(home / "data"), XDG_RUNTIME_DIR=str(home / "runtime"),
                   BASICSIP_PROFILE=str(home / ".basicsip"), GTK_USE_PORTAL="0",
                   NO_AT_BRIDGE="1", GDK_BACKEND="x11")
        (home / "runtime").mkdir(mode=0o700)
        app = Gio.DesktopAppInfo.new_from_filename(f"/usr/share/applications/{APP}.desktop")
        assert app is not None and app.get_executable() == "basicsip"
        help_text = subprocess.run([CLI, "-h"], env=env, capture_output=True, text=True)
        assert help_text.returncode == 254 and "Usage: basicsip" in help_text.stdout + help_text.stderr
        assert not (home / ".basicsip").exists()
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        with child([], env, home / "phone.log") as phone:
            wait_window(phone, bus, APP, '"BasicSIP"')
            with child(["--setup-twilio"], env, home / "wizard.log") as wizard:
                wait_window(wizard, bus, APP + ".Twilio.Setup", "Twilio Setup")
        assert (home / ".basicsip/config").is_file()
        print("Installed CLI, desktop entry, GTK phone and Twilio setup window passed.")


if __name__ == "__main__":
    main()
