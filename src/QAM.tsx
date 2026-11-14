import { ButtonItem, DropdownItem, Focusable, Navigation, PanelSection, PanelSectionRow } from "@decky/ui";
import { toaster } from "@decky/api";
import { useEffect, useState, useSyncExternalStore } from "react";

import {
  Account,
  LoginStatus,
  LoginType,
  Provider,
  QUALITIES,
  Quality,
  api,
  errorText,
  onLogin,
  onProvider,
  vipText,
} from "./api";
import { ROUTE } from "./Page";
import { ErrorBanner } from "./ErrorBanner";
import { Footer } from "./Footer";
import { guard, reportError } from "./errors";
import { LANGUAGES, Lang, getLanguage, getLanguagePreference, setLanguage, subscribeLanguage, t } from "./i18n";
import { announceProvider } from "./providerChange";
import { setProviderSelected } from "./steamMenu";
import { theme } from "./ui/theme";

// QAM 单面板状态机:loading 初始拉取 → pick 选源 → (qq)qqmethod 选登录方式 → qr 扫码 → account 已登录。
type View = "loading" | "pick" | "sources" | "sourceSettings" | "qqmethod" | "qr" | "account";
type SourceId = "qq" | "ncm" | "radiobrowser" | "kugou" | "spotify" | "apple" | "youtube" | "deezer" | "soundcloud";
const SOURCES: { id: SourceId; label: string; ready: boolean }[] = [
  { id: "qq", label: "QQ音乐", ready: true }, { id: "ncm", label: "网易云音乐", ready: true },
  { id: "radiobrowser", label: "Radio Browser", ready: true },
  { id: "kugou", label: "酷狗音乐", ready: false }, { id: "spotify", label: "Spotify", ready: false },
  { id: "apple", label: "Apple Music", ready: false }, { id: "youtube", label: "YouTube Music", ready: false },
  { id: "deezer", label: "Deezer", ready: false }, { id: "soundcloud", label: "SoundCloud", ready: false },
];
// 齿轮页可显示实时账号状态的音源(与后端 ACCOUNT_STATUS_PROVIDERS 对应)
const STATUS_SOURCES: SourceId[] = ["qq", "ncm", "radiobrowser"];

// 终态(回登录入口):超时 / 拒绝 / 失败。done 单独处理(转账号页)。
const TERMINAL: LoginStatus[] = [LoginStatus.Timeout, LoginStatus.Refuse, LoginStatus.Error];

// 模块级会话态:Decky 会周期性重挂 QAM 面板,组件内 useState 每次重挂就复位。
const S = {
  view: "loading" as View, // 首次拉完 provider(+账号)前显示加载中,不闪"选源"

  provider: null as Provider,
  account: null as Account | null,
  qr: null as string | null,
  status: "",
  primed: false,
  cacheSize: null as number | null,
  quality: null as Quality | null,
};

function loginStatusText(status: string): string {
  return t(("login" + status.charAt(0).toUpperCase() + status.slice(1)) as any) || status;
}

function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

export function QAM() {
  useSyncExternalStore(subscribeLanguage, getLanguage);
  const [view, sv] = useState<View>(S.view);
  const [provider, sp] = useState<Provider>(S.provider);
  const [qr, sq] = useState<string | null>(S.qr);
  const [status, ss] = useState(S.status);
  const [account, sa] = useState<Account | null>(S.account);
  const [settingsSource, setSettingsSource] = useState<SourceId>("spotify");
  const [sourceAccount, setSourceAccount] = useState<Account | null>(null);

  // 写穿 setter:写模块态 + 触发重渲染,重挂后 useState 从模块态 seed
  const setView = (v: View) => ((S.view = v), sv(v));
  const setProvider = (p: Provider) => ((S.provider = p), sp(p));
  const setQr = (q: string | null) => ((S.qr = q), sq(q));
  const setStatus = (s: string) => ((S.status = s), ss(s));
  const setAccount = (a: Account | null) => ((S.account = a), sa(a));
  const [cacheSize, ssz] = useState<number | null>(S.cacheSize);
  const setCacheSize = (n: number | null) => ((S.cacheSize = n), ssz(n));
  const [quality, sqa] = useState<Quality | null>(S.quality);
  const setQuality = (q: Quality | null) => ((S.quality = q), sqa(q));
  const [confirmData, setConfirmData] = useState(false);

  // 齿轮设置页:可查状态的平台打开时拉取该平台真实账号状态
  const openSourceSettings = async (id: SourceId) => {
    setSettingsSource(id);
    setSourceAccount(null);
    setView("sourceSettings");
    if (STATUS_SOURCES.includes(id)) {
      try {
        const acc = await api.getAccountFor(id as "qq" | "ncm" | "radiobrowser");
        // 无账号音源不依赖进程应答:查不到也按“就绪”展示,避免误报未登录
        setSourceAccount(acc?.nickname || id !== "radiobrowser" ? acc : { nickname: "Radio Browser", avatar: "", vip: "" });
      } catch {
        setSourceAccount(id === "radiobrowser" ? { nickname: "Radio Browser", avatar: "", vip: "" } : null);
      }
    }
  };

  const showAccount = async () => {
    try {
      setAccount(await api.getAccount());
    } catch (e) {
      console.error("[decky-music] get_account failed", e);
      setAccount(null);
    }
    setView("account");
  };

  // 登录事件:qrcode 显示二维码;scanned 后二维码消失只留状态;done 转账号;终态失败回登录入口
  useEffect(() => {
    return onLogin((msg) => {
      if (S.view !== "qr") return; // 不在登录页 → 忽略残留循环的事件(取消后旧循环仍会 emit)
      setStatus(msg.type);
      if (msg.type === LoginStatus.Qr) setQr(`data:${msg.data.mimetype};base64,${msg.data.qr}`);
      else if (msg.type === LoginStatus.Done) {
        setQr(null);
        showAccount();
      } else if (TERMINAL.includes(msg.type)) {
        setQr(null);
        // error 带具体 code(设备超限/封禁/频率)→ 弹 ErrorBanner 说明真实原因,不然回选择页很懵
        if (msg.type === LoginStatus.Error) reportError(errorText(msg.data.code), "qam");
        setView(provider === "qq" ? "qqmethod" : "pick");
      } else if (msg.type === LoginStatus.Scanned) {
        setQr(null); // scanned:已扫码,二维码消失
      }
    });
  }, [provider]);

  // provider 进程级错误(如启动超时):报错并从加载态兜回选源,不然会永远卡"加载中"
  useEffect(() => {
    return onProvider((e) => {
      reportError(errorText(e.data.code), "qam");
      if (S.view === "loading" || S.view === "qr") setView("pick");
    });
  }, []);

  // 挂载:自动探测只做一次(primed);重挂时从模块态恢复,不再重复拉 API、不闪回选源
  useEffect(() => {
    if (S.primed) return;
    S.primed = true;
    api
      .getProvider()
      .then((st) => {
        if (st.error) reportError(errorText(st.error), "qam"); // #38:provider 启动失败回灌兜底(emit 易丢)
        // 有 provider 且已登录 → 拉账号(showAccount 拉完再切 account);否则 → 选源
        if (st.provider && st.loggedIn) {
          setProvider(st.provider as Provider);
          showAccount();
        } else {
          setView("pick");
        }
      })
      .catch((e) => {
        setView("pick");
        reportError(e instanceof Error ? e.message : String(e), "qam");
      });
  }, []);

  const pick = async (p: Provider) => {
    try {
      setProvider(p);
      setQr(null);
      setStatus("");
      setView("loading"); // 切源要 spawn 新进程,拉完前先显示加载中
      await api.setProvider(p);
      setProviderSelected(true); // 已选源 → 左侧菜单「音乐」入口可显示
      announceProvider(p); // 已打开的大屏页随之换成新音源的 app
      const st = await api.getProvider(); // 当前已切到 p,读它的登录态
      if (st.loggedIn) return showAccount();
      if (p === "qq") setView("qqmethod");
      else startLogin(null); // ncm 无登录方式选择,直接扫码
    } catch (e) {
      setView("pick"); // 切源失败回选源,别卡在加载态
      reportError(e instanceof Error ? e.message : String(e), "qam");
    }
  };

  const startLogin = async (type: LoginType | null) => {
    setQr(null);
    setStatus("");
    setView("qr");
    await guard(() => api.login(type), "qam");
  };

  const doLogout = async () => {
    await guard(() => api.logout(), "qam");
    setAccount(null);
    setView("pick");
  };

  // 进入存储区可见的视图时刷新一次占用大小(stat 少数文件,开销小)
  useEffect(() => {
    if (view === "pick" || view === "account") {
      api
        .getCacheSize()
        .then(setCacheSize)
        .catch(() => {});
      api
        .getQuality()
        .then(setQuality)
        .catch(() => {});
    }
  }, [view]);

  const doClearCache = async () => {
    try {
      setCacheSize(await api.clearCache());
      toaster.toast({ title: t("music"), body: t("cacheCleared") });
    } catch (e) {
      reportError(e instanceof Error ? e.message : String(e), "qam");
    }
  };

  // 两段式确认:首点变确认标签,~4s 未再点自动复原(@decky/ui 的 ConfirmModal 本项目被混淆不可导入)
  const doClearData = async () => {
    if (!confirmData) {
      setConfirmData(true);
      setTimeout(() => setConfirmData(false), 4000);
      return;
    }
    setConfirmData(false);
    try {
      await api.clearData();
    } catch (e) {
      reportError(e instanceof Error ? e.message : String(e), "qam");
      return;
    }
    setAccount(null);
    setProvider(null);
    setProviderSelected(false);
    announceProvider(null);
    setView("pick");
  };

  return (
    <>
      <PanelSection title={t("music")}>
        <ErrorBanner scope="qam" />

        {view === "loading" && (
          <PanelSectionRow>
            <div style={{ opacity: 0.6, textAlign: "center" }}>{t("loading")}</div>
          </PanelSectionRow>
        )}

        {view === "pick" && (
          <>
            <PanelSectionRow>
              <ButtonItem layout="below" onClick={() => { Navigation.Navigate(ROUTE); Navigation.CloseSideMenus(); }}>
                {t("openPlayer")}
              </ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem layout="below" onClick={() => pick("qq")}>
                {t("qq")}
              </ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem layout="below" onClick={() => pick("ncm")}>
                {t("ncm")}
              </ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow><ButtonItem layout="below" onClick={() => setView("sources")}>{t("moreSources")}</ButtonItem></PanelSectionRow>
            {/* 从账号页「切换音乐源」进来才给返回;初次进入/登出后 account 为空,无处可回 */}
            {account && (
              <PanelSectionRow>
                <ButtonItem layout="below" onClick={() => setView("account")}>
                  {t("back")}
                </ButtonItem>
              </PanelSectionRow>
            )}
          </>
        )}

        {view === "sources" && <>
          <PanelSectionRow><div style={{ width: "100%", boxSizing: "border-box", padding: "0.35rem 0.6rem", color: theme.textDim, background: theme.bg, overflowWrap: "anywhere" }}>{t("sourcesHint")}</div></PanelSectionRow>
          {SOURCES.map((source) => <PanelSectionRow key={source.id}>
            <div style={{ display: "flex", alignItems: "stretch", gap: "0.45rem", width: "100%", boxSizing: "border-box", padding: "0.15rem 0.35rem", background: theme.bg }}>
              <Focusable onActivate={() => { if (source.ready) void pick(source.id as Provider); }} style={{ flex: 1, minWidth: 0, display: "flex", alignItems: "center", justifyContent: "space-between", gap: "0.5rem", padding: "0.55rem 0.7rem", boxSizing: "border-box", color: source.ready ? theme.text : theme.textDim, background: "#202126", border: "1px solid #3b3c42", borderRadius: 5, opacity: source.ready ? 1 : 0.72 }}>
                <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{source.label}</span><span style={{ flexShrink: 0, fontSize: "0.78em" }}>{t(source.ready ? "sourceReady" : "sourcePlanned")}</span>
              </Focusable>
              <Focusable onActivate={() => void openSourceSettings(source.id)} style={{ flexShrink: 0, display: "flex", alignItems: "center", justifyContent: "center", minWidth: "2.8rem", padding: "0.4rem", boxSizing: "border-box", color: theme.text, background: "#202126", border: "1px solid #3b3c42", borderRadius: 5 }}>⚙</Focusable>
            </div>
          </PanelSectionRow>)}
          <PanelSectionRow><ButtonItem layout="below" onClick={() => setView("pick")}>{t("back")}</ButtonItem></PanelSectionRow>
        </>}

        {view === "sourceSettings" && <>
          <PanelSectionRow><div style={{ fontWeight: 600 }}>{SOURCES.find(s => s.id === settingsSource)?.label} · {t("sourceSettings")}</div></PanelSectionRow>
          {STATUS_SOURCES.includes(settingsSource) && (
            <PanelSectionRow>
              {sourceAccount?.nickname ? (
                <div style={{ display: "flex", alignItems: "center", gap: "0.75rem" }}>
                  {sourceAccount.avatar && (
                    <img src={sourceAccount.avatar} style={{ width: 40, height: 40, borderRadius: "50%" }} alt="" />
                  )}
                  <div style={{ display: "flex", flexDirection: "column", gap: "0.25rem", alignItems: "flex-start" }}>
                    <div>{sourceAccount.nickname}</div>
                    {sourceAccount.vip && (
                      <span style={{ fontSize: "0.75em", padding: "0.05rem 0.45rem", borderRadius: "0.6rem", color: "#3a2c00", background: "linear-gradient(90deg, #f6d365, #f0a020)" }}>
                        {vipText(sourceAccount.vip)}
                      </span>
                    )}
                  </div>
                  <span style={{ color: "#3fb950", fontSize: "0.85em" }}>● {t("accountOnline")}</span>
                </div>
              ) : (
                <div style={{ opacity: 0.75, lineHeight: 1.5 }}>{t("accountOffline")}</div>
              )}
            </PanelSectionRow>
          )}
          <PanelSectionRow><div style={{ width: "100%", maxHeight: "55vh", overflowY: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere", lineHeight: 1.45, padding: "0.65rem", boxSizing: "border-box", color: theme.text, background: theme.bg, border: "1px solid #34353b", borderRadius: 5 }}>{t(`auth_${settingsSource}` as any)}{!STATUS_SOURCES.includes(settingsSource) && <div style={{ marginTop: "0.75rem", color: "#f0c36e" }}>{t("authNotConnected")}</div>}</div></PanelSectionRow>
          <PanelSectionRow><ButtonItem layout="below" onClick={() => setView("sources")}>{t("back")}</ButtonItem></PanelSectionRow>
        </>}

        {view === "qqmethod" && (
          <>
            <PanelSectionRow>
              <ButtonItem layout="below" onClick={() => startLogin("qq")}>
                {t("qqLogin")}
              </ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem layout="below" onClick={() => startLogin("wx")}>
                {t("wxLogin")}
              </ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem layout="below" onClick={() => setView("pick")}>
                {t("back")}
              </ButtonItem>
            </PanelSectionRow>
          </>
        )}

        {view === "qr" && (
          <>
            <PanelSectionRow>
              <div style={{ textAlign: "center" }}>
                {qr && (
                  <img
                    src={qr}
                    style={{
                      width: 200,
                      height: 200,
                      background: "#fff",
                      padding: 8,
                      borderRadius: 8,
                    }}
                    alt="QR"
                  />
                )}
                <div style={{ marginTop: "0.5rem" }}>
                  {status ? loginStatusText(status) : t("loginQr")}
                </div>
              </div>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem
                layout="below"
                onClick={() => setView(provider === "qq" ? "qqmethod" : "pick")}
              >
                {t("back")}
              </ButtonItem>
            </PanelSectionRow>
          </>
        )}

        {view === "account" && (
          <>
            <PanelSectionRow>
              <div style={{ display: "flex", alignItems: "center", gap: "0.75rem" }}>
                {account?.avatar && (
                  <img
                    src={account.avatar}
                    style={{ width: 48, height: 48, borderRadius: "50%" }}
                    alt=""
                  />
                )}
                <div
                  style={{
                    display: "flex",
                    flexDirection: "column",
                    gap: "0.25rem",
                    alignItems: "flex-start",
                  }}
                >
                  <div>{account?.nickname || ""}</div>
                  {account?.vip && (
                    <span
                      style={{
                        fontSize: "0.75em",
                        padding: "0.05rem 0.45rem",
                        borderRadius: "0.6rem",
                        color: "#3a2c00",
                        background: "linear-gradient(90deg, #f6d365, #f0a020)",
                      }}
                    >
                      {vipText(account.vip)}
                    </span>
                  )}
                </div>
              </div>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem
                layout="below"
                onClick={() => {
                  Navigation.Navigate(ROUTE); // 进大屏播放页
                  Navigation.CloseSideMenus(); // 收起 QAM,露出大屏
                }}
              >
                {t("openPlayer")}
              </ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem layout="below" onClick={doLogout}>
                {t("logout")}
              </ButtonItem>
            </PanelSectionRow>
            <PanelSectionRow>
              <ButtonItem layout="below" onClick={() => setView("pick")}>
                {t("switchProvider")}
              </ButtonItem>
            </PanelSectionRow>
          </>
        )}

        <Footer />
      </PanelSection>
      {(view === "pick" || view === "account") && (
        <PanelSection title={t("quality")}>
          <PanelSectionRow>
            <DropdownItem
              label={t("qualityCap")}
              rgOptions={QUALITIES.map((q) => ({ data: q, label: t(`quality_${q}`) }))}
              selectedOption={quality ?? "high"}
              onChange={(o) =>
                guard(async () => setQuality(await api.setQuality(o.data as Quality)))
              }
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <div style={{ fontSize: "0.75em", opacity: 0.6 }}>{t("qualityDesc")}</div>
          </PanelSectionRow>
        </PanelSection>
      )}
      {(view === "pick" || view === "account") && (
        <PanelSection title={t("storage")}>
          <PanelSectionRow>
            <div style={{ fontSize: "0.8em", opacity: 0.7 }}>
              {t("cacheUsage")}: {cacheSize == null ? "…" : fmtBytes(cacheSize)}
            </div>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={doClearCache}>
              {t("clearCache")}
            </ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={doClearData}>
              {confirmData ? t("clearDataConfirm") : t("clearData")}
            </ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <div style={{ fontSize: "0.75em", opacity: 0.6 }}>{t("clearDataDesc")}</div>
          </PanelSectionRow>
        </PanelSection>
      )}
      <PanelSection title={t("language")}>
        <PanelSectionRow>
          <DropdownItem label={t("language")} selectedOption={getLanguagePreference()}
            rgOptions={[{ data: "auto", label: t("languageAuto") }, ...LANGUAGES.map((item) => ({ data: item.id as string, label: item.label }))]}
            onChange={(option) => setLanguage(option.data as "auto" | Lang)} />
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}
