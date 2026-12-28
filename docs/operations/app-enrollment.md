# Connect a device from Settings

Install the terminal gateway on each computer first. It must support the native
`herdr://add?address=…` links. A gateway can be discovered or pinned manually.

## Automatic discovery

The optional Linux user timer runs on the deployment host every two minutes.
It matches fleet host IDs with online Tailscale DNS labels in the controller's
own tailnet, including the controller itself. For example, fleet ID `desk`
matches `desk.example.ts.net`. Each remote host must already be reachable by
its fleet ID over noninteractive SSH with a verified host key. Discovery does
not add SSH keys, scan ports, forward credentials or change device grants.

For each installation, the controller asks the gateway CLI for status, including
named gateways. Only successful reports for the computer's own Tailscale name
are accepted. The command uses the trial gateway virtual environment when present,
otherwise `~/.local/bin/herdr-eng`. A missing, stopped or unrecognized gateway
drops out on refresh. When refresh stops, the website ignores the inventory
after five minutes. Manual entries take precedence by label and address.

Run these commands from a reviewed checkout as the deployment user. The timer
needs Python 3 with PyYAML, Tailscale and SSH. The dry run prints only counts.

```sh
python3 scripts/app_enrollment_discovery.py --dry-run
install -d -m 700 ~/.local/lib/herdr-app-enrollment ~/.config/systemd/user
install -m 600 scripts/app_enrollment_discovery.py ~/.local/lib/herdr-app-enrollment/
install -m 600 deploy/control-plane/herdr-app-enrollment.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now herdr-app-enrollment.timer
systemctl --user start herdr-app-enrollment.service
```

The timer writes only gateway names, addresses and a timestamp to a private
directory mounted read-only in the web container. The web process has no SSH
credentials or Tailscale socket. Disable the timer to stop discovery.
A deployment with an existing keyed dashboard proxy can use
`herdr-deploy --ref COMMIT --with-dashboard-proxy` to update that proxy with
the web image and roll it back on failure. The option requires the same private
bind address, existing port, project and read-only key mount under
`~/.config/herdr-engineering/dashboard-proxy`. It cannot create a new listener.

## Manual addresses

Put each gateway's actual listening origin under
`sections.control_plane.values.terminal_gateways` in the fleet YAML.
This also supports machines whose SSH or Tailscale names differ from their fleet IDs.

```yaml
terminal_gateways:
  desktop: http://desktop.example.ts.net:29990
  laptop: https://laptop.example.ts.net:443
```

Use a Tailscale DNS name or tailnet IPv4 address for HTTP. Use HTTPS for other DNS names.
Specify the port explicitly. Plain origins without a port use 80 or 443, while the app's
bare host input defaults to 29990. No paths, login information or URL parameters are accepted.

1. Open the private operator dashboard and choose **Settings → Connect the HerdR app → Show enrollment codes**.
2. Choose a computer or the combined code for a small fleet. A large fleet gets individual codes.
3. Scan the QR code in the app, open the link on the same device, or copy the setup link.
4. Check the proposed computers and confirm them. The app still needs network access and the gateway
   still checks each device. Typing permission is a separate gateway decision.

Codes contain only addresses in the native `herdr://add?address=…` format. They are reusable, disclose
private computer addresses and cannot grant or revoke access. Closing the disclosure clears the displayed codes.
The POST uses the dashboard operator role. On an open listener every caller is an operator.
Use the authenticated dashboard or keep the listener private.

Run the real-server browser checks with `npx playwright test --config playwright.onboarding.config.ts`
in the development Python environment.
