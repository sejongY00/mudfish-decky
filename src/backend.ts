import { callable } from "@decky/api";

export type Phase = "off" | "connecting" | "on" | "error" | "missing";
export type VpnMode = "full" | "item";
export type VersionComparison = "update" | "same" | "ahead" | "unknown";

export interface NodeInfo {
  sid: number;
  label: string;
  rtt: number | null;
}

export interface CreditInfo {
  amount: number | null;
  currency: string;
  data_plan: string;
  gb_left: number | null;
  voucher_exist: boolean;
  voucher_expire_diff: number | null;
}

export interface ItemInfo {
  iid: number;
  rid: number;
  name: string;
  active: boolean;
  destination: string;
  route: string;
}

export interface VpnState {
  phase: Phase;
  message: string | null;
  vpn_mode: VpnMode;
  node_mode: "auto" | "manual";
  node: NodeInfo | null;
  ip: string | null;
  country: string | null;
  connected_since: number | null;
  tunnel: boolean;
  need_login: boolean;
  login: { url: string; expires_at: number } | null;
  mudfish: { version: string | null; latest: string | null } | null;
  restore_pending: boolean;
  credit: CreditInfo | null;
  items: ItemInfo[];
}

export const getState = callable<[], VpnState>("get_state");
export const connect = callable<[], VpnState>("connect");
export const disconnect = callable<[], VpnState>("disconnect");
export const setNode = callable<[choice: string], VpnState>("set_node");
export const setMode = callable<[mode: VpnMode], VpnState>("set_mode");
export const setItem = callable<[iid: number, rid: number, active: boolean], VpnState>("set_item");
export const listNodes = callable<[], NodeInfo[]>("list_nodes");
export const startLogin = callable<[], VpnState>("start_login");
export const stopLogin = callable<[], VpnState>("stop_login");
export interface PluginRelease {
  current: string;
  latest: { version: string; url: string } | null;
}

export const pluginRelease = callable<[], PluginRelease>("plugin_release");
export const installMudfish = callable<[], VpnState>("install_mudfish");
export const updateMudfish = callable<[], VpnState>("update_mudfish");
export const uninstallMudfish = callable<[], VpnState>("uninstall_mudfish");

/** True when version `a` is newer than `b` (dotted numeric versions). */
export function isNewer(a: string | null | undefined, b: string | null | undefined): boolean {
  if (!a || !b) return false;
  const pa = a.split(".").map(Number);
  const pb = b.split(".").map(Number);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const d = (pa[i] ?? 0) - (pb[i] ?? 0);
    if (d !== 0) return d > 0;
  }
  return false;
}

export function compareVersions(
  current: string | null | undefined,
  latest: string | null | undefined,
): VersionComparison {
  if (!current || !latest) return "unknown";
  if (isNewer(latest, current)) return "update";
  if (isNewer(current, latest)) return "ahead";
  return "same";
}
