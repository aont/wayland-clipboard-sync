# wayland-clipboard-sync

`wayland-clipboard-sync` synchronizes plain-text clipboard contents between two
Wayland sessions on the same PC. It is implemented in Python and delegates
clipboard access to [`wl-clipboard`](https://github.com/bugaevc/wl-clipboard)
(`wl-paste` and `wl-copy`).

## Requirements

- Python 3.10 or newer
- `wl-clipboard` installed and available on `PATH`
- Access to both Wayland session sockets (usually by setting `WAYLAND_DISPLAY`
  and, if needed, `XDG_RUNTIME_DIR` for each side)

## Usage

Install the package or run the module from a checkout:

```sh
python -m wayland_clipboard_sync \
  --left-display wayland-0 \
  --right-display wayland-1
```

If one of the sessions uses a different runtime directory, provide it explicitly:

```sh
wayland-clipboard-sync \
  --left-display wayland-0 \
  --left-runtime-dir /run/user/1000 \
  --right-display wayland-1 \
  --right-runtime-dir /run/user/1000
```

When a side changes, the tool writes the received plain text to the peer
clipboard. As a loop-prevention measure, watch events from the peer side are
ignored while that peer clipboard write is still in progress. No content hashing
or other loop-prevention mechanism is currently applied.

## Notes

- Only `text/plain` clipboard contents are synchronized.
- The tool synchronizes the regular clipboard selection. Primary-selection
  synchronization is not implemented.
- `wl-copy` normally remains responsible for serving copied clipboard data after
  the write command returns; this behavior is provided by `wl-clipboard`.
