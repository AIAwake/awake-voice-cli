# Awake Voice

[Tiếng Việt](#tiếng-việt)

Hold F2 to dictate, watch the live preview, then release F2 to insert the
final text into the original field. If the field moves or cannot accept text,
Awake Voice keeps the result in memory by default. Press the dictation key
again to copy it, or Esc to discard it. On macOS, use Fn-F2 if the top row
sends media keys.

The Phase 1 CLI runs desktop dictation on Windows and macOS. Linux runs
the headless Antigravity engine for optional SSH backup.

## Quick start

### Install it yourself

You need Windows or macOS, Python 3.11 or newer, and an eligible personal
Google account for Antigravity (18+). Use a secondary free account you own
to keep dictation separate from your main account. Awake Voice has yet to
verify dictation on the free tier. [Account requirements and availability](#sign-in-and-check-the-real-engine)

1. Download the wheel, `SHA256SUMS`, and `awake-voice-phase1.zip` from the
   [latest GitHub release](https://github.com/AIAwake/awake-voice-cli/releases).
   Keep all three from the same release.
2. Verify the wheel and ZIP against `SHA256SUMS`, then extract the ZIP.
   Follow the [platform install commands](#install) to create a virtual
   environment, run `python -m pip install --require-hashes -r requirements-desktop.txt`
   inside it, then install the verified wheel with `--no-deps`. On Windows,
   use `& $voice` in place of `awake-voice` in the commands below.
3. Run `awake-voice install` to prepare your workspace. Install
   [Antigravity CLI](https://antigravity.google/docs/getting-started/?app=antigravity&tab=cli)
   if needed, then [open `agy` in the Awake Voice workspace](#sign-in-and-check-the-real-engine)
   and complete Google sign-in once. Exit `agy` when finished.
4. Run `awake-voice start` in your desktop session. Keep that terminal open
   and grant any required [desktop permissions](#run-dictation).
5. Focus a text field, hold **F2** while speaking, and release it to insert
   the text. On macOS, use **Fn-F2** if F2 sends a media key.

### Ask a coding agent to install it

Paste this into a coding agent running on the computer where you want to dictate.

```text
Install Awake Voice on this computer using the latest release and README from
https://github.com/AIAwake/awake-voice-cli
Check what's already installed and reuse compatible components.
Ask me only when I need to sign in to Google or grant OS permissions.
Never read or print tokens. Finish with awake-voice doctor and awake-voice selftest.
```

## How it works

```text
Hold dictation key -> microphone -> authenticated Awake Voice gateway
  -> loopback PCM feed (ANTIGRAVITY_MIC) -> signed-in agy in a PTY
  -> terminal prompt text -> gateway -> live pill -> focused field on release
```

The gateway starts the official Antigravity CLI (`agy`) in an interactive
pseudoterminal under the local user's existing sign-in. Holding the dictation
key starts capture and triggers Antigravity's F5 dictation. The desktop sends
audio to the local TLS gateway, or to an explicitly configured backup through
an SSH forward. The gateway sends raw 16 kHz mono PCM16 over a loopback TCP
socket and checks that the connecting socket belongs to the CLI or one of its
descendants. Google documents `ANTIGRAVITY_MIC` for this connection with
`agy mic-serve`. Awake Voice supplies its own PCM sender. The guide describes
raw audio over the socket, with no separate third-party sender specification.
[Antigravity CLI dictation](https://antigravity.google/docs/cli/commands/voice/)

Awake Voice reconstructs its child terminal's prompt from terminal output and
polls the gateway for text changes to show in the live pill. On release, it
finishes dictation and inserts the result into the original editable field or
uses the configured fallback. Esc discards the take. Awake Voice leaves
submission of the resulting text to the user.

### Latency and resource use

The engine keeps one ready CLI process. It sends small audio blocks while
the key is held, and the Antigravity service handles transcription. Desktop
capture is configured for 30 ms blocks. An earlier v13 local selftest with
a real Antigravity CLI sent 99 WAV chunks per run, using 50 ms chunks
(1,600 bytes per full chunk).

| Real CLI synthetic-audio selftest | First partial | Total |
| --- | ---: | ---: |
| macOS, agy 1.5.30 | 1,510 ms | 5,950 ms |
| Windows, agy 1.5.31 | 1,297 ms | 5,922 ms |

These are measurements from two earlier runs. Total time includes pacing the
synthetic clip. Idle CPU and RAM were not measured.

## Terms and responsible use

The Antigravity terms permit use of the unmodified CLI through supported
interfaces. Awake Voice runs the official binary without modifying it,
extracting Google credentials, calling private Google APIs, sharing account
entitlements, or bypassing quotas. We found no Google documentation confirming
that this project's replacement PCM sender or its parsing of the terminal
prompt qualifies as a supported integration. This project cannot guarantee that
Google permits this particular combination. [Antigravity Additional Terms,
section 6](https://antigravity.google/terms/) ·
[Google Terms of Service](https://policies.google.com/terms)

An eligible adult may dedicate a separately owned personal account on the free
tier to dictation to keep its activity and quota separate from their main
account. Use only your own account and respect Google’s eligibility rules,
limits and enforcement. Review the applicable terms and privacy settings,
and dictate only material you have permission to send to Antigravity for
processing. [Antigravity eligibility FAQ](https://antigravity.google/docs/faq/#why-cant-i-sign-in-with-my-personal-google-account) ·
[Google Privacy Policy](https://policies.google.com/privacy)

## Beyond this release (reference)

This repository is the single public release of Awake Voice. The broader
Voice setup has the capabilities below. This section is a design reference.
These components are outside the scope of this package.

- **IDE plugin and dashboard.** A plugin presents recent activity, charts
  and controls on its Home page, with dedicated views for history, usage,
  learned words and settings.
- **Local dictionary corrections.** A user-managed dictionary replaces
  matching words and phrases on the device during dictation. Users can
  review, accept or remove corrections learned from edits.
- **Word suggestions.** A manual or scheduled daily batch groups eligible
  takes and proposes vocabulary changes. The interface shows progress and
  lets users accept, reject or undo changes.
- **Microphone test.** A settings panel tests the selected input and shows
  whether it receives a signal before the user starts dictating.
- **Local history.** A retention setting controls how long completed takes
  are available for transcript copying and audio playback.
- **Usage across machines.** Devices share aggregate counts of sent
  messages and separate totals for dictated and typed words. Charts can show
  one device or combined usage over selectable periods.
- **Desktop controls.** Additional hold and toggle modes, silence timeout,
  and a recognition language setting complement hold-to-dictate. Optional
  automatic send is limited to the integrated composer.
- **Managed transcription.** Each desktop prefers its local engine. The
  broader setup can select available engines, renew idle sessions and
  recover long takes, with a shared server as a backup route.
- **Re-listening.** A separate service can transcribe a queued recording
  again for the correction workflow without taking over the live session.
- **Web and other devices.** Supported clients can use the backup service
  for streaming dictation or transcription from an uploaded recording.

## Install

Use Python 3.11 or newer and a dedicated virtual environment. Obtain the
source ZIP, matching wheel and `SHA256SUMS` from the same trusted release.
In a fresh directory, put `awake-voice-phase1.zip` and `SHA256SUMS` at the top
level and the wheel under `dist/`. Verify the two files before extracting the
ZIP into that directory. The ZIP supplies the hash-locked dependency lists.

On macOS, verify and extract with

```sh
shasum -a 256 -c SHA256SUMS && unzip awake-voice-phase1.zip
```

On Linux, use `sha256sum -c SHA256SUMS && unzip awake-voice-phase1.zip`.
On Windows, run the following in PowerShell.

```powershell
$wheel = 'dist/awake_voice-0.1.1-py3-none-any.whl'
$manifest = Get-Content -LiteralPath .\SHA256SUMS -ErrorAction Stop
foreach ($file in @('awake-voice-phase1.zip', $wheel)) {
    $pattern = '^([a-f0-9]{64}) [ *]' + [regex]::Escape($file) + '$'
    $entry = @($manifest | Where-Object { $_ -match $pattern })
    if ($entry.Count -ne 1) { throw "Expected one release hash for $file" }
    $expected = ($entry[0] -split ' ', 2)[0]
    $actual = (Get-FileHash -LiteralPath $file -Algorithm SHA256 -ErrorAction Stop).Hash
    if ($actual -ne $expected) { throw "Release hash mismatch for $file" }
}
Expand-Archive -LiteralPath .\awake-voice-phase1.zip -DestinationPath . -ErrorAction Stop
```

Continue only once both hashes match. Install the platform's locked dependencies
first. Install the verified project wheel with `--no-deps` so pip uses those
dependencies without resolving them again. For a source build from the verified
ZIP, install `requirements-build.txt` with `--require-hashes`, then run
`python -m build --no-isolation --wheel`.

### macOS desktop

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements-desktop.txt &&
  .venv/bin/python -m pip install --no-deps ./dist/awake_voice-0.1.1-py3-none-any.whl
source .venv/bin/activate
```

### Windows desktop

```powershell
py -3 -m venv .venv
if ($LASTEXITCODE) { throw "Could not create the virtual environment" }
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install --require-hashes -r requirements-desktop.txt
if ($LASTEXITCODE) { throw "Locked dependency install failed" }
& $python -m pip install --no-deps $wheel
if ($LASTEXITCODE) { throw "Verified wheel install failed" }
$voice = (Resolve-Path .\.venv\Scripts\awake-voice.exe).Path
& $voice --version
```

In the PowerShell examples below, replace `awake-voice` with `& $voice`.
This uses the venv without changing PowerShell execution policy.

### Linux headless

```sh
engine_home="$HOME/.local/share/awake-voice-engine"
mkdir -p -m 700 "$engine_home/workspace"
python3 -m venv "$engine_home/venv"
"$engine_home/venv/bin/python" -m pip install --require-hashes -r requirements-runtime.txt &&
  "$engine_home/venv/bin/python" -m pip install --no-deps ./dist/awake_voice-0.1.1-py3-none-any.whl
export AWAKE_VOICE_STATE_DIR="$engine_home/state"
export AWAKE_VOICE_WORKSPACE="$engine_home/workspace"
export AWAKE_VOICE_PORT=18784
source "$engine_home/venv/bin/activate"
```

## Check the installation before sign-in

```text
awake-voice install
awake-voice doctor --offline
awake-voice selftest --offline
```

The offline doctor checks the bundled WAV and engine fixture without reading
account state or opening a microphone. The separate `doctor --engine-only`
check can report missing or unreachable prerequisites until the real engine
is set up. The offline selftest starts the
bundled fake PTY engine on an ephemeral loopback port, checks the exact
bundled audio stream and requires a partial and final. It uses no Antigravity
account, microphone, desktop hotkey or configured backup. The result reports
`engine=offline_fixture`.

## Test the desktop in a sandbox without an account

Use a disposable macOS VM or Windows Sandbox with a logged-in desktop. Install
inside the guest and run the three commands above. The offline doctor should report both fixture files ready. The headless offline
selftest should report `engine=offline_fixture` and `matched=5`.

On macOS, a human grants the guest terminal the required permissions in
System Settings > Privacy & Security. Keep existing Accessibility and Input
Monitoring grants and reopen the terminal after a change. The offline desktop
test uses no microphone. macOS 27.3 splits Accessibility permissions across
two settings. For a new setup, choose access limited to the test editor where
the OS offers it. If macOS still denies keyboard event posting, report that
the native test is blocked and keep the OS protections in place.
See [Apple’s permission settings](https://support.apple.com/en-us/149699).

Run this in the guest terminal:

```text
awake-voice selftest --offline --desktop
```

Focus a blank TextEdit or Notepad document. Hold F2 (or the configured
Windows function key) for six seconds and look for `garden quiet` in the floating pill while the key is down. Release F2 and
check that `garden quiet yellow bird window` appears in the document. If the
focused field cannot accept insertion, verify the clipboard separately and
record that insertion did not pass. Ctrl-C in the guest terminal exits the
test. Report observed results for the hotkey, live preview and delivery
separately. The desktop command's exit code alone does not verify any of them.

This test sends only the bundled synthetic WAV to a bundled fake engine on an
ephemeral loopback port. It does not use saved settings or the SSH backup.
A sandbox needs no Antigravity or Google account. Use a signed-in test
environment for the real-engine check below.

## Sign in and check the real engine

Real dictation requires an eligible personal Google Account. Google lists an
18+ minimum age and availability by country or territory. For eligible adults
who want to separate dictation from their main account, use a secondary
personal account you own. The free plan includes CLI access and a weekly
baseline quota. The voice guide excludes business and enterprise accounts,
with no explicit free-tier CLI dictation eligibility statement or dictation
quota. A live laptop test used Google AI Pro. Awake Voice has not verified dictation on a free
account. [Account eligibility](https://antigravity.google/docs/faq/#why-cant-i-sign-in-with-my-personal-google-account) ·
[Antigravity plans](https://antigravity.google/docs/plans/) ·
[CLI dictation availability](https://antigravity.google/docs/cli/commands/voice/#availability)

Install [Antigravity CLI](https://antigravity.google/docs/getting-started/?app=antigravity&tab=cli)
and verify it with `agy --version`. Open it in the dedicated Awake Voice
workspace as the user who will run Awake Voice. By default, use the
`workspace` subdirectory created by `awake-voice install` inside the state
directory described below. If you set `AWAKE_VOICE_WORKSPACE`, use that
directory. A human completes the welcome screens and Google sign-in, reviews the trust
prompt for that dedicated workspace, and then exits Antigravity. Return to
the terminal with your Awake Voice settings and run:

```text
awake-voice start --engine-only
awake-voice doctor --engine-only
```

If doctor shows `engine=starting`, rerun it until it reports `engine=ready`.
For `engine=setup_required`, stop Awake Voice and reopen Antigravity in the
same workspace to finish setup. Once ready, run `awake-voice selftest` and
`awake-voice stop`.

On Linux, finish any pending sign-in or workspace trust in an interactive
SSH terminal as the same user that runs the engine. After `awake-voice install`,
use the following commands with the same state settings as the engine:

```sh
state_dir="${AWAKE_VOICE_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/awake-voice-phase1}"
cd "${AWAKE_VOICE_WORKSPACE:-$state_dir/workspace}"
"${AWAKE_VOICE_AGY:-agy}"
```

If Antigravity shows a login menu, select **Continue with Google** with
your eligible personal account, complete sign-in yourself and review any trust
prompt for this workspace. Exit Antigravity before restarting the engine.
Run `awake-voice doctor --engine-only` until it reports `engine=ready`.

On Linux you can instead manage engine startup and shutdown with systemd.
The systemd user unit supplies the state and workspace directories and reads
the port from private `state/engine.env`. It runs the absolute executable at
`%h/.local/share/awake-voice-engine/venv/bin/awake-voice` in the unit.
Set a service-local `PATH` that includes the directory containing `agy`,
or set `AWAKE_VOICE_AGY` to its executable path. See [Linux deployment](deploy/README.md).

## Run dictation

```text
awake-voice start
```

`install` initializes private state and creates the installation's app token.
Repeat it to check existing state while preserving the token. Run `start` in
the interactive desktop session. Keep the terminal open, and use Ctrl-C or
`awake-voice stop` from a second terminal with the same state settings.
On macOS, allow Accessibility, Input Monitoring and Microphone for the
process responsible for dictation in System Settings > Privacy & Security.
Restart the terminal after changing access and run `awake-voice doctor`
to check the permissions. On Windows, enable microphone access for
desktop apps in Privacy settings and use an interactive Windows session. If
another app has registered F2, choose an unused Windows function key from F1
through F11. For example, set `$env:AWAKE_VOICE_HOTKEY = "F3"` in PowerShell
before running `awake-voice start`. Hold and release the selected key to dictate.
On Windows and macOS, the pill opens near the focused field. It shows
listening, live text, finishing on release, and the final result. Press Esc
to cancel. If the microphone or engine is unavailable, the pill briefly shows
what went wrong. When the focused text field cannot be found, the pill uses a fallback position
near the pointer on macOS or at the bottom of the foreground window on
Windows. If the app cannot insert the final text, it uses the configured
clipboard fallback. Paste with Ctrl+V on Windows or ⌘V on macOS. Set `AWAKE_VOICE_PILL_LANGUAGE=vi` before
starting to use Vietnamese status and error messages.

- `awake-voice status` reports the managed instance and authenticated engine state.
- `awake-voice doctor` checks the agy executable, engine readiness and whether an audio input can open. It also reports when the last take received zero bytes from the selected microphone. On macOS it also reports the three OS permission states. Use `doctor --engine-only` to skip desktop and microphone checks.
- `awake-voice selftest` streams bundled synthetic speech to a ready engine. It requires a live partial and expected final words, then reports counts and timings without typing or printing transcript text. On failure, it reports the request and a short reason code.
- `awake-voice start --engine-only` starts a background engine. Add `--foreground` for a service or troubleshooting.
- `awake-voice stop` targets the instance associated with the current state directory and waits for shutdown.

For temporary troubleshooting, set `AWAKE_VOICE_DIAGNOSTICS=1` before
`awake-voice start`. The console records hotkey edges, capture device index,
sample rate, PCM byte count, and peak level without audio or transcript text.

## Instance settings

The engine listens on `127.0.0.1:8765` by default. Set `AWAKE_VOICE_PORT`
to choose a free port and `AWAKE_VOICE_STATE_DIR` to select a dedicated
directory. Use the same settings in each terminal for an instance. On
Windows the default state directory is `Awake Voice\Phase 1` under
`LOCALAPPDATA`. On macOS and Linux it is `awake-voice-phase1` under
`XDG_STATE_HOME` or `~/.local/state`.

The app token is in the state's `token` file. On macOS and Linux, keep the
state and workspace directories private to your user, and keep each token
file owner-only. On macOS, extended ACLs also must grant access only to
your user. Use `ls -lde` to inspect permissions. On Windows, setup creates a state and workspace ACL and
token DACL limited to your user and SYSTEM. Existing directories or tokens
with broader permissions are rejected. Keep the state out of shared and
synced directories. To migrate, move to a new private state directory and
configure your backup to use the new token if you created one.

The client authenticates the gateway certificate over the same TLS
connection before sending any bearer token or audio, including when using
an SSH forward. The configured `http://127.0.0.1` URL supplies the loopback
address and port. The client still uses TLS on that connection. Update
desktop and backup engine together. On a shared machine, another local
account can occupy a port while the engine or forward is down. Use a free
port or restore the forward if the client reports an unverified gateway.

The engine checks the OS ownership of the loopback microphone connection
before sending audio. It accepts one connection per take from the agy
process it started or one of that process’s descendants. If the OS cannot
verify the peer, audio delivery fails closed.

To opt into automatic copying, set `AWAKE_VOICE_CLIPBOARD_FALLBACK` before
starting dictation.

| Setting | When insertion fails |
| --- | --- |
| `manual` (default) | Keep the result in memory. Press the configured dictation key again to copy, or Esc to discard it. |
| `auto` | Copy the result for manual paste. |
| `auto_clear` (Windows only) | Copy the result for manual paste. After 60 seconds or on normal exit, try to clear the copy if the clipboard still holds it. Awake Voice logs a warning if it cannot verify or clear the copy. |

Awake Voice inserts text directly when it can identify the focused field as
editable. When editability is unknown, it uses the selected fallback.
Successful insertion leaves the clipboard untouched. Windows marks copies
for exclusion from history and cloud clipboard. macOS keeps copies on the
current device and marks them concealed and transient. Apps and clipboard
managers can still read the current clipboard. On macOS, use `auto` or
`manual`. AppKit provides separate check and clear calls, which could erase
a newer clipboard item during automatic cleanup.

## Opt in to the SSH backup

Start a separately installed, ready Linux engine on loopback port 18784.
In a desktop terminal, connect to that Linux user and forward the port.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18784:127.0.0.1:18784 engine-host
```

Using the Linux listener port on both ends makes the desktop URL match
the gateway's expected HTTP Host header. The desktop forward port must differ
from the desktop primary port. Provision the Linux app token in a private file on
the desktop, then set these variables in the environment used to run
`awake-voice start` (use `$env:` assignments in PowerShell).

```sh
export AWAKE_VOICE_BACKUP_URL=http://127.0.0.1:18784
export AWAKE_VOICE_BACKUP_TOKEN_FILE="$HOME/.config/awake-voice/backup-token"
awake-voice selftest --backup
```

### Create a private Windows backup-token file

Run from PowerShell as the Windows user who will run Awake Voice. The example
creates an empty file, sets its owner and ACL, then prompts for the Linux app
token without echoing it. Choose a new file under your unsynced local profile.

```powershell
$path = Join-Path $env:LOCALAPPDATA 'awake-voice-backup-token'
New-Item -Path $path -ItemType File -ErrorAction Stop | Out-Null
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$system = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$acl = [System.Security.AccessControl.FileSecurity]::new()
$acl.SetOwner($user)
$acl.SetAccessRuleProtection($true, $false)
foreach ($sid in @($user, $system)) {
    $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
        $sid, 'FullControl', 'Allow'
    )
    $acl.AddAccessRule($rule)
}
Set-Acl -LiteralPath $path -AclObject $acl -ErrorAction Stop
Get-Acl -LiteralPath $path | Format-List Owner, AccessToString
$secret = Read-Host 'Linux Awake Voice app token' -AsSecureString
$buffer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
try {
    [IO.File]::WriteAllText($path, [Runtime.InteropServices.Marshal]::PtrToStringBSTR($buffer))
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($buffer)
    $secret.Dispose()
}
$env:AWAKE_VOICE_BACKUP_TOKEN_FILE = $path
$env:AWAKE_VOICE_BACKUP_URL = 'http://127.0.0.1:18784'
& $voice selftest --backup
```

If the desktop must forward a different local port, for example
`127.0.0.1:18785:127.0.0.1:18784`, set `AWAKE_VOICE_BACKUP_URL` to
`http://127.0.0.1:18785` and `AWAKE_VOICE_BACKUP_HOST_PORT=18784`.
The client connects to port 18785 and sends `Host: 127.0.0.1:18784`.
This applies to dictation and `selftest --backup`.

Each new take starts at the local engine. A transport or engine failure
can move the active take to the backup if its audio fits within the
30-second replay buffer. Remove the backup variables and restart the
desktop instance to disable failover.

## Update

Stop the instance with `awake-voice stop` using its existing state settings.
For a Linux user service, run `systemctl --user stop awake-voice-engine.service`.
Follow [Install](#install) to verify and extract the new release in a fresh
directory. Use the Python from your existing venv. Reinstall every locked
dependency with hash verification, including already-installed versions, before
reinstalling the verified project wheel. Select
`requirements-desktop.txt` for macOS or Windows, or
`requirements-runtime.txt` for Linux. For example, from an active desktop venv

```sh
python -m pip install --force-reinstall --require-hashes -r requirements-desktop.txt &&
  python -m pip install --force-reinstall --no-deps ./dist/awake_voice-0.1.1-py3-none-any.whl
```

In PowerShell, use the existing venv's `Scripts\python.exe`, run the two
commands separately and check that the first exits successfully before
running the second. Use the verified wheel filename from the new release.
Run `awake-voice --version`, `awake-voice doctor --offline` and
`awake-voice selftest --offline`. If Antigravity is already set up, start the
engine again and check `doctor --engine-only` and the real-engine selftest.

## Testing in a sandbox with an AI agent

Before installing, inventory the target environment. Check the existing Python
version (3.11+), the selected venv and `awake-voice --version`. Reuse compatible
Python, the venv and an up-to-date installation. Inspect the intended state
directory for the initialized workspace and token file without reading or
printing the token. Run `awake-voice install` only if state needs initialization.

Use `awake-voice status` and `awake-voice doctor --engine-only` with the target
settings to recognize an instance and a ready Antigravity engine. Check
`agy --version` before installing Antigravity. A ready engine confirms that
sign-in and workspace trust already work. If agy is installed and the engine
is stopped, check readiness in the intended workspace by starting an engine-only
test instance when authorized. Ask for human action only if setup is outstanding.
Preserve a running instance and its port and hotkey.

For desktop acceptance, inspect the guest's OS privacy settings for the current
Accessibility, Input Monitoring and microphone grants as applicable. Record
unknown if the OS offers no read-only status. Check the configured hotkey
against any running instance and probe availability only in the isolated
guest. Keep a working binding, and report conflicts before replacing a key
or closing another process. In an offline guest, treat Antigravity, real-engine
sign-in and microphone access as outside the offline test.

```text
Follow the README in the target environment. First report what is already
present or missing. Check Python 3.11+, the existing venv, installed Awake
Voice version and state, agy CLI, Antigravity sign-in and workspace trust,
OS and microphone permission status, the configured hotkey and whether it
is already registered or taken, and the running engine or instance. Inspect
status without reading secrets or opening a microphone. Reuse compatible
resources. Install, initialize or update only what is missing or incompatible.
Keep existing running instances, settings, consent and working hotkeys.

In a no-account sandbox, skip agy setup and microphone grants. Run
doctor --offline and selftest --offline. On macOS and Windows, verify the
offline desktop test over a blank guest document when the guest has an
interactive desktop. Ask the human only for the guest OS permissions needed for that test
that are missing. The human grants macOS Accessibility and Input Monitoring
in System Settings. Preserve existing grants and keep system protections in
place. If scoped permission still blocks keyboard event posting, report the
native test as blocked. Report the observed hotkey, preview and insertion
results separately. Leave the guest's microphone disabled.

For real Antigravity, reuse the signed-in, trusted workspace if it is ready.
If setup is required, ask me to complete the Google sign-in, first-run
screens or workspace trust decision that is still missing. Never automate
account creation, sign-in or consent, and never copy credentials into a
guest. Follow the README to verify the real engine in the signed-in test
environment designated for testing. Stop only a test instance that you started.

On failure, read the applicable doctor result and the selftest reason. Fix
the specific local prerequisite or setting, or use the Update instructions
to verify and install the latest approved release wheel and locked dependencies.
Preserve security checks. Keep audio and text inside the configured Awake Voice
path and do not send them to logs, other services or elsewhere. Report
check results and reason codes. Keep synthetic screenshots in the guest
or local test report.

On a second run, skip all setup that is present and working. Leave files,
permissions, hotkeys and running instances as they were. Rerun the applicable
doctor and selftest and report each preflight skip and the verification result.
```

## Remove Awake Voice

Stop the instance with `awake-voice stop` using the same state settings as
startup. On Linux, follow the [service removal steps](deploy/README.md#stop-or-remove)
if you installed the unit. Close the SSH forward if you configured a backup.
Run `python -m pip uninstall awake-voice` using the venv's Python, or remove the
dedicated venv. To erase local Voice settings and its app token, remove the
state directory after saving anything you need from its workspace. Remove
any backup-token copy you provisioned for this installation. Antigravity
manages its own installation and sign-in.

## Internal entry points

- `awake_voice.cli.main(argv)` is the installed CLI.
- `awake_voice.agy.spawn(argv, *, cwd, env, cols, rows)` opens the agy PTY.
- `awake_voice.gateway.serve(config)` runs the engine using `gateway.Config`
  with agy arguments, workspace, local port, app token and optional stop event.
- `awake_voice.typer.core.run(config, adapter)` runs the desktop lifecycle.
  Its configuration includes `gateway_url` and `token` and may include
  `backup_url`, `backup_token` and `backup_host_port`.
- `awake_voice.typer.windows.create()` and
  `awake_voice.typer.macos.create()` create the OS adapters.
- `awake_voice.typer.client.GatewayClient(url, token)` implements the
  authenticated loopback protocol used by desktop dictation and selftest.

From the extracted source ZIP or a checkout, install the test extra into your
active venv with `python -m pip install ".[test]"` before running
`python -m pytest tests/test_cli.py`. Desktop adapter tests also require the
desktop extra. The WAV source
and license notices are in [the fixture directory](src/awake_voice/fixtures/README.md).

To select an exact microphone route, set `AWAKE_VOICE_MIC_NAME` and
`AWAKE_VOICE_MIC_HOST_API` before starting. Use the device and host API names
reported by PortAudio. Awake Voice resolves the route again on each take.

## License

Awake Voice is released under the [MIT License](LICENSE). The synthetic WAV
fixture and Flite notices are documented in the [fixture directory](src/awake_voice/fixtures/README.md).

## Tiếng Việt

### Giới thiệu

Trên Windows hoặc macOS, chọn một ô nhập trong ứng dụng bất kỳ, giữ **F2**
và nói. Chữ hiện theo thời gian thực trên thanh nhỏ ngay phía trên ô khi
đủ chỗ. Thả phím để gõ chữ vào ô đang chọn.

Awake Voice dùng Antigravity CLI với tài khoản Google cá nhân của bạn
(18 tuổi trở lên). Nên dùng tài khoản phụ do bạn sở hữu. Awake Voice chưa
kiểm thử đọc chính tả trên gói miễn phí. Máy Linux có thể chạy bộ nhận
giọng nói dự phòng qua SSH.

Âm thanh và chữ chỉ truyền giữa thiết bị của bạn và Antigravity, qua máy
Linux của bạn nếu bật dự phòng. Awake Voice không ghi âm thanh hay chữ
vào nhật ký và xác minh tiến trình kết nối để chặn chương trình lạ nghe
luồng âm thanh. Nếu gõ vào ô thất bại, kết quả được giữ trong bộ nhớ.
Ở chế độ mặc định, bấm lại phím đọc để chép hoặc bấm **Esc** để bỏ.

### Bắt đầu nhanh

1. Trên Windows hoặc macOS có Python 3.11 trở lên, tải wheel, `SHA256SUMS`
   và `awake-voice-phase1.zip` từ cùng một [bản phát hành mới nhất](https://github.com/AIAwake/awake-voice-cli/releases).
2. Đối chiếu mã SHA-256 của wheel và ZIP với `SHA256SUMS` rồi giải nén ZIP.
   Làm theo [lệnh cài cho hệ điều hành của bạn](#install) để tạo môi trường
   ảo, cài thư viện bằng `--require-hashes` và cài wheel đã kiểm bằng
   `--no-deps`. Trên Windows, dùng `& $voice` thay cho `awake-voice` ở các
   bước sau.
3. Chạy `awake-voice install` để chuẩn bị thư mục làm việc. Cài Antigravity
   CLI nếu cần, rồi [mở `agy` trong thư mục làm việc của Awake Voice](#sign-in-and-check-the-real-engine).
   Đăng nhập Google một lần và thoát `agy` khi xong.
4. Chạy `awake-voice start`, giữ cửa sổ dòng lệnh mở và cấp các
   [quyền hệ điều hành cần thiết](#run-dictation).
5. Chọn ô nhập, giữ **F2** để nói rồi thả phím để gõ chữ. Trên macOS,
   dùng **Fn-F2** nếu F2 điều khiển đa phương tiện.

### Nhờ AI agent cài

Dán đoạn sau vào AI agent lập trình đang chạy trên máy bạn muốn dùng để đọc chính tả.

```text
Cài Awake Voice trên máy này theo README, dùng bản phát hành mới nhất tại
https://github.com/AIAwake/awake-voice-cli
Kiểm tra phần đã cài và dùng lại những thành phần tương thích.
Chỉ hỏi tôi khi cần đăng nhập Google hoặc cấp quyền hệ điều hành.
Không đọc hoặc in token. Chạy awake-voice doctor và awake-voice selftest để kiểm tra.
```

### Linux và web

Bản phát hành này chưa có ứng dụng web hay chế độ dùng máy từ xa làm bộ
nhận giọng nói chính. Linux chỉ chạy bộ dự phòng qua SSH cho máy Windows
hoặc macOS. Web và các thiết bị khác chỉ được mô tả trong
[Beyond this release](#beyond-this-release-reference).

### Lưu ý điều khoản

Hãy đọc [Terms and responsible use](#terms-and-responsible-use) trước khi
dùng. Awake Voice không bảo đảm Google chấp thuận cách tích hợp này.
