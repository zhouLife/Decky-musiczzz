import { openFilePicker, FileSelectionType } from "@decky/api";
import { ButtonItem, Focusable, TextField } from "@decky/ui";
import { useEffect, useState } from "react";

import { LocalProgress, Song, api, onLocalLibrary } from "../api";
import { t } from "../i18n";
import { SongRows, songListStyle } from "../ui/SongRow";
import { theme } from "../ui/theme";

const ROOTS_KEY = "qplayer-local-roots";
const MAX_ROOTS = 32;

type ScanMode = "index" | "covers" | "lyrics";

// Decky may unmount this screen when the side panel closes; keep the last
// result at module level so reopening does not lose the list.
let cachedRoots = "";
let cachedTracks: Song[] | null = null;
let scanRevision = 0;

function loadRoots(): string[] {
  try {
    const parsed = JSON.parse(localStorage.getItem(ROOTS_KEY) || "[]");
    return Array.isArray(parsed) ? parsed.filter((item): item is string => typeof item === "string") : [];
  } catch {
    return [];
  }
}

export function LocalLibrary() {
  const [roots, setRoots] = useState(loadRoots);
  const rootKey = JSON.stringify(roots);
  const [songs, setSongs] = useState<Song[] | null>(() => (cachedRoots === rootKey ? cachedTracks : null));
  const [busy, setBusy] = useState(false);
  const [busyAction, setBusyAction] = useState<ScanMode | null>(null);
  const [progress, setProgress] = useState<LocalProgress | null>(null);
  const [error, setError] = useState(false);
  const [notice, setNotice] = useState("");
  const [pathInput, setPathInput] = useState("");

  useEffect(() => {
    try { localStorage.setItem(ROOTS_KEY, JSON.stringify(roots)); } catch { /* optional persistence */ }
  }, [roots]);

  // Backend progress events (covers/lyrics fetching is slow and used to
  // look like a hang; now every track reports done/total/found).
  useEffect(() => {
    return onLocalLibrary((event) => {
      if (event.type === "progress") setProgress(event.data);
    });
  }, []);

  async function scan(scanRoots: string[] = roots, mode: ScanMode = "index") {
    const revision = ++scanRevision;
    setBusy(true);
    setBusyAction(mode);
    setProgress(null);
    setError(false);
    try {
      const result = await api.scanLocalLibrary(scanRoots, mode);
      if (revision !== scanRevision) return;
      const prior = cachedRoots === JSON.stringify(scanRoots) ? cachedTracks : songs;
      const priorById = new Map((prior || []).map((song) => [song.mid, song]));
      const tracks = result.tracks.map((song) => {
        const old = priorById.get(song.mid);
        if (!old) return song;
        return {
          ...song,
          cover: mode === "covers" ? song.cover : old.cover || song.cover,
          lyrics: mode === "lyrics" ? song.lyrics : old.lyrics || song.lyrics,
          cover_source: mode === "covers" ? song.cover_source : old.cover_source || song.cover_source,
          lyrics_source: mode === "lyrics" ? song.lyrics_source : old.lyrics_source || song.lyrics_source,
        };
      });
      cachedRoots = JSON.stringify(scanRoots);
      cachedTracks = tracks;
      setSongs(tracks);
      if (mode === "covers")
        setNotice(`${t("coversFound")}: ${tracks.filter((song) => !!song.cover).length}/${tracks.length}`);
      if (mode === "lyrics")
        setNotice(`${t("lyricsFound")}: ${tracks.filter((song) => !!song.lyrics?.lines.length).length}/${tracks.length}`);
    } catch {
      if (revision !== scanRevision) return;
      if (mode === "index") setSongs([]);
      setError(true);
    } finally {
      if (revision === scanRevision) {
        setBusy(false);
        setBusyAction(null);
        setProgress(null);
      }
    }
  }

  // Reconstruct the list from persisted roots when the screen reopens.
  useEffect(() => {
    if (cachedRoots !== rootKey && roots.length) void scan(roots);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function removeRoot(root: string) {
    const next = roots.filter((item) => item !== root);
    setRoots(next);
    if (next.length) {
      void scan(next);
    } else {
      ++scanRevision;
      cachedRoots = JSON.stringify([]);
      cachedTracks = [];
      setSongs([]);
      setBusy(false);
    }
  }

  function addPath(rawPath: string) {
    const path = rawPath.trim();
    if (!path) return;
    if (roots.length >= MAX_ROOTS) {
      setNotice(t("localFolderLimit"));
      return;
    }
    if (roots.includes(path)) {
      setNotice(t("localFolderExists"));
      return;
    }
    const next = [...roots, path];
    setRoots(next);
    setNotice(`${t("localFolderEnabled")}: ${path}`);
    void scan(next);
  }

  async function addRoot() {
    if (roots.length >= MAX_ROOTS) {
      setNotice(t("localFolderLimit"));
      return;
    }
    try {
      const selected = await openFilePicker(
        FileSelectionType.FOLDER,
        roots[roots.length - 1] || "/home/deck",
        false,
        true,
      );
      const path = selected.realpath || selected.path;
      if (path) addPath(path);
    } catch {
      // Closing the native Decky picker is a normal cancel action.
    }
  }

  const progressPct = progress && progress.total > 0 ? Math.round((progress.done / progress.total) * 100) : 0;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "0.75rem", minWidth: 0, minHeight: 0, flexGrow: 1 }}>
      <div style={{ color: theme.textDim }}>{t("localPathHint")}</div>
      <div style={{ display: "flex", gap: "0.5rem", alignItems: "stretch" }}>
        <Focusable style={{ flex: 1, minWidth: 0 }}>
          <TextField
            value={pathInput}
            onChange={(e) => setPathInput(e.target.value)}
            {...({ placeholder: t("localPathPlaceholder") } as object)}
          />
        </Focusable>
        <ButtonItem layout="inline" onClick={() => { addPath(pathInput); setPathInput(""); }} disabled={busy || !pathInput.trim()}>
          {t("addPath")}
        </ButtonItem>
      </div>
      <ButtonItem layout="below" onClick={() => void addRoot()} disabled={busy || roots.length >= MAX_ROOTS}>
        {t("addFolder")}
      </ButtonItem>
      {notice && <div style={{ color: theme.textDim }}>{notice}</div>}
      <div style={{ display: "flex", flexDirection: "column", gap: "0.25rem", maxHeight: "7rem", overflowY: "auto", flexShrink: 0 }}>
        {roots.map((root) => (
          <div
            key={root}
            style={{ display: "flex", alignItems: "center", gap: "0.5rem", padding: "0.35rem 0.55rem", borderRadius: theme.radius, background: "rgba(255,255,255,0.06)", color: theme.text, maxWidth: "100%", overflow: "hidden" }}
          >
            <span style={{ color: "#8fd694", flexShrink: 0 }}>✓ {t("localEnabled")}</span>
            <span style={{ flex: 1, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{root}</span>
            <Focusable
              onActivate={() => removeRoot(root)}
              onSecondaryButton={() => removeRoot(root)}
              onSecondaryActionDescription={t("removeFolder")}
              style={{ flexShrink: 0, padding: "0.2rem 0.55rem", borderRadius: theme.radius, background: "rgba(255,107,107,0.16)", color: "#ff9b9b" }}
            >
              ✕ {t("removeFolder")}
            </Focusable>
          </div>
        ))}
      </div>
      <ButtonItem layout="below" onClick={() => void scan()} disabled={busy || !roots.length}>
        {busy && busyAction === "index" ? t("loading") : t("scanMusic")}
      </ButtonItem>
      <div style={{ display: "flex", gap: "0.5rem" }}>
        <div style={{ flex: 1 }}>
          <ButtonItem layout="below" onClick={() => void scan(roots, "covers")} disabled={busy || !roots.length}>
            {t("fetchCovers")}
          </ButtonItem>
        </div>
        <div style={{ flex: 1 }}>
          <ButtonItem layout="below" onClick={() => void scan(roots, "lyrics")} disabled={busy || !roots.length}>
            {t("fetchLyrics")}
          </ButtonItem>
        </div>
      </div>
      {busy && (
        <div style={{ display: "flex", flexDirection: "column", gap: "0.3rem" }}>
          <div style={{ color: theme.textDim, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
            {progress
              ? `${progress.phase === "scan" ? t("progressScan") : t("progressFetch")} ${progress.done}/${progress.total} · ${t("progressFound")} ${progress.found}${progress.current ? ` · ${progress.current}` : ""}`
              : t("loading")}
          </div>
          <div style={{ height: "0.4rem", borderRadius: theme.radius, background: "rgba(255,255,255,0.12)", overflow: "hidden" }}>
            <div style={{ height: "100%", width: `${progressPct}%`, background: "#8fd694", transition: "width 0.25s" }} />
          </div>
        </div>
      )}
      {error && <div style={{ color: "#ff6b6b" }}>{t("localScanError")}</div>}
      <div style={songListStyle}>
        {songs === null ? <div style={{ margin: "auto", color: theme.textDim }}>{t("localScanPrompt")}</div> : songs.length === 0 ? <div style={{ margin: "auto", color: theme.textDim }}>{busy ? t("loading") : t("localEmpty")}</div> : <SongRows songs={songs} queue={songs} />}
      </div>
    </div>
  );
}
