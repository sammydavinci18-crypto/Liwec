# Call reliability update

## What was wrong
1. **No TURN relay.** Calls are peer-to-peer and the only helper was a public STUN server.
   Phones on mobile data (carrier NAT) and strict Wi-Fi cannot reach each other that way, so
   some people connect, most cannot hear or see anyone. This is the main cause of
   "sometimes they hear, mostly they can't". Fix: set a TURN service (see below).
2. **Sound depended on the picture tile.** Tiles were rebuilt on every new track, so the
   sound restarted and sometimes the browser refused to restart it. Now every person has
   their own hidden audio player, a watchdog restarts it if it stops, and a "Tap here to turn
   on the sound" button appears only if the browser blocks it.
3. **Lost signalling was never repaired.** If a teacher reloaded and one message was lost,
   the pair stayed disconnected until somebody reloaded. Now every browser asks the server
   who is in the room every 5 s (`sync_peers` / `peer_list`) and re-calls anybody missing,
   and closes connections to people who left. Simultaneous calls ("glare") are handled, and a
   failed step closes the half-built connection so it is rebuilt.
4. **Reload now says goodbye** (`pagehide`), so others drop the old connection at once.

## Student link
Shared links are now always built from `PUBLIC_BASE_URL` (Render sets `RENDER_EXTERNAL_URL`
automatically), never from whatever address the teacher had open (localhost, a private IP,
a tunnel...), which only worked for the teacher. See `urls.py`.

## Turn on TURN (needed)
Cloudflare Realtime TURN (free allowance, no server): create a TURN key in the Cloudflare
dashboard, then on Render set `CLOUDFLARE_TURN_KEY_ID` and `CLOUDFLARE_TURN_API_TOKEN`.
The room page's host warning ("needs a TURN relay") disappears once it is set.
Any other provider: `ICE_SERVERS=turn:...` plus `TURN_USERNAME` / `TURN_CREDENTIAL`.

## Bigger classes
Peer-to-peer gets heavy beyond ~8 people with cameras. The LiveKit path already in the code
is the next step (`USE_LIVEKIT=1` + keys); it has not been tested against a live server.
