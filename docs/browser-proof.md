# Browser evidence fixture

This small, original UI is not an agent result; it is synthetic source data
exercised by real Playwright when an official browser is installed. It uses
only a new isolated context and an ephemeral `127.0.0.1` HTTP server. Browser
requests outside that origin are aborted. No signed-in profile, customer
information, external application, site, or credentials are used.

## Run

From the checkout, with the official Python Playwright package and compatible
official Chromium installed, plus local ffmpeg/ffprobe:

```sh
python -m dawn.browser_proof --output /tmp/dawn-example-new
python -m dawn.browser_proof --verify /tmp/dawn-example-new
```

The output directory must be fresh. The runner never installs dependencies by
itself. For a supported development machine, official install instruction:
`python -m playwright install chromium` (install the Python package through its
normal approved dependency workflow first). Chromium is launched headless with
its sandbox enabled. No workaround if the sandbox or official download fails.

The checks use real Playwright locators and assertions: initial queue counts,
add an item, mark it reviewed, change the filter and confirm the persisted state
after reload. A successful run records the full Playwright trace, original
browser WebM, and an actual 15-second MP4 excerpt (no synthetic padding or
composited footage). Checks are listed individually. Hashes, stream metadata,
trace action structure and actual duration are read back. Media is not approval
or independent confirmation of all application behavior.

| Exit | Manifest status | Meaning |
|---:|---|---|
| 0 | passed | Fixture checks ran and genuine-format media readback succeeded |
| 2 | failed | Browser started, but assertion/capture/readback did not fully succeed |
| 3 | unavailable | Required browser/runtime could not start; zero checks and media claimed |

The manifest is `status.json`. All results, including successful runs, are
explicitly `simulated:true` and `acceptance_evidence:false` because the app data
is a fixture. Nothing authorizes merge or represents a real customer project.
The validator assumes supervisor-owned storage; format/hashes cannot authenticate
a malicious same-UID writer, and a reel does not establish unrelated tests passed.

## Cloud validation on 2026-12-31

The Python Playwright package was present, but its compatible Chromium executable
was absent. The OS Chromium launcher resolved to a missing native binary.
The official pinned CDN URL returned HTTP 403 with an explicit site-blocked
header during direct preflight; no alternate download or bypass was attempted.
The actual CLI returned exit 3, created only status.json, and claimed no
assertions, trace, or video. This is the genuine observed blocker, not a result
of a fabricated test or video.
