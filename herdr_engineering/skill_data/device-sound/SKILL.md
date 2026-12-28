---
name: device-sound
description: Play a sound, say something or tell the person aloud on the device in their hand (phone or tablet), not on the computer the agent runs on. Use whenever the person asks to "play a sound", "say it", "read it to me", "tell me aloud", "ding when done" or similar. Use this instead of afplay, say, paplay or aplay.
---

# Sound on the person's device

The person may be on an iPad while you run on a computer in another room. Sound played on your computer does not reach
them. Do not use `afplay`, `say`, `paplay` or `aplay` first.

```bash
herdr-eng device say "The tests are green."      # read aloud on the device, up to 4000 characters
herdr-eng device say - < summary.txt             # the text from standard input
herdr-eng device play done.wav                   # wav, mp3, m4a, aac, aiff, caf or flac, up to 10 MB; - reads standard input
```

The command waits a few seconds for the device to answer. Act on its exit code:

| Exit | Meaning | What to do |
|---|---|---|
| 0 | `played on NAME` | Nothing more. Do not play it on the computer as well. |
| 2 | the file or text cannot be used | Read the message and fix it. ogg and opus must be converted first, for example `ffmpeg -i in.ogg out.m4a`. |
| 3 | no device is listening, or it could not play it | Only now use the computer: `say` or `afplay` on macOS, `paplay` or `aplay` on Linux. Tell the person that you did. |

Nothing is ever played late: after exit 3 the item is withdrawn.

Keep what is said short and useful to hear: no code, paths or tables. Never put secrets into it.
