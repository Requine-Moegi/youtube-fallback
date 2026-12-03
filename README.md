# youtube-fallback

A [DroppedNeedle](https://droppedneedle.com) plugin that uses yt-dlp as a last-resort download source. It searches YouTube for tracks and albums when other sources do not have a copy.

Audio is whatever YouTube serves (Opus or AAC, about 130 kbps). Nothing is transcoded. DroppedNeedle's quality list only includes FLAC and MP3, so these files are held in **Downloads › To decide** by default for you to listen to, then Import or Discard.

## Install

DroppedNeedle only installs plugins from **public** GitHub repositories, with `plugin.toml` at the repository root. This repository is public for that reason.

1. In DroppedNeedle, open **Settings › Plugins** (in the System group).
2. Paste this address into **Install from GitHub**:

   `https://github.com/Requine-Moegi/youtube-fallback`

3. Press **Preview**. The card shows the name, version, author, the exact commit, and what the plugin asks to do.
4. Press **I trust it, install**. The plugin arrives disabled.
5. Enable it, review the settings, and press **Save**.

A plain repository URL installs the latest [GitHub release](https://github.com/Requine-Moegi/youtube-fallback/releases), pinned to that release's commit. To pin a specific release, use:

`https://github.com/Requine-Moegi/youtube-fallback/releases/tag/v1.0.1`

yt-dlp is **not** shipped in this repository. If it is already on the server at `/app/plugins/.tools/yt-dlp`, leave the **yt-dlp path** setting empty. Otherwise install yt-dlp yourself and set that path.

## Settings

- **Review mode** — `hold` (default): files land in To decide so you can listen before importing. `pick`: results are offered only when you pick a copy by hand, and a confirmed pick imports straight away.
- **yt-dlp path** — leave empty to use `/app/plugins/.tools/yt-dlp`.

Album playlists are never taken automatically; they only show up when you pick a copy by hand. Each result's title includes the full YouTube watch or playlist URL, so you can copy it and check the upload yourself. DroppedNeedle shows that title as plain text (hover to see the whole line), not as a clickable link.

## Update

When a new release is published, open **Settings › Plugins** and press **Update** on this plugin's card. Settings and plugin data are kept. Nothing updates on its own.

## Layout

```
plugin.toml
plugin.py
README.md
```

This is a single-plugin repository. DroppedNeedle does not install from a multi-plugin monorepo or an index file; each plugin needs its own repository with `plugin.toml` at the root.
