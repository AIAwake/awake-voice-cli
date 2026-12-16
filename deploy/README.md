# Linux backup engine

Use a dedicated Linux user with a running systemd user manager. Use that same
user and home directory for interactive agy setup and for the service. Follow
the main README for the official agy setup and the engine-only wheel install.

## Install and start

Follow [Install](../README.md#install) to verify the release ZIP and wheel.
Run these commands from that verified, extracted release directory as the
Linux user.

```sh
umask 077
engine_home="$HOME/.local/share/awake-voice-engine"
install -d -m 700 "$engine_home" "$engine_home/state" "$engine_home/workspace"
python3 -m venv "$engine_home/venv"
"$engine_home/venv/bin/python" -m pip install --require-hashes -r requirements-runtime.txt &&
  "$engine_home/venv/bin/python" -m pip install --no-deps ./dist/awake_voice-0.1.1-py3-none-any.whl
AWAKE_VOICE_STATE_DIR="$engine_home/state" \
  AWAKE_VOICE_WORKSPACE="$engine_home/workspace" \
  "$engine_home/venv/bin/awake-voice" install
printf 'AWAKE_VOICE_PORT=18784\n' > "$engine_home/state/engine.env"
```

Continue after both pip commands succeed. The engine listens on `127.0.0.1`. The examples below use port `18784`.
The CLI creates the Linux installation's bearer token in `state/token`.
Keep the token and `engine.env` private.

```sh
systemd-analyze --user verify deploy/awake-voice-engine.service
install -D -m 644 deploy/awake-voice-engine.service \
  "$HOME/.config/systemd/user/awake-voice-engine.service"
systemctl --user daemon-reload
systemctl --user start awake-voice-engine.service
systemctl --user status awake-voice-engine.service
```

If startup reports that agy is missing, use
`systemctl --user edit awake-voice-engine.service` to set a service-local
`PATH` that includes the agy installation and system binary directories.
Then restart the service with `systemctl --user restart awake-voice-engine.service`.

The unit runs the engine in the foreground with display variables removed.
It works without desktop extras, a display server, a hotkey or a microphone.
Run it while the user manager is available. This setup makes no changes to
linger or the system manager.

## Connect from a desktop

Run the forward on the desktop and keep the SSH session open. Replace
`engine-host` with the SSH destination for the Linux user. Choose a free local
port distinct from the desktop's primary engine port, then use that same
port on the Linux listener. This keeps the HTTP Host value from the
desktop URL consistent with the Linux gateway's listener.

```sh
ssh -N -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:18784:127.0.0.1:18784 engine-host
```

Configure the desktop backup URL as `http://127.0.0.1:18784` and provision
the Linux engine's token using the main README's [backup setup](../README.md#opt-in-to-the-ssh-backup).
Use the desktop CLI to verify the authenticated TLS connection through the
forward and run the synthetic WAV check:

```sh
awake-voice selftest --backup
```

## Stop or remove

Close the SSH session from the desktop and run the following as the Linux
user. Remove the installed unit only if uninstalling.

```sh
systemctl --user stop awake-voice-engine.service
rm "$HOME/.config/systemd/user/awake-voice-engine.service"
systemctl --user daemon-reload
```

## Test the unit

Run the smoke as a disposable Linux user with a systemd user manager and
`ss` available. Provide an SSH config with a `voice-test-engine` alias
whose SSH server can reach the engine loopback in the same test container.
Pin the test SSH server's host key and configure non-interactive SSH
authentication. The smoke installs a fake executable and a runtime unit,
runs the verifier, probes health over a real SSH forward, and removes the
test unit and executable.

```sh
AWAKE_VOICE_TEST_SSH_CONFIG="$TEST_SSH_CONFIG" python3 -m pytest tests/test_linux_service.py
```
