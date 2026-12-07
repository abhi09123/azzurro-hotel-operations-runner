# Hotel Operations Runner

A dependency-free Python program that operates the Azzurro Hotels interview simulation through its HTTP API.

## What it does

- Polls the live event stream and reconciles it with room state.
- Assigns clean, free and suitably sized rooms while respecting accessibility and booking comments.
- Preserves first-floor inventory for step-free guests.
- Dispatches two cleaners and one repair person while retrying transient API failures.
- Classifies guest messages, replies once, and escalates safety or refund requests.
- Supports live notice handling through reserved-room configuration and an event cursor for safe restarts.
- Logs decisions to `hotel-run.log` for review.

## Run

Python 3.9 or newer is sufficient; there are no third-party dependencies.

PowerShell:

```powershell
$env:HOTEL_API_KEY = "your-key"
python .\hotel_runner.py
```

Optional recovery settings:

```powershell
$env:HOTEL_START_AFTER = "40"
$env:HOTEL_RESERVED_ROOMS = "104,204,304,404"
```

The API key is read only from the environment and must never be committed.

## Design notes

The booking report is paginated and may be stale, so the runner loads every page at startup, applies booking events incrementally, and treats live room state as authoritative. This also prevents duplicate moves when an old API accepts a request but returns a timeout.

## Evaluation and copyright

This repository is provided publicly solely for recruitment and technical-evaluation purposes.

Copyright © 2026 Abhinav Sharma. All rights reserved. No commercial use, copying, modification, redistribution, or sublicensing is permitted without prior written permission from the copyright holder.

No open-source license is granted. Public availability of the source code does not place it in the public domain.
