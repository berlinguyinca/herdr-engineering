### Add: one command to set up the terminal gateway, `allow`/`disallow`, and the Tailscale app on macOS

- Why: setting the gateway up took knowing full device names, the right extra and Tailscale's state, and a Mac with the
  ordinary Tailscale app denied everybody.
- `herdr-eng terminal-gateway setup` checks what is missing and names the command, installs watch-only, shows the setup link
  as a QR code and asks which of your phones and tablets may type (none by default). `status --qr` shows the code again.
- `herdr-eng terminal-gateway allow DEVICE` and `disallow DEVICE` change who may type without touching the rest.
- On a Mac without tailscaled's socket, the gateway asks the Tailscale app's command line who is calling; any doubt denies.
- The `terminal-gateway` extra now includes `segno` (QR codes).
