import {
  ButtonItem,
  ConfirmModal,
  DropdownItem,
  Field,
  PanelSection,
  PanelSectionRow,
  showModal,
  ToggleField,
} from "@decky/ui";
import { toaster } from "@decky/api";
import { LoginModal } from "./LoginModal";
import { useEffect, useRef, useState } from "react";
import {
  compareVersions,
  connect,
  disconnect,
  getState,
  installMudfish,
  isNewer,
  listNodes,
  NodeInfo,
  Phase,
  PluginRelease,
  pluginRelease,
  setItem,
  setMode,
  setNode,
  uninstallMudfish,
  updateMudfish,
  VpnMode,
  VpnState,
} from "./backend";

const PHASE_TEXT: Record<Phase, string> = {
  off: "꺼짐",
  connecting: "연결 중…",
  on: "연결됨",
  error: "오류",
  missing: "미꾸라지 미설치",
};

const MODE_OPTIONS = [
  { data: "full", label: "Full Mode" },
  { data: "item", label: "Item Mode" },
];

const STATE_POLL_MS = 2000;
const NODES_POLL_MS = 10000;

function elapsed(since: number, nowMs: number): string {
  const minutes = Math.floor((nowMs / 1000 - since) / 60);
  if (minutes < 1) return "방금";
  if (minutes < 60) return `${minutes}분째`;
  return `${Math.floor(minutes / 60)}시간 ${minutes % 60}분째`;
}

/** Copy via a hidden textarea (works in Steam's CEF where navigator.clipboard is often blocked). */
function copyText(text: string): boolean {
  const el = document.createElement("textarea");
  el.value = text;
  el.style.position = "fixed";
  el.style.opacity = "0";
  document.body.appendChild(el);
  el.focus();
  el.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  el.remove();
  if (!ok) navigator.clipboard?.writeText(text).catch(() => undefined);
  return ok;
}

function rttText(rtt: number | null): string {
  return rtt === null ? "측정 안 됨" : `${Math.round(rtt)}ms`;
}

function nodeLine(state: VpnState): string {
  const node = state.node;
  if (!node) return "핑 측정 중…";
  const body = node.rtt === null ? node.label : `${node.label} (${Math.round(node.rtt)}ms)`;
  return state.node_mode === "auto" ? `자동 · ${body}` : body;
}

function formatAmount(amount: number, currency: string): string {
  const formatted = amount.toLocaleString("ko-KR", {
    minimumFractionDigits: currency === "KRW" ? 0 : 2,
    maximumFractionDigits: 2,
  });
  return currency === "KRW" ? `${formatted}원` : `${formatted} ${currency}`;
}

function formatVoucherRemaining(seconds: number | null): string {
  if (seconds === null || seconds <= 0) return "활성";
  const days = Math.floor(seconds / 86400);
  if (days >= 1) return `${days}일 남음`;
  const hours = Math.max(1, Math.floor(seconds / 3600));
  return `${hours}시간 남음`;
}

function CreditValue({ state }: { state: VpnState }) {
  const credit = state.credit;
  if (!credit) {
    return <span style={{ opacity: 0.7 }}>{state.need_login ? "로그인 필요" : "불러오는 중…"}</span>;
  }
  if (credit.data_plan === "SUB") {
    if (!credit.voucher_exist) {
      return <span style={{ color: "#ff6b6b" }}>정액제 · 이용권 없음</span>;
    }
    const extra = credit.amount !== null && credit.amount > 0 ? ` · ${formatAmount(credit.amount, credit.currency)}` : "";
    return <span>{`정액제 · ${formatVoucherRemaining(credit.voucher_expire_diff)}${extra}`}</span>;
  }
  if (credit.amount === null) return <span style={{ opacity: 0.7 }}>확인 불가</span>;
  if (credit.amount <= 0) {
    return (
      <span style={{ color: "#ff6b6b" }}>
        {`${formatAmount(credit.amount, credit.currency)} (충전 필요)`}
      </span>
    );
  }
  const gb = credit.gb_left !== null ? ` (${credit.gb_left.toFixed(2)} GiB)` : "";
  return <span>{`${formatAmount(credit.amount, credit.currency)}${gb}`}</span>;
}

function VersionField({
  label,
  current,
  latest,
  prefix = "",
  loading = false,
}: {
  label: string;
  current: string | null | undefined;
  latest: string | null | undefined;
  prefix?: string;
  loading?: boolean;
}) {
  const fmt = (v: string | null | undefined) => (v ? `${prefix}${v}` : null);
  const cmp = compareVersions(current, latest);
  const badge = loading
    ? { text: "확인 중…", color: undefined }
    : cmp === "update"
      ? { text: "업데이트 가능", color: "#ffd166" }
      : cmp === "same"
        ? { text: "최신", color: "#86efac" }
        : cmp === "ahead"
          ? { text: "릴리스보다 최신", color: "#66c0f4" }
          : { text: "비교 불가", color: undefined };
  const currentText = fmt(current) ?? "?";
  const latestText = loading ? "확인 중…" : (fmt(latest) ?? "확인 불가");
  return (
    <Field label={label} description={`현재 ${currentText} · 릴리스 ${latestText}`} focusable={false}>
      <span style={{ color: badge.color }}>{badge.text}</span>
    </Field>
  );
}

function StatusValue({ state }: { state: VpnState }) {
  if (state.phase !== "on") return <span>{PHASE_TEXT[state.phase]}</span>;
  const since = state.connected_since ? ` · ${elapsed(state.connected_since, Date.now())}` : "";
  if (state.vpn_mode === "item") {
    const activeCount = state.items.filter((it) => it.active).length;
    return <span>{`${PHASE_TEXT.on} · Item Mode${activeCount > 0 ? ` (${activeCount}개)` : ""}${since}`}</span>;
  }
  const jp = state.country === "JP";
  const flag = jp ? "🇯🇵 JP" : state.country ?? "?";
  return (
    <span style={{ color: jp ? undefined : "#ff6b6b" }}>
      {`${PHASE_TEXT.on} · ${flag}${state.ip ? ` · ${state.ip}` : ""}${since}`}
    </span>
  );
}

export function Panel() {
  const [state, setState] = useState<VpnState | null>(null);
  const [busy, setBusy] = useState(false);
  const [advanced, setAdvanced] = useState(false);
  const [nodes, setNodes] = useState<NodeInfo[]>([]);
  const [release, setRelease] = useState<PluginRelease | null>(null);
  const [releaseLoaded, setReleaseLoaded] = useState(false);
  const polling = useRef(false);
  const acting = useRef(false);

  const refresh = async () => {
    if (polling.current) return;
    polling.current = true;
    try {
      const next = await getState();
      // A poll that started before a toggle press would overwrite the action's result.
      if (!acting.current) setState(next);
    } catch (e) {
      console.error("mudfish: getState failed", e);
    } finally {
      polling.current = false;
    }
  };

  const loadRelease = () => {
    pluginRelease()
      .then((res) => {
        setRelease(res);
        setReleaseLoaded(true);
      })
      .catch(() => {
        setRelease(null);
        setReleaseLoaded(true);
      });
  };

  useEffect(() => {
    refresh();
    loadRelease();
    const id = setInterval(refresh, STATE_POLL_MS);
    return () => clearInterval(id);
  }, []);

  useEffect(() => {
    // Re-check release when opening advanced so the copy happens synchronously inside the button press.
    if (advanced) loadRelease();
  }, [advanced]);

  useEffect(() => {
    if (!advanced) return;
    const load = async () => {
      try {
        setNodes(await listNodes());
      } catch (e) {
        console.error("mudfish: listNodes failed", e);
      }
    };
    load();
    const id = setInterval(load, NODES_POLL_MS);
    return () => clearInterval(id);
  }, [advanced]);

  const run = async (action: () => Promise<VpnState>, pending?: Phase) => {
    acting.current = true;
    setBusy(true);
    if (pending && state) setState({ ...state, phase: pending, message: null });
    try {
      setState(await action());
    } catch (e) {
      if (state) setState({ ...state, phase: "error", message: `요청 실패: ${e}` });
    } finally {
      acting.current = false;
      setBusy(false);
    }
  };

  if (!state) {
    return (
      <PanelSection>
        <PanelSectionRow>
          <Field label="상태">불러오는 중…</Field>
        </PanelSectionRow>
      </PanelSection>
    );
  }

  // Checked whenever any tunnel exists (even a stuck one), so the toggle can always turn it off.
  const active = state.tunnel || state.phase === "on" || state.phase === "connecting";
  const options = [
    { data: "auto", label: "자동 (핑 최저)" },
    ...nodes.map((n) => ({ data: String(n.sid), label: `${n.label} · ${rttText(n.rtt)}` })),
  ];
  const selected = state.node_mode === "auto" ? "auto" : String(state.node?.sid ?? "auto");
  const version = state.mudfish?.version ?? null;
  const latest = state.mudfish?.latest ?? null;
  const missing = state.phase === "missing";
  const hasUpdate = isNewer(latest, version) || isNewer(release?.latest?.version, release?.current);

  const confirmUninstall = () =>
    showModal(
      <ConfirmModal
        strTitle="미꾸라지 제거"
        strDescription="VPN을 끄고 미꾸라지(/opt/mudfish 전체, 로그인 정보 포함)와 이 플러그인의 설정을 지워요. 미꾸라지 계정은 그대로예요."
        strOKButtonText="제거"
        strCancelButtonText="취소"
        onOK={() => run(uninstallMudfish)}
      />,
    );

  const copyLatestUrl = () => {
    const latestRel = release?.latest;
    if (!latestRel) return;
    const copied = copyText(latestRel.url);
    toaster.toast({
      title: "Mudfish VPN",
      body: copied
        ? `v${latestRel.version} 주소를 복사했어요. 데키 설정 → Install Plugin from URL에 붙여 넣으세요`
        : `복사하지 못했어요: ${latestRel.url}`,
    });
  };

  if (missing) {
    return (
      <PanelSection>
        <PanelSectionRow>
          <Field label="상태" focusable={false}>
            <StatusValue state={state} />
          </Field>
        </PanelSectionRow>
        {state.message && (
          <PanelSectionRow>
            <Field focusable={false} description={state.message} />
          </PanelSectionRow>
        )}
        <PanelSectionRow>
          <ButtonItem layout="below" disabled={busy} onClick={() => run(installMudfish)}>
            {busy ? "설치 중… (1~2분)" : `미꾸라지 설치${latest ? ` (${latest})` : ""}`}
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <VersionField
            label="플러그인"
            current={release?.current}
            latest={release?.latest?.version}
            prefix="v"
            loading={!releaseLoaded}
          />
        </PanelSectionRow>
      </PanelSection>
    );
  }

  return (
    <PanelSection>
      <PanelSectionRow>
        <ToggleField
          label="미꾸라지 VPN"
          checked={active}
          disabled={busy || state.phase === "missing"}
          onChange={(on) => run(on ? connect : disconnect, on ? "connecting" : undefined)}
        />
      </PanelSectionRow>
      <PanelSectionRow>
        <Field label="상태" focusable={false}>
          <StatusValue state={state} />
        </Field>
      </PanelSectionRow>
      <PanelSectionRow>
        <DropdownItem
          label="연결 모드"
          rgOptions={MODE_OPTIONS}
          selectedOption={state.vpn_mode}
          disabled={busy || state.phase === "connecting"}
          onChange={(opt) => run(() => setMode(opt.data as VpnMode))}
        />
      </PanelSectionRow>
      {state.vpn_mode === "full" ? (
        <PanelSectionRow>
          <Field label="노드" focusable={false}>
            {nodeLine(state)}
          </Field>
        </PanelSectionRow>
      ) : state.items.length === 0 ? (
        <PanelSectionRow>
          <Field
            label="아이템"
            focusable={false}
            description="장착한 아이템이 없어요. 미꾸라지 웹에서 아이템을 추가해 주세요"
          >
            없음
          </Field>
        </PanelSectionRow>
      ) : (
        state.items.map((item) => (
          <PanelSectionRow key={item.iid}>
            <ToggleField
              label={item.name}
              description={[item.destination, item.route].filter(Boolean).join(" · ") || undefined}
              checked={item.active}
              disabled={busy || state.phase === "connecting"}
              onChange={(on) => run(() => setItem(item.iid, item.rid, on))}
            />
          </PanelSectionRow>
        ))
      )}
      {state.message && (
        <PanelSectionRow>
          <Field focusable={false} description={state.message} />
        </PanelSectionRow>
      )}
      {state.restore_pending && (
        <PanelSectionRow>
          <Field focusable={false} description="계정 Full VPN 설정 복구 대기 중 (자동으로 다시 시도해요)" />
        </PanelSectionRow>
      )}
      {state.need_login && (
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => showModal(<LoginModal />)}>
            휴대폰으로 로그인 (QR)
          </ButtonItem>
        </PanelSectionRow>
      )}
      <PanelSectionRow>
        <ButtonItem layout="below" onClick={() => setAdvanced(!advanced)}>
          {`${advanced ? "고급 ▾" : "고급 ▸"}${!advanced && hasUpdate ? " · 업데이트" : ""}`}
        </ButtonItem>
      </PanelSectionRow>
      {advanced && (
        <>
          <PanelSectionRow>
            <DropdownItem
              label="일본 노드 (Full Mode)"
              rgOptions={options}
              selectedOption={selected}
              disabled={busy || state.phase === "connecting"}
              onChange={(opt) => run(() => setNode(String(opt.data)))}
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <VersionField label="미꾸라지" current={version} latest={latest} />
          </PanelSectionRow>
          {isNewer(latest, version) && (
            <PanelSectionRow>
              <ButtonItem layout="below" disabled={busy || active} onClick={() => run(updateMudfish)}>
                {busy ? "업데이트 중…" : `미꾸라지 업데이트 (${version} → ${latest})`}
              </ButtonItem>
            </PanelSectionRow>
          )}
          <PanelSectionRow>
            <ButtonItem layout="below" disabled={busy} onClick={() => showModal(<LoginModal mode="webui" />)}>
              WEB UI QR 보기
            </ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" disabled={busy} onClick={confirmUninstall}>
              미꾸라지 제거
            </ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <VersionField
              label="플러그인"
              current={release?.current}
              latest={release?.latest?.version}
              prefix="v"
              loading={!releaseLoaded}
            />
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" disabled={!release?.latest} onClick={copyLatestUrl}>
              최신 플러그인 주소 복사
            </ButtonItem>
          </PanelSectionRow>
        </>
      )}
      <PanelSectionRow>
        <Field label="남은 크레딧" focusable={false}>
          <CreditValue state={state} />
        </Field>
      </PanelSectionRow>
    </PanelSection>
  );
}
