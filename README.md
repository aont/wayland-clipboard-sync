# Wayland Clipboard Sync Between Two Sessions

This script synchronizes the clipboard between two Wayland sessions running on the same machine.

It uses `wl-clipboard` (`wl-copy` and `wl-paste`) and listens for clipboard changes on both sessions. When a change is detected on one side, the content is copied to the other side.

## Loop Prevention

The implementation prevents synchronization loops using two mechanisms:

### 1. Write-in-progress suppression

When:

```
Session A clipboard changes
    ↓
Watcher on A triggers
    ↓
Content is written to Session B
```

the watcher event generated on Session B by that write operation is temporarily ignored.

This satisfies the requirement:

> if one side is triggered by a watch event, any watch event on the other side should be ignored until the write operation completes.

### 2. Content-based echo suppression

Some compositors generate delayed clipboard notifications after `wl-copy` completes.

To avoid endless A→B→A propagation, the script stores a SHA-256 digest of recently synchronized clipboard contents. If the opposite side reports the same content within a configurable time window, the event is discarded.

## Requirements

Install `wl-clipboard`:

### Debian / Ubuntu

```bash
sudo apt install wl-clipboard
```

### Fedora

```bash
sudo dnf install wl-clipboard
```

### Arch Linux

```bash
sudo pacman -S wl-clipboard
```

## Discover Your Wayland Sessions

In each Wayland session:

```bash
echo "$XDG_RUNTIME_DIR"
echo "$WAYLAND_DISPLAY"
```

Example:

```
Session A: wayland-0
Session B: wayland-1
```

## Basic Usage

```bash
python3 wayland_clip_sync.py \
    --a wayland-0 \
    --b wayland-1
```

## Text-Only Synchronization

```bash
python3 wayland_clip_sync.py \
    --a wayland-0 \
    --b wayland-1 \
    --watch-type text
```

## Synchronize Primary Selection

```bash
python3 wayland_clip_sync.py \
    --a wayland-0 \
    --b wayland-1 \
    --primary
```

## Explicit Runtime Directories

If both sessions use different `XDG_RUNTIME_DIR` values:

```bash
python3 wayland_clip_sync.py \
    --a wayland-0 \
    --a-runtime-dir /run/user/1000 \
    --b wayland-1 \
    --b-runtime-dir /run/user/1000
```

## MIME Type Handling

The script chooses a single MIME type to synchronize according to a priority list.

Default priority:

```text
text/plain;charset=utf-8
text/plain
text/html
text/uri-list
image/png
image/jpeg
image/webp
text
image
any
```

Custom priority:

```bash
python3 wayland_clip_sync.py \
    --a wayland-0 \
    --b wayland-1 \
    --prefer-type text/plain,text/html,image/png,any
```

## Sensitive Clipboard Data

By default, clipboard entries marked with:

```text
CLIPBOARD_STATE=sensitive
```

are not synchronized.

This is intended for passwords, secrets, private keys, and similar sensitive content.

To include them:

```bash
python3 wayland_clip_sync.py \
    --a wayland-0 \
    --b wayland-1 \
    --include-sensitive
```

## Important Options

```bash
python3 wayland_clip_sync.py --help
```

Commonly used options:

```text
--a, --b                 Wayland displays to synchronize
--a-runtime-dir          XDG_RUNTIME_DIR for session A
--b-runtime-dir          XDG_RUNTIME_DIR for session B

--primary                Synchronize primary selection
--watch-type text        Watch text clipboard only
--watch-type auto        Automatic type detection (default)

--prefer-type ...        MIME type priority list

--max-bytes 50M          Maximum clipboard payload size
--suppress-ttl 10        Echo suppression window (seconds)

--include-sensitive      Synchronize sensitive clipboard entries
```

## Recommended First Test

```bash
python3 wayland_clip_sync.py \
    --a wayland-0 \
    --b wayland-1 \
    --watch-type text
```

Then copy text in either Wayland session and verify that it immediately appears in the other session.
