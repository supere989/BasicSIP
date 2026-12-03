# BasicSIP

BasicSIP is a GTK SIP softphone for Linux, based on [Baresip v4.6.0](https://github.com/baresip/baresip/tree/v4.6.0). It supports native Wayland and X11, a StatusNotifierItem tray, separate microphone, speaker, and ringtone selection, and optional offline captions for incoming speech.

BasicSIP prefers Opus at 48 kHz and can negotiate PCMU or PCMA with G.711 peers. The call window shows the negotiated codec and sample rate. **Network details** shows SIP transport, SRTP status, RTP bitrate, and available RTCP measurements.

## Install on Linux

On **Ubuntu 24.04, 64-bit x86 (amd64)**, download the `.deb` and `SHA256SUMS` from the [BasicSIP releases](https://github.com/supere989/BasicSIP/releases/latest). From the download directory, verify and install the package.

```sh
sha256sum --check SHA256SUMS
sudo apt install ./basicsip_0.1.0_amd64.deb
```

Use the filename from the release you downloaded. Open **BasicSIP** from your applications menu or run `basicsip`. The package recommends KWallet for Twilio setup. See [Enable offline captions](#enable-offline-captions) to add a caption engine and model.

### Install from source

On other Linux distributions, or for a per-user install, clone BasicSIP and run the installer.

```sh
git clone https://github.com/supere989/BasicSIP.git
cd BasicSIP
./install.sh
```

Use `./install.sh --install-deps` to install the build and wizard dependencies, including KWallet, on Debian, Ubuntu, or Arch-based distributions. This flag asks for `sudo` for the package manager. On Arch, use package databases from your normal system update. Add `--with-captions` to build the optional offline English recognizer and download its verified model.

```sh
./install.sh --install-deps --with-captions
```

Open **BasicSIP** from your applications menu, or run `~/.local/bin/basicsip`. If `~/.local/bin` is on your `PATH`, the command is just `basicsip`. The installer builds pinned Libre and BasicSIP from source, then installs a versioned bundle under `${XDG_DATA_HOME:-$HOME/.local/share}/basicsip/install`. It leaves phone profiles and credentials alone. When you update the checkout and run the installer again, it switches the launchers to the completed release and keeps previous releases for running instances. An unchanged checkout can reuse its installed release. Existing captions are retained on update. A file or symlink at either launcher destination from another installation needs to be moved aside by its owner before installing.

For other Linux distributions, install a C compiler, CMake, Git, make, pkg-config, Python 3.10+, and development packages for OpenSSL 3, zlib, GTK 3, PulseAudio, and Opus. Install the system Python GObject bindings and GTK 3 typelibs. Captions also require a C++ compiler and curl. If the distro defaults to OpenSSL 4, install the parallel OpenSSL 3 development package (on Arch, `openssl-3`). For calling, use a running PulseAudio server or PipeWire with PulseAudio support.

## Build a bundle in the checkout

Install a C compiler, CMake, Git, pkg-config, Python 3, and development packages for OpenSSL 3, zlib, GTK 3, PulseAudio, and Opus. The PulseAudio module also works with PipeWire's PulseAudio-compatible server. The following package names are for Debian and Ubuntu.

```sh
sudo apt install build-essential cmake git pkg-config python3 libssl-dev zlib1g-dev libgtk-3-dev libpulse-dev libopus-dev
```

From the BasicSIP checkout, build the matching Libre dependency and the phone.

```sh
mkdir -p build
git clone --depth 1 --branch v4.6.0 https://github.com/baresip/re.git build/libre-source
cmake -S build/libre-source -B build/libre -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="$PWD/build/libre-prefix" -DCMAKE_INSTALL_LIBDIR=lib
cmake --build build/libre --parallel
cmake --install build/libre

cmake -S . -B build/phone -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_PREFIX_PATH="$PWD/build/libre-prefix" \
  -DMODULES='account;auconv;aufile;auresamp;ausine;contact;g711;gtk;menu;opus;pulse;srtp;stdio;stun;uuid'
cmake --build build/phone --parallel

python3 packaging/basicsip/bundle.py \
  --build build/phone --re-prefix build/libre-prefix \
  --re-license build/libre-source/LICENSE --output build/bundle
```

The resulting directory is a local build for compatible Linux systems. It uses the destination system's GTK, PulseAudio, Opus, OpenSSL, and other shared libraries. The commands in the remaining sections use `basicsip` for the installed launcher. For this manual build, use `./build/bundle/basicsip` in its place.

## Continuous integration

**BasicSIP Linux** runs on pushes and pull requests to `main` and on `basicsip-v*` tags. It builds the phone and its modules, runs the Baresip engine tests, checks the per-user installer, and verifies the installed Ubuntu package and its GTK windows in a disposable environment. On release tags, CI uploads the tested `.deb` and `SHA256SUMS` as workflow artifacts for maintainers to attach to the corresponding GitHub release. Workflows use read-only repository permissions. The inherited upstream portability, style, coverage, and sanitizer workflows remain available for manual diagnostics.

## Run and make a call

```sh
basicsip
```

The launcher creates a private profile at `~/.basicsip` on first run. Use `-f /path/to/profile` to keep a separate profile. The starter account listens on `127.0.0.1:15060` and uses local SIP without registration. To try it, call `sip:basicsip@127.0.0.1:15060` from a second local SIP client listening on a different port.

Use the **Phone menu** to dial a SIP URI or choose **Audio Devices**. For a manually configured provider account, use the provider's settings and update the private profile's loopback bind and transport to match your installation. See the [Baresip configuration guide](https://github.com/baresip/baresip/wiki/Configuration) for profile syntax. Keep credentials in your credential manager.

Choose **Minimize to System Tray** when a compatible desktop tray host is available. Activate the tray icon to restore the phone and any active call window.

## Set up Twilio

Open **Phone menu → Twilio Setup…**, or run `basicsip --setup-twilio`. Twilio setup uses the desktop KWallet to save credentials. For a manual install, add the KWallet daemon (`kwallet` on Arch, `kwallet6` on newer Debian and Ubuntu releases, or `libkf5wallet-bin` on Ubuntu 24.04), plus GTK's Python GObject bindings (`python3-gi` and `gir1.2-gtk-3.0` on Debian and Ubuntu). If you already use the `kwsecret` KWallet helper, set `BASICSIP_KWSECRET` to its absolute executable path before launching BasicSIP. The optional `BASICSIP_KWSECRET_DBUS_ADDRESS` selects a local Unix session bus for that helper alone.

1. Enter your Twilio Account SID, then use an API Key SID and secret or the account Auth Token. Choose **Preview setup** to review the dedicated domain and SIP username. Choose **Apply setup** to provision them in that account or subaccount. BasicSIP saves the API and generated SIP credentials in KWallet and stores only setup metadata and a dedicated phone profile locally. The profile uses verified SIP TLS and requires SRTP. Signing in again with the same account resumes the same setup.
2. Select **Start dedicated phone**, wait for **Registered over TLS**, then select **Load Twilio numbers**. Choose an owned number and confirm **Ring this phone…**. Answer on the dedicated phone and listen for the spoken phrase. Twilio may charge for the test call. The wizard can show Twilio's call status, and you can confirm the audio yourself. If a request ends without a definitive result, check Twilio Console before clearing or retrying it. The speaking test leaves number routes unchanged.
3. If you want number routing or PSTN dialing, configure a [protected voice handler](packaging/basicsip/twilio-functions/README.md) in the Twilio account you administer. Review and confirm changes under **Call routing**. For outbound calling use an explicit destination allowlist and an owned caller ID. BasicSIP enables call authentication only for the dedicated credentials. For incoming numbers with an existing application, trunk, or unknown handler, copy the wizard's SIP TwiML fragment into that handler using your usual change process. A number with no existing route can be pointed to the approved HTTPS handler after review.

Start the saved profile again from the wizard or run `basicsip --twilio-phone`. The loopback profile and other `-f` profiles remain independent. See Twilio's [SIP registration](https://www.twilio.com/docs/voice/api/sip-registration) and [secure media](https://www.twilio.com/docs/voice/api/secure-media) documentation for provider requirements.

For optional outbound routing, a restricted Twilio API key must be able to read the [SIP domain's IP access-control list mappings](https://www.twilio.com/docs/voice/sip/api/sip-ipaccesscontrollistmapping-resource). BasicSIP confirms the domain uses only its dedicated call credentials before it attaches the protected webhook.

## Enable offline captions

For a per-user source install, run `./install.sh --with-captions` to add English captions. Select **Live captions** in the call window. Speech recognition runs on the device and uses received call audio.

For the Ubuntu package, a manual bundle, or a custom model, follow the steps below.

Build the CPU-only [whisper.cpp v1.8.6](https://github.com/ggml-org/whisper.cpp/tree/v1.8.6) CLI with its Whisper and GGML libraries linked statically. The upstream model script requires a downloader such as `curl`. Run these commands in a directory where you want to keep the caption files.

```sh
mkdir -p build
git clone --depth 1 --branch v1.8.6 https://github.com/ggml-org/whisper.cpp.git build/whisper-source
cmake -S build/whisper-source -B build/whisper -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF -DWHISPER_BUILD_TESTS=OFF \
  -DWHISPER_BUILD_SERVER=OFF -DWHISPER_BUILD_EXAMPLES=ON
cmake --build build/whisper --parallel --target whisper-cli
sh build/whisper-source/models/download-ggml-model.sh base.en
printf '%s  %s\n' a03779c86df3323075f5e796cb2ce5029f00ec8869eee3fdfb897afe36c6d002 \
  build/whisper-source/models/ggml-base.en.bin | sha256sum --check

BASICSIP_WHISPER_CLI="$PWD/build/whisper/bin/whisper-cli" \
BASICSIP_WHISPER_MODEL="$PWD/build/whisper-source/models/ggml-base.en.bin" \
basicsip
```

The downloaded [GGML `base.en` file](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-base.en.bin) is a conversion of OpenAI's English Whisper model. [OpenAI Whisper](https://github.com/openai/whisper/blob/main/LICENSE) and [whisper.cpp](https://github.com/ggml-org/whisper.cpp/blob/v1.8.6/LICENSE) use the MIT license.

You can override the installed engine or model using `BASICSIP_WHISPER_CLI` and `BASICSIP_WHISPER_MODEL`. Set `BASICSIP_WHISPER_LANGUAGE` for a compatible multilingual model, or leave it at the default `en`. For an existing Whisper build with companion shared libraries, `BASICSIP_WHISPER_LIBRARY_PATH` can supply their directory to the recognizer.

## Optional journal logging

On a systemd desktop, this example forwards fixed readiness and report-state events. Keep the allowlist between the phone's combined output and the journal.

```sh
basicsip 2>&1 |
  awk '
    /^BasicSIP is ready[.]$/ { print "client_ready"; fflush() }
    /^gtk: call network RTCP measured$/ { print "call_rtcp_measured"; fflush() }
    /^gtk: call network RTCP stale$/ { print "call_rtcp_stale"; fflush() }
  ' | systemd-cat --identifier=basicsip
```

## License and upstream

BasicSIP carries forward the Baresip source and history. Copyright belongs to the Baresip Foundation, Alfred E. Heggestad, Richard Aas, Creytiv.com, and other contributors as credited in [LICENSE](LICENSE) and the source files. Distribution is under the BSD 3-Clause license. The [upstream Baresip README](https://github.com/baresip/baresip/blob/v4.6.0/README.md) describes the underlying engine and its wider module ecosystem.
