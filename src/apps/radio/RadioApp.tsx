// Radio Browser app:热门电台(空关键词搜索 = 投票榜)+ 共享搜索/本地/正在播放。
// 电台在后端建模为 duration=0 的普通歌曲,列表/队列/播放链路全部复用。

import { api } from "../../api";
import { SongListView } from "../../ui/assetViews";
import { GenericApp } from "../generic/GenericApp";

const RADIO_BLUE = "#4aa3ff"; // 品牌色:仅 Logo/徽章点缀

function TopStations() {
  return <SongListView fetch={(offset) => api.searchSongs("", offset)} />;
}

export function RadioApp() {
  return (
    <GenericApp
      nameKey="radiobrowser"
      accent={RADIO_BLUE}
      home={<TopStations />}
      homeTitleKey="topStations"
    />
  );
}
