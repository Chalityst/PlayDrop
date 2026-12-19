# PlayDrop
A self-hosted, AirDrop-style file transfer between your PC and iPhone over your local Wi‑Fi.

- No file size limit (streamed to/from disk, resumable downloads)
- Upload from iPhone to PC, download from PC to iPhone, drag-and-drop on desktop
- Animated wave UI with chromatic aberration, light/dark mode

## Run
```
python playdrop.py [folder] [port]
```
Defaults: `./shared`, port `8765`. Open the printed `http://…` link in Safari on the iPhone (same Wi‑Fi).

Requires only Python 3. Traffic is plain HTTP — anyone on the same Wi‑Fi can open it, so use it only on a network you trust.

## Performance
- Big files upload in 8 MB pieces, 3 at a time, each retried on its own after a Wi‑Fi drop.
- Connections are kept alive (HTTP/1.1), so upload pieces and the 2.5 s device heartbeat reuse one TCP connection instead of opening a new one each time.
- Large shared folders stay cheap: the folder is read in one pass, with no per-file lookups. With 2,000 files a heartbeat takes about 3 ms (it was about 57 ms before) and the file list about 15 ms (about 112 ms before), measured locally.
- The page only redraws devices that changed and only reloads the file list while it is open. The wave animation runs at about 30 fps at a capped resolution.
