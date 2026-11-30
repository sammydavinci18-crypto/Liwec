# Video/audio reverted to the "Liwec usability update" behaviour

Everything else from fix v7 is unchanged (whiteboard, slides, YouTube video
panel, polls, breakout rooms, timer, recordings, low-data mode, etc.).

What changed (6 files):

- static/js/webrtc.js
  - Camera/mic requested with plain defaults (no forced 640x360 / 24fps for
    students, no HD request for teachers, no custom audio constraints).
  - Other people's sound plays from their video tile again. The separate hidden
    <audio> players and the "tap to turn on sound" button are removed.
  - No bitrate cap / downscaling on the teacher's video.
- config.py: MESH_VIDEO_LIMIT default 0 (no limit), STUN default back to
  Google only, new USE_LIVEKIT switch (off by default).
- rtc.py: LiveKit only counts as enabled when USE_LIVEKIT=1, so calls use plain
  peer-to-peer even if LIVEKIT_* variables are still set on Render.
- sockets.py: "mesh_full" (join with video off) only triggers when a limit > 0.
- templates/meeting_room.html: webrtc.js cache-buster bumped.
- render.yaml / render.docker.yaml: comments only.

To bring LiveKit back later: set USE_LIVEKIT=1 (plus the LIVEKIT_* keys).
