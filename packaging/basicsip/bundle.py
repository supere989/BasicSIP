"""Assemble the Linux BasicSIP desktop bundle into a new directory."""

import argparse
from pathlib import Path
import shutil
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("build", "re-prefix", "re-license", "output"):
        parser.add_argument("--" + flag, type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error(f"Output already exists: {output}")
    source = Path(__file__).resolve().parent
    repo = source.parent.parent
    files = {
        "basicsip": source / "launcher.py",
        "bin/basicsip": args.build / "basicsip",
        "lib/libre.so.41": args.re_prefix / "lib/libre.so.41",
        "lib/libbaresip.so.26": args.build / "libbaresip.so.26",
        "licenses/baresip": repo / "LICENSE",
        "licenses/libre": args.re_license,
        "defaults/config": source / "config",
        "defaults/accounts": source / "accounts",
    }
    for name in ("twilio_api.py", "twilio_setup.py", "twilio_wizard.py"):
        files[f"libexec/{name}"] = source / name
    for name in ("account", "auconv", "aufile", "auresamp", "ausine", "contact",
                 "g711", "gtk", "menu", "opus", "pulse", "srtp", "stdio",
                 "stun", "uuid"):
        files[f"modules/{name}.so"] = args.build / "modules" / name / (name + ".so")
    for sound in (repo / "share").glob("*.wav"):
        files["sounds/" + sound.name] = sound

    # Stage on the destination filesystem. Only expose a complete bundle.
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".basicsip-") as tmp:
        staging = Path(tmp) / output.name
        for name, src in files.items():
            dest = staging / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        (staging / "basicsip").chmod(0o755)
        entry = (repo / "share/org.basicsip.BasicSIP.desktop").read_text()
        launcher = str(output / "basicsip")
        for ch in ('\\', '"', '$', '`'):
            launcher = launcher.replace(ch, '\\' + ch)
        launcher = launcher.replace('\\', '\\\\').replace('%', '%%')
        entry = entry.replace("Exec=basicsip\n", f'Exec="{launcher}"\n')
        (staging / "org.basicsip.BasicSIP.desktop").write_text(entry)
        staging.rename(output)


if __name__ == "__main__":
    main()
