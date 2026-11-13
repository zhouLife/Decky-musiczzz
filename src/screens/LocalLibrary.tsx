import { openFilePicker, FileSelectionType } from "@decky/api";
import { ButtonItem, Focusable, TextField } from "@decky/ui";
import { useEffect, useState } from "react";

import { LocalLibraryProgress, Song, api, onLocalLibraryProgress } from "../api";
import { t } from "../i18n";
import { SongRows, songListStyle, SONG_ROW_GAP, SONG_ROW_HEIGHT } from "../ui/SongRow";
import { WindowedList } from "../ui/Windowed";
import { theme } from "../ui/theme";

const ROOTS_KEY = "qplayer-local-roots";
const MAX_ROOTS = 32;
let cachedRoots = "";
let cachedTracks: Song[] | null = null;
let scanRevision = 0;
let activeProgress: LocalLibraryProgress | null = null;
const progressListeners = new Set<(value: LocalLibraryProgress | null) => void>();
onLocalLibraryProgress((value) => {
  activeProgress = value.phase === "done" ? null : value;
  progressListeners.forEach((listener) => listener(activeProgress));
});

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
  const [songs, setSongs] = useState<Song[] | null>(() => cachedRoots === rootKey ? cachedTracks : null);
  const [busy, setBusy] = useState(!!activeProgress);
  const [progress, setProgress] = useState<LocalLibraryProgress | null>(activeProgress);
  const busyAction = progress && progress.phase !== "done" ? progress.mode : null;
  const [error, setError] = useState(false);
  const [notice, setNotice] = useState("");
  const [manualPath, setManualPath] = useState("");
  const [removeCandidate, setRemoveCandidate] = useState<string | null>(null);

  useEffect(() => {
    try { localStorage.setItem(ROOTS_KEY, JSON.stringify(roots)); } catch { /* optional persistence */ }
  }, [roots]);

  useEffect(() => {
    const listener = (next: LocalLibraryProgress | null) => {
      setProgress(next);
      setBusy(!!next);
    };
    progressListeners.add(listener);
    return () => { progressListeners.delete(listener); };
  }, []);

  async function scan(scanRoots = roots, mode: "index" | "covers" | "lyrics" = "index") {
    const revision = ++scanRevision;
    setBusy(true);
    // 初始帧先按当前列表的已有覆盖计数，避免一上来就显示“已匹配 0”的误导数字
    const existing = cachedRoots === JSON.stringify(scanRoots) ? cachedTracks : songs;
    const matched0 = !existing ? 0 : mode === "covers"
      ? existing.filter((song) => !!song.cover).length
      : mode === "lyrics"
        ? existing.filter((song) => !!song.lyrics?.lines.length).length
        : existing.filter((song) => !!song.cover || !!song.lyrics?.lines.length).length;
    const initialProgress: LocalLibraryProgress = { mode, phase: "scan", completed: 0, total: existing?.length ?? 0, matched: matched0 };
    setProgress(initialProgress);
    activeProgress = initialProgress;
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
        };
      });
      cachedRoots = JSON.stringify(scanRoots);
      cachedTracks = tracks;
      setSongs(tracks);
      if (mode === "covers") setNotice(`${t("coversFound")}: ${tracks.filter((song) => !!song.cover).length}`);
      if (mode === "lyrics") setNotice(`${t("lyricsFound")}: ${tracks.filter((song) => !!song.lyrics?.lines.length).length}`);
    } catch {
      if (revision !== scanRevision) return;
      if (mode === "index") setSongs([]);
      setError(true);
    } finally {
      if (revision === scanRevision) { setBusy(false); setProgress(null); activeProgress = null; }
    }
  }

  // Decky may unmount this screen when its side panel closes; reconstruct the list
  // from the persisted roots each time the screen is opened again.
  useEffect(() => {
    if (!activeProgress && cachedRoots !== rootKey && roots.length) void scan(roots);
  }, []);

  function removeRoot(root: string) {
    setRemoveCandidate(null);
    const next = roots.filter((item) => item !== root);
    setRoots(next);
    if (next.length) void scan(next);
    else {
      ++scanRevision;
      cachedRoots = JSON.stringify([]);
      cachedTracks = [];
      setSongs([]);
      setBusy(false);
    }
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
      if (!path) return;
      addPath(path);
    } catch {
      // Closing the native Decky picker is a normal cancel action.
    }
  }

  function addPath(value: string) {
    const path = value.trim();
    if (!path) return;
    if (roots.length >= MAX_ROOTS) { setNotice(t("localFolderLimit")); return; }
    if (roots.includes(path)) { setNotice(t("localFolderExists")); return; }
    const nextRoots = [...roots, path];
    setRoots(nextRoots);
    setManualPath("");
    setNotice(`${t("localFolderEnabled")}: ${path}`);
    void scan(nextRoots);
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "0.75rem", minWidth: 0, minHeight: 0, flexGrow: 1 }}>
      <div style={{ color: theme.textDim }}>{t("localPathHint")}</div>
      <div style={{ display: "flex", alignItems: "center", gap: "0.5rem" }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <TextField value={manualPath} onChange={(e) => setManualPath(e.target.value)} {...({ placeholder: t("localPathPlaceholder") } as object)} />
        </div>
        <ButtonItem layout="below" onClick={() => addPath(manualPath)} disabled={!manualPath.trim() || roots.length >= MAX_ROOTS}>{t("addPath")}</ButtonItem>
      </div>
      <ButtonItem layout="below" onClick={() => void addRoot()} disabled={roots.length >= MAX_ROOTS}>
        {t("addFolder")}
      </ButtonItem>
      {notice && <div style={{ color: theme.textDim }}>{notice}</div>}
      <div style={{ display: "flex", flexDirection: "column", gap: "0.25rem", maxHeight: "7rem", overflowY: "auto", flexShrink: 0 }}>
        {roots.map((root) => (
          <div key={root} style={{ display: "flex", alignItems: "center", gap: "0.5rem", padding: "0.35rem 0.55rem", borderRadius: theme.radius, background: "rgba(255,255,255,0.06)", color: theme.text, maxWidth: "100%", overflow: "hidden" }}>
            <span style={{ color: "#8fd694", flexShrink: 0 }}>✓ {t("localEnabled")}</span>
            <span style={{ minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{root}</span>
            <Focusable onActivate={() => setRemoveCandidate(root)} style={{ flexShrink: 0, color: "#ffb4b4", padding: "0.3rem 0.6rem", border: "1px solid rgba(255,138,138,0.5)", borderRadius: 5, background: "rgba(255,80,80,0.14)", boxShadow: "0 1px 3px rgba(0,0,0,0.35)" }}>{t("removeFolder")}</Focusable>
          </div>
        ))}
      </div>
      {removeCandidate && <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", flexWrap: "wrap", padding: "0.5rem", border: "1px solid #8f4141", borderRadius: 5, background: "rgba(110,35,35,0.25)" }}>
        <span style={{ flex: 1, minWidth: "10rem", color: theme.text }}>{t("removeFolderConfirm")}</span>
        <Focusable onActivate={() => removeRoot(removeCandidate)} style={{ padding: "0.35rem 0.65rem", color: "white", background: "#9e3434", border: "1px solid #c65b5b", borderRadius: 5 }}>{t("confirmRemove")}</Focusable>
        <Focusable onActivate={() => setRemoveCandidate(null)} style={{ padding: "0.35rem 0.65rem", color: theme.text, background: "#292b31", border: "1px solid #555760", borderRadius: 5 }}>{t("cancel")}</Focusable>
      </div>}
      <div style={{ display: "flex", gap: "0.45rem", width: "100%" }}>
        {(["index", "covers", "lyrics"] as const).map((mode) => <Focusable key={mode} onActivate={() => { if (!busy) void scan(roots, mode); }} style={{ flex: 1, minWidth: 0, textAlign: "center", padding: "0.5rem 0.25rem", color: theme.text, background: "#202126", border: "1px solid #3b3c42", borderRadius: 5, opacity: busy ? 0.6 : 1 }}>
      {busy && busyAction === mode ? t("loading") : t(mode === "index" ? "scanMusic" : mode === "covers" ? "fetchCovers" : "fetchLyrics")}
        </Focusable>)}
      </div>
      {busy && progress && (() => {
        const pct = progress.total ? Math.round((Math.min(progress.completed, progress.total) / progress.total) * 100) : 0;
        return (
          <div style={{ display: "flex", flexDirection: "column", gap: "0.3rem" }}>
            <div style={{ color: theme.textDim, fontSize: "0.82em" }}>
              {progress.mode === "index"
                ? <>{t("scanMusic")} · {t("scanningLocal")}{progress.total ? ` · ${Math.min(progress.completed, progress.total)}/${progress.total}` : ""}</>
                : <>{t(progress.mode === "covers" ? "fetchCovers" : "fetchLyrics")} · {t("metadataProgress").replace("{phase}", progress.phase === "international" ? t("metadataInternational") : progress.phase === "scan" ? t("metadataLocal") : progress.phase === "ncm" ? t("metadataNcm") : progress.phase === "qq" ? t("metadataQq") : progress.phase)}
                  {progress.total ? ` · ${Math.min(progress.completed, progress.total)}/${progress.total} · ${pct}%` : ""} · {t("metadataMatched").replace("{count}", String(progress.matched))}
                  {progress.current ? ` · ${progress.current}` : ""}</>}
            </div>
            <div style={{ height: "0.45rem", borderRadius: 3, background: "rgba(255,255,255,0.12)", overflow: "hidden" }}>
              <div style={{ height: "100%", width: `${pct}%`, background: "#8fd694", borderRadius: 3, transition: "width 0.25s ease" }} />
            </div>
          </div>
        );
      })()}
      <div style={{ color: theme.textDim, fontSize: "0.78em", lineHeight: 1.35 }}>{t("metadataSourcesHint")}</div>
      {error && <div style={{ color: "#ff6b6b" }}>{t("localScanError")}</div>}
      <div style={songListStyle}>
        {songs === null ? <div style={{ margin: "auto", color: theme.textDim }}>{t("localScanPrompt")}</div> : songs.length === 0 ? <div style={{ margin: "auto", color: theme.textDim }}>{busy ? t("loading") : t("localEmpty")}</div> : <WindowedList items={songs} itemHeight={SONG_ROW_HEIGHT} gap={SONG_ROW_GAP} style={songListStyle} renderItem={(song, index) => <SongRows songs={[song]} queue={songs} startIndex={index} />} />}
      </div>
    </div>
  );
}
