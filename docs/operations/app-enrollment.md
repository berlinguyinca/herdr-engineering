# Connect a device from Settings

Install the terminal gateway on each computer first. Put its actual listening origin under
`sections.control_plane.values.terminal_gateways` in the fleet YAML. Use the same mapping as
the terminal attach service. The dashboard never discovers or contacts these addresses.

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
