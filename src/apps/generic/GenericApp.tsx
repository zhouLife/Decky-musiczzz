// 通用音源 app 壳:能力驱动的页签组合(首页?/搜索/本地音乐/正在播放),
// 供结构规整的开放音源共用(Radio Browser 首个接入,后续 Audius/Archive 复用),
// 不必每个音源各写一套壳。需要专属首页/我的页的音源(QQ/NCM)仍用各自的壳。

import { ReactNode, useSyncExternalStore } from "react";

import { getLanguage, subscribeLanguage, t } from "../../i18n";
import { usePlayer } from "../../player/usePlayer";
import { LocalLibrary } from "../../screens/LocalLibrary";
import { NowPlaying } from "../../screens/NowPlaying";
import { Search } from "../../screens/Search";
import { AppShell } from "../../ui/AppShell";

export type GenericAppProps = {
  nameKey: string; // i18n 中的音源名 key(如 "radiobrowser")
  accent: string; // 品牌色:仅 Logo/徽章点缀
  home?: ReactNode; // 首页内容;缺省则不显示首页页签
  homeTitleKey?: string; // 首页页签标题 i18n key
};

export function GenericApp({ nameKey, accent, home, homeTitleKey }: GenericAppProps) {
  useSyncExternalStore(subscribeLanguage, getLanguage);
  const { current } = usePlayer();
  return (
    <AppShell
      name={t(nameKey)}
      accent={accent}
      tabs={[
        ...(home
          ? [{ id: "home", title: t(homeTitleKey ?? "topStations"), content: home }]
          : []),
        { id: "search", title: t("search"), content: <Search /> },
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
