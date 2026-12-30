# mywant-spotify-plugin

A MyWant want type that shows the track currently playing on Spotify — title,
artist, album artwork, progress — and lets you control playback (play / pause /
next / previous / volume) from the want card.

Playback state is polled through the Spotify Web API about once every 5 seconds.
Actions are picked up faster: the card writes to the want's `spotify_action`
state field and the monitor checks it every 300 ms.

The MyWant server signs in to Spotify, not the plugin. It keeps the app's
secret and the refresh token (`~/.mywant/secrets/spotify.json`) and lends the
script a short-lived access token — `POST /api/v1/wants/{id}/oauth/spotify/token`,
for the scopes the type declares (label `spotify-scopes`) — as it lends Gmail
its Google token. Neither the secret nor a refresh token reaches the plugin's
container, want state, script arguments, or logs.

## Install

```sh
mywant custom install onelittlenightmusic/mywant-spotify-plugin
```

Then restart the server so the want type and its agent are registered.

## Setup

1. Create a Spotify app at https://developer.spotify.com/dashboard and add this
   Redirect URI:

   ```
   http://127.0.0.1:8080/api/v1/oauth/callback
   ```

   Spotify rejects `localhost`, so `127.0.0.1` is required.

   This is where the browser comes back after the sign-in: the server, as
   your browser reaches it. On a server reached by another address, tell
   mywant that address and register `<it>/api/v1/oauth/callback` in Spotify:

   ```sh
   mywant config set public_url https://x.fly.dev   # or MYWANT_PUBLIC_URL in the server's environment
   ```

2. Put the credentials in `~/.mywant/config.yaml` under `environments`:

   ```yaml
   environments:
     SPOTIFY_CLIENT_ID: <your client id>
     SPOTIFY_CLIENT_SECRET: <your client secret>
   ```

3. Deploy the want under any name:

   ```sh
   mywant wants create -f - <<'YAML'
   wants:
     - metadata:
         name: my-spotify
         type: spotify
       spec:
         params: {}
   YAML
   ```

4. Sign in by clicking **Connect to Spotify** on the card, and approve in the
   browser. Spotify sends the browser back to the server with a code; the
   server takes it in the next time the script asks for a token. This is a
   one-time step, until Spotify takes the access back — then the card says why
   and shows the button again.

   The OAuth `state` parameter carries the want's name, which is how
   `/api/v1/oauth/callback` finds the want to hand the code to.

## Requirements

- A MyWant server that lends Spotify tokens (`/api/v1/wants/{id}/oauth/spotify/token`)
  and whose MRS agent expands `%{want_name}` in `skill_json_arg_template`
- Python 3.10+ (standard library; `certifi` is used if present)
- A Spotify account. **Premium is required for playback control** — the Web API
  rejects play/pause/next/volume on free accounts. Now-playing display works on
  free accounts.
- An active Spotify device. Spotify will not start playback on a device that
  isn't running, so `play` falls back to the first available device and reports
  "No available Spotify device found" if there is none.

## Files

| File | Purpose |
| :--- | :--- |
| `spotify.yaml` | want type: state fields, MRS monitor config, examples |
| `main.py` | borrows the server's token, polls the Web API, executes playback actions |
| `view/plugin.jsx` | want card UI (artwork, progress bar, transport controls) |

## Notes

- The card responds to width: narrow shows the compact player, wide adds a large
  album-art panel.
- On HTTP 429 the monitor records `rate_limit_until` and backs off until it
  passes, rather than hammering the API.
