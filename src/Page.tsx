import { useEffect, useState, useSyncExternalStore } from "react";

import { Provider, api } from "./api";
import { ErrorBanner } from "./ErrorBanner";
import { NCMApp } from "./apps/ncm/NCMApp";
import { QQApp } from "./apps/qq/QQApp";
import { RadioApp } from "./apps/radio/RadioApp";
import { getLanguage, subscribeLanguage, t } from "./i18n";
import { usePlayer } from "./player/usePlayer";
import { onProviderChanged } from "./providerChange";
import { LocalLibrary } from "./screens/LocalLibrary";
import { NowPlaying } from "./screens/NowPlaying";
import { AppShell } from "./ui/AppShell";
import { theme } from "./ui/theme";

// 注入的大屏路由;QAM / index / steamMenu 都从这里引,避免与入口文件循环依赖
export const ROUTE = "/music";
let cachedProvider: Provider | undefined;

// 大屏 shell:全屏框架 + 读当前 provider 挂对应 app。QQ/NCM 是两套产品,各自的
// 页面/导航(首行 Logo+Tabs+状态徽章,见 ui/AppShell)在 apps/qq、apps/ncm。
// 无底部常驻播放条(见 docs/design/ui-rules.md「去常驻播放条」):软键盘压缩视口时不会有底栏被顶起;
// 播放控制 = Tab 徽章展示 + Start 盲操 + 正在播放页完整控制。

// 未选择/未登录任何音源时的兜底界面:只给本地音乐 + 正在播放,
// 保证离线曲库随时可进可用,而不是面对一个空白的选择提示。
export function LocalApp() {
  useSyncExternalStore(subscribeLanguage, getLanguage);
  const { current } = usePlayer();
  return (
    <AppShell
      name={t("localMusic")}
      accent="#8fd694"
      tabs={[
        { id: "local", title: t("localMusic"), content: <LocalLibrary /> },
        {
          id: "nowplaying",
          title: t("nowPlaying"),
          content: <NowPlaying />,
          focusTabFallback: !current,
        },
      ]}
    />
  );
}

export function Page() {
  const [provider, setProvider] = useState<Provider | undefined>(cachedProvider); // module cache avoids a blank loading flash on route reopen

  useEffect(() => {
    let changed = false; // QAM 已经广播过新音源时,迟到的初始读取不能把它覆盖回旧值
    const off = onProviderChanged((p) => {
      changed = true;
      cachedProvider = p;
      setProvider(p);
    });
    api
      .getProvider()
      .then((st) => {
        if (changed) return;
        cachedProvider = st.provider;
        setProvider(st.provider);
      })
      .catch(() => {
        if (changed) return;
        cachedProvider = null;
        setProvider(null);
      });
    return off;
  }, []);

  return (
    // 全屏路由:上/下留安全边距避开 SteamOS 顶部 chrome 与系统底部图例条
    <div
      style={{
        height: "100%",
        boxSizing: "border-box",
        padding: "48px 2rem 44px",
        background: theme.bg,
        color: theme.text,
        display: "flex",
        flexDirection: "column",
        overflow: "hidden",
      }}
    >
      <ErrorBanner scope="page" />
      <div style={{ flexGrow: 1, minHeight: 0, display: "flex" }}>
        {provider === undefined ? (
          <div style={{ margin: "auto", color: theme.textDim }}>{t("loading")}</div>
        ) : provider === "qq" ? (
          <QQApp />
        ) : provider === "ncm" ? (
          <NCMApp />
        ) : provider === "radiobrowser" ? (
          <RadioApp />
        ) : (
          <LocalApp />
        )}
      </div>
    </div>
  );
}
