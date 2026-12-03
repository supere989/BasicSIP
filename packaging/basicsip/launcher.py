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
profile = Path(os.environ.get("BASICSIP_PROFILE", Path.home() / ".basicsip")).resolve()
args = sys.argv[1:]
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

env = os.environ.copy()
env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, (str(root / "lib"), env.get("LD_LIBRARY_PATH"))))
if env.get("WAYLAND_DISPLAY") and not env.get("GDK_BACKEND"):
    env["GDK_BACKEND"] = "wayland"
os.chdir(root)
engine = str(root / "bin" / "basicsip")
os.execve(engine, [engine, "-f", str(profile), "-p", str(root / "sounds"), *args], env)
