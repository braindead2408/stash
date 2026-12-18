# Stash — Omarchy Plugin

Throw any link, photo, text snippet, or file onto your **left/right screen edges or top-left / top-right corners** — an animated anime chibi character pops out, eats it, and saves it into a local **Obsidian + Notion-style vault** (`~/Stash`).

![Stash Edge Drop Preview](preview.png)

## Features
- **Edge & Top-Corner Drop Zones (`stash_daemon.py` + `stash_critter.py`):** Invisible `gtk4-layer-shell` edge strips with zero borders. Dragging anything onto the edge triggers the anime character (`Feed me~`), and dropping plays the chomp & sparkle animation.
- **Native Desktop GUI (`stash_app.py`):** Standalone GTK4 app (not a browser window) with:
  - **Gallery View** (cards with image & OpenGraph previews)
  - **Nodes Graph** (Obsidian-style interactive node-link canvas)
  - **List View** & **Markdown Note Inspector** (tags, pins, search, live sync)
- **Auto Screenshot Sync:** Automatically imports system screenshots from `~/Pictures/Screenshots/` into `~/Stash/screenshots/` without duplicates.
- **Swipe-to-Edge Capture (`stash_swipe.py`):** Drag anywhere to capture a region, active window (horizontal edge swipe), or full screen (corner swipe).
- **Omarchy Bar Widget + Service (`Panel.qml`, `Service.qml`):** Adds a Stash button to `omarchy-bar` and starts the background daemon automatically when enabled.

## Install on Omarchy

```bash
omarchy plugin add https://github.com/braindead2408/stash --enable
```

## Uninstall

```bash
omarchy plugin remove io.github.braindead2408.stash
```

## Usage
- **Bar Widget:** Left-click to open the Stash GUI; right-click to start a swipe screenshot.
- **Screen Edges / Top Corners:** Drag any link, photo, or file from your browser or file manager onto the edge or top corner.
- **CLI:** `stash open`, `stash swipe`, `stash daemon`.
- **Hyprland optional bindings:** See `hyprland-stash.conf`.
