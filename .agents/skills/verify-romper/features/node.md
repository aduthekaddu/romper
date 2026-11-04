# Install and control the desktop node

The owner installs one desktop, opens it behind Cloudflare Access, and can stop streaming while keeping the desktop session alive.

## Sub-features

- `node.setup` installs this checkout without changing unrelated host resources.
- `node.access` protects the public desktop and requires the Access AUD at tunnel ingress.
- `node.loopback` allows romper and refuses other local accounts.
- `node.lifecycle` stops and restarts the stream without replacing the desktop.
- `node.uninstall` removes resources romper recorded, plus its own CLI symlink and generated files under `/etc/romper`. It never removes reused Cloudflare resources.

## How to get to it (user POV)

Use `[mac] ./setup HOST`. Open `https://HOSTNAME` in a normal browser. Use `[host] romper stop` and `[host] romper start` for stream control. `[mac] uv run --locked romper uninstall HOST` is an explicit destructive user action, not verification cleanup.

## Driving it with romper and host-diff

Preconditions. Complete the host-session doctor. For installation proof, use the owner's existing private config and a private interactive terminal for missing credentials. Do not print `romper node env` or config files. Acquire the desktop before lifecycle or input tests. If the owner left the stream or tunnel stopped, record both units' enabled and active states before running `[host] sudo romper start`. Check the fast lane as in step 5 before using `[host] sudo romper stop` for cleanup. Restore both units' original states at the end.

1. `[mac]` Start the [host session](../references/host-session.md). For installer changes, run `./setup "$HOST"` from this PR's checkout privately. Record its exit, the Mac checkout SHA and the installed wheel version; the host records no commit. For documentation verification against an existing deployment, skip setup and label that limit.
2. `[mac]` Read the public response and the Cloudflare API through host-side filters. These commands emit assertions only.

   ```sh
   # [mac]
   ssh "$HOST" 'sudo -n /usr/bin/python3 -' <<'PY'
   import json, pathlib, subprocess, tomllib, urllib.parse
   data = tomllib.loads(pathlib.Path('/etc/romper/romper.toml').read_text())
   hostname = data['access']['hostname']
   check = subprocess.run(['romper', 'node', 'cloudflare', '--check'], capture_output=True)
   assert check.returncode == 0, 'Cloudflare readback failed'
   facts = json.loads(check.stdout)
   assert facts['access_app_domain'] == hostname, 'Access app does not cover this hostname'
   aud = facts['access_app_aud']
   assert aud and facts['tunnel_access_required'] is True
   assert facts['tunnel_access_aud'] == [aud]
   assert facts['allowed_idps_only_otp'] is True
   assert facts['policy_emails'] == [data['access']['email'].lower()]
   result = subprocess.run(['curl', '-sS', '-I', '--max-time', '20', 'https://' + data['access']['hostname']], capture_output=True)
   assert result.returncode == 0, 'Public HTTPS request failed'
   lines = result.stdout.decode().splitlines()
   codes = [line.split()[1] for line in lines if line.startswith('HTTP/')]
   locations = [line.split(':', 1)[1].strip() for line in lines if line.lower().startswith('location:')]
   assert codes and codes[-1] in {'302', '303', '307'}, 'Access redirect missing'
   assert locations, 'Access login location missing'
   redirect = urllib.parse.urlparse(locations[-1])
   assert redirect.scheme == 'https', 'Access login must use HTTPS'
   assert redirect.hostname == facts['team_domain'], 'redirect uses a different Access team'
   assert redirect.path == f"/cdn-cgi/access/login/{hostname}", 'redirect targets a different Access app'
   print('PASS public HTTPS redirects to this hostname’s configured Access app')
   print('PASS Access required, AUD matches, OTP only, owner policy matches')
   PY
   ```

3. `[host]` For the default stream port, run the following. If the configured port differs, obtain it inside a host process without printing private settings and use that numeric port.

   ```sh
   # [host]
   if sudo -n -u nobody curl --noproxy '*' -fsS -m 3 http://localhost:8780/ >/dev/null 2>&1; then
     echo 'FAIL: nobody reached the stream'
     exit 1
   fi
   sudo -n -u romper curl --noproxy '*' -fsS -m 3 http://localhost:8780/ >/dev/null
   echo 'PASS: nobody refused; romper allowed'
   ```

   A timeout alone is insufficient. Confirm the stream is healthy as romper and the refusal is caused by the owned loopback rule. Keep any firewall diagnostics private.
4. `[mac]` Run the [stream recipe](stream.md) for video, resize, terminal input, and sudo readback. The owner also signs in through Access once in a normal browser and confirms the desktop. Record confirmation only. This owner step cannot be replaced by the SSH relay.
5. `[host]` Before a lifecycle check, require the fast lane inactive, disabled, and unpublished. The stop command also takes down the fast lane. Start brings back only the main lane. Record `systemctl show -p MainPID --value romper-desktop.service` and the enabled and active states of `romper-stream.service` and `romper-tunnel.service`. Run `sudo romper stop` and require both stream and tunnel inactive and disabled, with the desktop active. Run `sudo romper start`. Require stream, tunnel, and desktop active, stream and tunnel enabled, and the desktop PID unchanged. Retest frames. Restore the original states of the stream and tunnel without stopping the desktop.
6. Clean up proof-created state and exit the host-session shell. Require the after snapshot and comparison to pass. For a full slice 2 pass, all of setup, Access, loopback, stream readbacks, and owner login confirmation must be observed.

## Gotchas

- Before using `[host] sudo romper start` in a lifecycle or cleanup check, require the desktop and firewall units already active and enabled. The start command enables both.

- The public request above runs on the host. For the plan's external browser boundary, also run `[mac] curl -sI https://HOSTNAME` privately using the owner's private hostname resolution, inspect its redirect, and report only the assertion. Never paste response headers.
- `cloudflare --check` exits nonzero unless exactly one Allow policy exists, the team domain is present, and both tunnel ingress rules exist (the desktop rule and the `^/romper(?:/.*)?$` rule). A host deployed before slice 6 fails even with correct Access. Its caller must still assert the reported Access, AUD, and OTP facts. Raw output contains hostname and policy emails.
- A normal SSH port forward connects to loopback as the SSH account and is refused. Use the existing smoke relay as romper.
- For uninstall changes, use a disposable owner-authorized node inside its own host-session wrapper. Record unrelated state, run `[mac] uv run --locked romper uninstall "$HOST"`, and check owned units, nftables table, `/opt/romper`, sudoers, and polkit files are removed while unrelated state, the romper home, and Tailscale remain. Test `--cloudflare` only with disposable romper-created resources and verify reused resources survive. Do not run this on the owner's working desktop. Before removal, set `reuse_expected=1` and capture `[mac] ssh "$HOST" sudo -n romper apps expected > "$proof/expected.private"` for the wrapper. Report expected removal separately.
