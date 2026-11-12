import { openFilePicker, FileSelectionType } from "@decky/api";
import { ButtonItem, Focusable } from "@decky/ui";
import { useEffect, useState } from "react";

import { Song, api } from "../api";
import { t } from "../i18n";
import { SongRows, songListStyle } from "../ui/SongRow";
import { theme } from "../ui/theme";

const ROOTS_KEY = "qplayer-local-roots";
const MAX_ROOTS = 32;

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
  const [songs, setSongs] = useState<Song[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const [notice, setNotice] = useState("");

  useEffect(() => {
    try { localStorage.setItem(ROOTS_KEY, JSON.stringify(roots)); } catch { /* optional persistence */ }
  }, [roots]);

  async function scan() {
    setBusy(true);
    setError(false);
    try {
      const result = await api.scanLocalLibrary(roots);
      setSongs(result.tracks);
    } catch {
      setSongs([]);
      setError(true);
    } finally {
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
    if (roots.includes(path)) {
      setNotice(t("localFolderExists"));
      return;
    }
    setRoots((current) => [...current, path]);
      setNotice(`${t("localFolderEnabled")}: ${path}`);
    } catch {
      // Closing the native Decky picker is a normal cancel action.
    }
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "0.75rem", minWidth: 0, minHeight: 0, flexGrow: 1 }}>
      <div style={{ color: theme.textDim }}>{t("localPathHint")}</div>
      <ButtonItem layout="below" onClick={() => void addRoot()} disabled={roots.length >= MAX_ROOTS}>
        {t("addFolder")}
      </ButtonItem>
      {notice && <div style={{ color: theme.textDim }}>{notice}</div>}
      <div style={{ display: "flex", flexDirection: "column", gap: "0.25rem", maxHeight: "7rem", overflowY: "auto", flexShrink: 0 }}>
        {roots.map((root) => (
          <Focusable
            key={root}
            onActivate={() => setRoots((current) => current.filter((item) => item !== root))}
            onSecondaryButton={() => setRoots((current) => current.filter((item) => item !== root))}
            onSecondaryActionDescription={t("removeFolder")}
            style={{ display: "flex", alignItems: "center", gap: "0.5rem", padding: "0.35rem 0.55rem", borderRadius: theme.radius, background: "rgba(255,255,255,0.06)", color: theme.text, maxWidth: "100%", overflow: "hidden" }}
          >
            <span style={{ color: "#8fd694", flexShrink: 0 }}>✓ {t("localEnabled")}</span>
            <span style={{ minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{root}</span>
          </Focusable>
        ))}
      </div>
      <ButtonItem layout="below" onClick={() => void scan()} disabled={busy}>
        {busy ? t("loading") : t("scanMusic")}
      </ButtonItem>
      {error && <div style={{ color: "#ff6b6b" }}>{t("localScanError")}</div>}
      <div style={songListStyle}>
        {songs === null ? <div style={{ margin: "auto", color: theme.textDim }}>{t("localScanPrompt")}</div> : songs.length === 0 ? <div style={{ margin: "auto", color: theme.textDim }}>{busy ? t("loading") : t("localEmpty")}</div> : <SongRows songs={songs} queue={songs} />}
      </div>
    </div>
  );
}
