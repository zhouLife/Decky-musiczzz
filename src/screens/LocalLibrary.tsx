import { ButtonItem, Focusable, TextField } from "@decky/ui";
import { useEffect, useState } from "react";

import { Song, api } from "../api";
import { t } from "../i18n";
import { SongRows, songListStyle } from "../ui/SongRow";
import { theme } from "../ui/theme";

const ROOTS_KEY = "qplayer-local-roots";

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
  const [input, setInput] = useState("");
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

  function addRoot() {
    const path = input.trim();
    if (!path) {
      setNotice(t("localEnterPath"));
      return;
    }
    if (roots.includes(path)) {
      setNotice(t("localFolderExists"));
      return;
    }
    setRoots((current) => [...current, path]);
    setInput("");
    setNotice(t("localFolderAdded"));
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "0.75rem", minWidth: 0, minHeight: 0, flexGrow: 1 }}>
      <div style={{ color: theme.textDim }}>{t("localPathHint")}</div>
      <Focusable style={{ flexShrink: 0 }}>
        <TextField
          value={input}
          onChange={(event) => {
            setInput(event.target.value);
            setNotice("");
          }}
          {...({ placeholder: t("localPathPlaceholder") } as object)}
        />
      </Focusable>
      <ButtonItem layout="below" onClick={addRoot}>
        {t("addFolder")}
      </ButtonItem>
      {notice && <div style={{ color: theme.textDim }}>{notice}</div>}
      <div style={{ display: "flex", flexWrap: "wrap", gap: "0.5rem", maxHeight: "5rem", overflowY: "auto", flexShrink: 0 }}>
        {roots.map((root) => (
          <Focusable
            key={root}
            onClick={() => setRoots((current) => current.filter((item) => item !== root))}
            onSecondaryButton={() => setRoots((current) => current.filter((item) => item !== root))}
            onSecondaryActionDescription={t("removeFolder")}
            style={{ padding: "0.2rem 0.55rem", borderRadius: theme.radius, background: "rgba(255,255,255,0.06)", color: theme.text, maxWidth: "100%", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}
          >
            {root}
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
