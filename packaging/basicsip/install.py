"""Build and install BasicSIP for the current desktop user."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid


REPO = Path(__file__).resolve().parents[2]
DESKTOP = "org.basicsip.BasicSIP.desktop"
OWNER = "BasicSIP per-user installer v1\n"
LIBRE = ("https://github.com/baresip/re.git", "v4.6.0",
         "2117298320abbf981211b405c9d6b7f3b1f961b4")
WHISPER = ("https://github.com/ggml-org/whisper.cpp.git", "v1.8.6",
           "23ee03506a91ac3d3f0071b40e66a430eebdfa1d")
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.en.bin"
MODEL_SHA = "a03779c86df3323075f5e796cb2ce5029f00ec8869eee3fdfb897afe36c6d002"
MODEL_LICENSE = "https://raw.githubusercontent.com/openai/whisper/31243bad24cc746f07d4c8bfdd2d974872cb1803/LICENSE"
MODULES = "account;auconv;aufile;auresamp;ausine;contact;g711;gtk;menu;opus;pulse;srtp;stdio;stun;uuid"
DEB = ("build-essential cmake git pkg-config python3 libssl-dev zlib1g-dev "
       "libgtk-3-dev libpulse-dev libopus-dev python3-gi gir1.2-gtk-3.0")
ARCH = "base-devel cmake git pkgconf python openssl-3 gtk3 libpulse opus python-gobject kwallet"


class InstallError(RuntimeError):
    pass


def phase(status):
    print(f"BasicSIP install: {status}", flush=True)


def run(command, **kwargs):
    return subprocess.run(command, check=True, **kwargs)


def output(command, **kwargs):
    return run(command, stdout=subprocess.PIPE, **kwargs).stdout


def apt_wallet_packages():
    choices = ("kwallet6", "libkf5wallet-bin")
    for name in choices:
        status = subprocess.run(["dpkg-query", "-W", "-f=${Status}", name], capture_output=True)
        if status.stdout == b"install ok installed":
            return []
    for name in choices:
        status = subprocess.run(["apt-cache", "show", "--no-all-versions", name], capture_output=True)
        if status.returncode == 0 and b"Version:" in status.stdout:
            return [name]
    raise InstallError("KWallet is missing from the enabled APT repositories. "
                       "Enable your distribution's KWallet package and try again.")


def install_dependencies(captions):
    os_release = platform.freedesktop_os_release()
    distro = {os_release.get("ID", ""), *os_release.get("ID_LIKE", "").split()}
    extra = ["curl"] if captions else []
    phase("installing system packages")
    if distro & {"debian", "ubuntu"}:
        run(["sudo", "apt-get", "update"])
        run(["sudo", "apt-get", "install", *DEB.split(), *apt_wallet_packages(), *extra])
    elif "arch" in distro:
        if subprocess.run(["pacman", "-T", "zlib"], capture_output=True).returncode:
            extra.append("zlib")
        run(["sudo", "pacman", "-S", "--needed", *ARCH.split(), *extra])
    else:
        raise InstallError("Automatic packages are supported on Debian/Ubuntu and Arch families. "
                           "Install the dependencies listed in README.md for this distribution.")


def build_environment(captions):
    tools = ["cc", "cmake", "git", "make", "pkg-config"]
    if captions:
        tools.extend(("c++", "curl"))
    missing = [name for name in tools if not shutil.which(name)]
    if missing:
        raise InstallError(f"Missing tools ({', '.join(missing)}). See README.md or use --install-deps.")
    for dep in ("gtk+-3.0", "libpulse", "opus", "zlib"):
        if subprocess.run(["pkg-config", "--exists", dep]).returncode:
            raise InstallError(f"Missing development package for {dep}. "
                               "See README.md or use --install-deps.")
    gi_check = ("import gi; gi.require_version('Gtk', '3.0'); from gi.repository import Gtk")
    if subprocess.run([sys.executable, "-c", gi_check], capture_output=True).returncode:
        raise InstallError("The Twilio wizard needs GTK 3 Python bindings. Install the system "
                           "GObject packages with --install-deps or leave the active virtualenv.")

    env = os.environ.copy()
    env.setdefault("CMAKE_BUILD_PARALLEL_LEVEL", str(min(4, os.cpu_count() or 1)))
    openssl = ["pkg-config", "--modversion", "openssl"]
    detected = subprocess.run(openssl, env=env, capture_output=True)
    if detected.returncode or not detected.stdout.startswith(b"3."):
        pc = "/usr/lib/openssl-3/pkgconfig"
        env["PKG_CONFIG_PATH"] = os.pathsep.join(filter(None, (pc, env.get("PKG_CONFIG_PATH"))))
        detected = subprocess.run(openssl, env=env, capture_output=True)
        if detected.returncode or not detected.stdout.startswith(b"3."):
            raise InstallError("OpenSSL 3 development files are required. On Arch with OpenSSL 4, "
                               "install openssl-3. See README.md for package names.")
    include = os.fsdecode(output(["pkg-config", "--variable=includedir", "openssl"], env=env)).strip()
    lib = Path(os.fsdecode(output(["pkg-config", "--variable=libdir", "openssl"], env=env)).strip())
    return env, [f"-DOPENSSL_INCLUDE_DIR={include}",
                 f"-DOPENSSL_SSL_LIBRARY={lib / 'libssl.so'}",
                 f"-DOPENSSL_CRYPTO_LIBRARY={lib / 'libcrypto.so'}"]


def clone(pin, destination):
    url, tag, revision = pin
    run(["git", "clone", "--depth", "1", "--branch", tag, url, destination])
    actual = output(["git", "-C", destination, "rev-parse", "HEAD"]).decode().strip()
    if actual != revision:
        raise InstallError(f"Source verification failed for {tag}.")


def cmake(source, build, env, *flags):
    run(["cmake", "-S", source, "-B", build, "-DCMAKE_BUILD_TYPE=Release", *flags], env=env)


def download(url, destination):
    run(["curl", "--disable", "--fail", "--location", "--silent", "--show-error",
         "--proto", "=https", "--proto-redir", "=https", "--output", destination, url])


def build_captions(work, env):
    phase("building offline captions")
    source, build, model = work / "whisper-source", work / "whisper", work / "ggml-base.en.bin"
    clone(WHISPER, source)
    cmake(source, build, env, "-DBUILD_SHARED_LIBS=OFF", "-DGGML_NATIVE=OFF",
          "-DWHISPER_BUILD_TESTS=OFF", "-DWHISPER_BUILD_SERVER=OFF", "-DWHISPER_BUILD_EXAMPLES=ON")
    run(["cmake", "--build", build, "--target", "whisper-cli"], env=env)
    phase("downloading and verifying the caption model")
    download(MODEL_URL, model)
    with model.open("rb") as stream:
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != MODEL_SHA:
        raise InstallError("Caption model checksum failed.")
    model_license = work / "LICENSE.openai-whisper"
    download(MODEL_LICENSE, model_license)
    return ["--whisper-cli", build / "bin/whisper-cli", "--whisper-model", model,
            "--whisper-license", source / "LICENSE", "--whisper-model-license", model_license]


def build_bundle(work, release, launcher, captions, env, ssl_flags):
    source, libre, prefix = work / "libre-source", work / "libre", work / "libre-prefix"
    phone = work / "phone"
    phase("building pinned Libre")
    clone(LIBRE, source)
    cmake(source, libre, env, f"-DCMAKE_INSTALL_PREFIX={prefix}", "-DCMAKE_INSTALL_LIBDIR=lib",
          *ssl_flags)
    run(["cmake", "--build", libre], env=env)
    run(["cmake", "--install", libre], env=env)
    phase("building BasicSIP")
    cmake(REPO, phone, env, f"-DCMAKE_PREFIX_PATH={prefix}", f"-DMODULES={MODULES}", *ssl_flags)
    run(["cmake", "--build", phone], env=env)
    extra = build_captions(work, env) if captions else []
    run([sys.executable, REPO / "packaging/basicsip/bundle.py", "--build", phone,
         "--re-prefix", prefix, "--re-license", source / "LICENSE", "--output", release,
         "--desktop-launcher", launcher, *extra])


def check_link(path, target):
    if os.path.lexists(path) and (not path.is_symlink() or path.readlink() != target):
        raise InstallError(f"Destination already belongs to another installation: {path}")


@contextmanager
def install_lock(root):
    try:
        root.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        (root / "owner").write_text(OWNER, encoding="utf-8")
    owner = root / "owner"
    if (root.is_symlink() or root.stat().st_uid != os.geteuid() or
            root.stat().st_mode & 0o022 or not owner.is_file() or owner.is_symlink() or
            owner.read_text(encoding="utf-8") != OWNER):
        raise InstallError(f"Installation directory is not managed by BasicSIP: {root}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(root / "lock", flags, 0o600), "wb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise InstallError("Another BasicSIP install is running.") from error
        yield


def current_release(root):
    current = root / "current"
    if not os.path.lexists(current):
        return None
    if current.is_symlink():
        target = current.readlink()
        if re.fullmatch(r"releases/[0-9a-f-]+", str(target)):
            release = root / target
            if not release.is_symlink() and (release / "install-id").is_file():
                return release
    raise InstallError(f"Unrecognized active BasicSIP release: {current}")


def publish(root, links, release):
    created = []
    # Take the last ownership snapshot before creating either launcher.
    try:
        for path, target in links.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            check_link(path, target)
            if not path.is_symlink():
                path.symlink_to(target)
                created.append((path, target))
        with tempfile.TemporaryDirectory(dir=root, prefix=".activate-") as temp:
            active = Path(temp) / "current"
            active.symlink_to(release.relative_to(root))
            active.replace(root / "current")
    except (OSError, InstallError, KeyboardInterrupt):
        for path, target in reversed(created):
            if path.is_symlink() and path.readlink() == target:
                path.unlink()
        raise


def install(args):
    home = Path.home()
    data = Path(os.environ.get("XDG_DATA_HOME", ""))
    if not data.is_absolute():
        data = home / ".local/share"
    parent = data / "basicsip"
    root = parent / "install"
    cli = home / ".local/bin/basicsip"
    launcher = root / "current/basicsip"
    links = {cli: launcher,
             data / "applications" / DESKTOP: root / "current" / DESKTOP}
    if any(ord(char) < 32 for path in (*links, root) for char in str(path)):
        raise InstallError("Install paths must not contain control characters.")
    for path, target in links.items():
        check_link(path, target)
    parent.mkdir(parents=True, exist_ok=True)
    with install_lock(root):
        current = current_release(root)
        captions = args.with_captions or bool(current and (current / "models/ggml-base.en.bin").is_file())
        if args.install_deps:
            install_dependencies(captions)
        env, ssl_flags = build_environment(captions)
        revision = output(["git", "rev-parse", "HEAD"], cwd=REPO).decode().strip()
        modified = output(["git", "diff", "--binary", "HEAD", "--"], cwd=REPO)
        identity = f"{revision}:{hashlib.sha256(modified).hexdigest()}:{int(captions)}\n"
        if current and (current / "install-id").read_text(encoding="utf-8") == identity:
            release = current
            phase("using the existing release")
        else:
            releases = root / "releases"
            releases.mkdir(mode=0o700, exist_ok=True)
            if releases.is_symlink():
                raise InstallError(f"Unrecognized release directory: {releases}")
            release = releases / f"{revision[:12]}-{uuid.uuid4().hex[:12]}"
            with tempfile.TemporaryDirectory(prefix="basicsip-build-") as temp:
                build_bundle(Path(temp), release, launcher, captions, env, ssl_flags)
            (release / "install-id").write_text(identity, encoding="utf-8")
        phase("activating release")
        publish(root, links, release)
    phase("ready")
    print(f"Start BasicSIP from your application menu, or run {shlex.quote(str(cli))}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install-deps", action="store_true",
                        help="use sudo to install build and wizard dependencies (Debian/Ubuntu or Arch)")
    parser.add_argument("--with-captions", action="store_true",
                        help="build the offline English caption engine and get the verified model")
    args = parser.parse_args()
    if sys.version_info < (3, 10) or os.geteuid() == 0:
        parser.error("Use Python 3.10 or newer and run the installer as your desktop user.")
    try:
        install(args)
    except (InstallError, OSError, subprocess.CalledProcessError) as error:
        phase("failed")
        if isinstance(error, subprocess.CalledProcessError):
            sys.exit(f"{Path(error.cmd[0]).name} failed with status {error.returncode}. See output above.")
        sys.exit(str(error))
    except KeyboardInterrupt:
        phase("interrupted")
        sys.exit(130)


if __name__ == "__main__":
    main()
