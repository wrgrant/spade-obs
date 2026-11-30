# Architecture

`spade_relay.py` uses one camera session on UDP port 8030 while a client watches either video endpoint. It reassembles the JPEG chunks and decodes the packed accelerometer data. One stream uses the original JPEGs. The other rotates and masks the image and feeds a bounded playback buffer.

The HTTP listener binds to IPv4 loopback on port 45100. `/stream` serves the leveled MJPEG, `/raw` serves the original frames, and `/status` combines in-memory stream metrics with read-only device queries on UDP port 50000. `spade_overlay.html` is served at `/overlay` and polls `/status` from the same origin.

`Spade.json` is a sample OBS scene collection. Its Media Source uses `/stream` and its Browser Source uses `/overlay`. Each endpoint is also usable without importing the collection.
