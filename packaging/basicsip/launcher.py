#!/usr/bin/env python3
"""Start the bundled BasicSIP engine with its own profile."""

import os
from pathlib import Path
import sys
import tempfile


def seed(profile, template):
    target = profile / template.name
    if target.exists():
        return
    with tempfile.NamedTemporaryFile(dir=profile) as temp:
        temp.write(template.read_bytes())
        temp.flush()
        try:
            os.link(temp.name, target)
        except FileExistsError:
            pass  # Another launch installed the complete file first.


root = Path(__file__).resolve().parent
args = sys.argv[1:]
env = os.environ.copy()
env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, (str(root / "lib"), env.get("LD_LIBRARY_PATH"))))
env.pop("BASICSIP_TWILIO_PROFILE_ID", None)
env.pop("BASICSIP_TWILIO_SETUP", None)
if env.get("WAYLAND_DISPLAY") and not env.get("GDK_BACKEND"):
    env["GDK_BACKEND"] = "wayland"
whisper = root / "bin/whisper-cli"
model = root / "models/ggml-base.en.bin"
if whisper.is_file() and model.is_file():
    env.setdefault("BASICSIP_WHISPER_CLI", str(whisper))
    env.setdefault("BASICSIP_WHISPER_MODEL", str(model))
helper = root / "libexec" / "twilio_wizard.py"
if helper.is_file():
    env["BASICSIP_TWILIO_SETUP"] = str(helper)

if args and args[0] in ("--setup-twilio", "--twilio-phone"):
    if len(args) != 1 or not helper.is_file():
        sys.exit("BasicSIP Twilio commands require the complete desktop bundle and no extra arguments.")
    if args[0] == "--setup-twilio":
        os.execve(sys.executable, [sys.executable, str(helper)], env)
    sys.path.insert(0, str(helper.parent))
    from twilio_setup import Setup, SetupError
    try:
        Setup().start_phone(root, env)
    except SetupError as error:
        sys.exit(str(error))
    except OSError:
        sys.exit("Could not start or unlock the dedicated BasicSIP Twilio phone.")

profile = Path(os.environ.get("BASICSIP_PROFILE", Path.home() / ".basicsip")).resolve()
if "-f" in args:
    index = args.index("-f")
    if index + 1 >= len(args):
        sys.exit("BasicSIP requires a profile directory after -f")
    profile = Path(args[index + 1]).resolve()
    del args[index:index + 2]
if "-h" not in args and "-?" not in args:
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("config", "accounts"):
        seed(profile, root / "defaults" / name)

os.chdir(root)
engine = str(root / "bin" / "basicsip")
os.execve(engine, [engine, "-f", str(profile), "-p", str(root / "sounds"), *args], env)
