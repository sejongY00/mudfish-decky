"""Connect/disconnect orchestration and the state contract the panel renders.

The core tunnel is only ever started from connect() (or re-applied by set_node() while already on);
state(), prepare(), resume handling and shutdown must never start it, because Full VPN traffic is
billed per GB. Every path that may leave a tunnel behind goes through _teardown().
"""
import dataclasses
import logging
import threading
import time
from typing import Optional

from .client import AuthError, SigninError
from .nodes import Node, japan_nodes, pick_auto
from .routes import host_routes, leftover_routes

MSG_RELOGIN = "데스크탑 모드에서 미꾸라지(127.0.0.1:8282)에 '로그인 기억하기'로 다시 로그인하세요"
MSG_RTT = "노드 핑을 측정하는 중이에요. 잠시 후 다시 켜 주세요"
MSG_TIMEOUT = "30초 안에 연결되지 않아 연결을 취소했어요"
MSG_MISSING = "미꾸라지가 설치되어 있지 않아요. 아래 버튼으로 설치하세요"
MSG_INSTALLED = "미꾸라지 {}를 설치했어요"
MSG_UPDATED = "미꾸라지 {}로 업데이트했어요"
MSG_UPDATE_NEED_OFF = "업데이트하려면 먼저 VPN을 꺼 주세요"
MSG_UP_TO_DATE = "이미 최신 버전이에요"
MSG_NO_RELEASE = "미꾸라지 최신 버전을 찾지 못했어요"
MSG_REMOVED = "미꾸라지를 제거했어요"
MSG_STILL_UP = "터널이 아직 남아 있어요. 끄기를 다시 눌러 주세요"
MSG_NO_RESPONSE = "미꾸라지가 응답하지 않아요. 터널이 남아 있을 수 있으니 끄기를 눌러 주세요"
MSG_SLEEP = "절전에서 깨어나 VPN을 껐어요. 필요하면 다시 켜 주세요"
MSG_LOGGED_IN = "로그인됐어요. 이제 켤 수 있어요"
MSG_NO_LAN = "와이파이 주소를 찾지 못해 휴대폰 로그인을 열 수 없어요"
MSG_NO_ACTIVE_ITEMS = "활성화된 아이템이 없어요. 아이템을 하나 이상 켜 주세요"
MSG_BAD_MODE = "지원하지 않는 연결 모드예요"

CONNECT_TIMEOUT = 30
DISCONNECT_TIMEOUT = 10
PUBLIC_IP_TTL = 30
ACCOUNT_TTL = 60       # refresh credit and items at most once a minute on background polls
RTT_TTL = 600          # cached pings older than this are ignored for the auto pick
RESUME_JUMP = 3.0      # seconds of suspended time that count as a sleep/resume
LATEST_CHECK_INTERVAL = 86400
VPN_MODES = ("full", "item")

log = logging.getLogger("mudfish_decky")


def _version_key(version: str):
    try:
        return tuple(int(p) for p in version.split("."))
    except (AttributeError, ValueError):
        return ()


class Controller:
    def __init__(self, client, system, store, clock=time.time, sleep=time.sleep, relay_factory=None, installer=None):
        self.client = client
        self.system = system
        self.store = store
        self.clock = clock
        self.sleep = sleep
        self.relay_factory = relay_factory
        self.installer = installer
        self._lock = threading.Lock()
        self._error: Optional[str] = None
        self._notice: Optional[str] = None
        self._need_login = False
        self._failed_jwt: Optional[str] = None
        self._relay = None
        self._relay_url: Optional[str] = None
        self._static: Optional[list] = None
        self._ip_cache = (0.0, None)
        self._account_cache = (0.0, None)
        self._sleep_offset: Optional[float] = None

    # ---- public API -------------------------------------------------------------------------

    def state(self) -> dict:
        with self._lock:
            return self._state()

    def prepare(self) -> None:
        """Plugin load: bring up the idle launcher and sign in so the node list is ready. Never connects."""
        with self._lock:
            self._prepare()

    def _prepare(self) -> None:
        installed = self.system.find_mudfish()
        if not installed:
            return
        try:
            st = self._signed_in(installed)
            self._static_nodes(st)
            self._refresh_account(st, force=True)
            if not self._tunnel_present():
                self._restore_account()  # a restore left pending by the last session
        except SigninError as e:
            log.warning("prepare: saved login rejected: %s", e)
            self._error = MSG_RELOGIN
            self._mark_need_login()
        except Exception as e:
            log.warning("prepare: %s", e)

    # ---- Mudfish install / update / uninstall --------------------------------------------------

    def refresh_latest(self, force: bool = False) -> None:
        """Look up the newest Mudfish release at most once a day (network; call off the UI path)."""
        with self._lock:
            self._refresh_latest(force)

    def _refresh_latest(self, force: bool = False) -> Optional[str]:
        data = self.store.load()
        checked = data.get("latest_checked_at")
        if not force and checked is not None and self.clock() - checked < LATEST_CHECK_INTERVAL:
            return data.get("latest_version")
        try:
            latest = self.installer.latest_version()
        except Exception as e:
            log.warning("latest version check failed: %s", e)
            return data.get("latest_version")
        self.store.update(latest_version=latest, latest_checked_at=self.clock())
        return latest

    def install(self) -> dict:
        with self._lock:
            self._error = self._notice = None
            if self.system.find_mudfish():
                return self._state()
            try:
                version = self._refresh_latest(force=True)
                if not version:
                    return self._fail(MSG_NO_RELEASE)
                version = self.installer.install_package(self.installer.download(version),
                                                         self.installer.MUDFISH_ROOT)
                log.info("installed mudfish %s", version)
                self._start_daemon_and_prepare()
                self._notice = MSG_INSTALLED.format(version)
            except Exception as e:
                log.exception("install failed")
                return self._fail(f"설치 실패: {e}")
            return self._state()

    def update(self) -> dict:
        with self._lock:
            self._error = self._notice = None
            installed = self.system.find_mudfish()
            if not installed:
                return self._state()
            if self._tunnel_present():
                self._notice = MSG_UPDATE_NEED_OFF
                return self._state()
            current = self.system.version_of(installed[0])
            try:
                latest = self._refresh_latest(force=True)
                if not latest or _version_key(latest) <= _version_key(current):
                    self._notice = MSG_UP_TO_DATE
                    return self._state()
                version = self.installer.install_package(self.installer.download(latest),
                                                         self.installer.MUDFISH_ROOT)
                new = self.system.find_mudfish()
                self.installer.carry_login(installed[1], new[1])
                self.system.stop_daemon()
                self._start_daemon_and_prepare()
                self.installer.prune_versions(self.installer.MUDFISH_ROOT, keep=[version, current])
                log.info("updated mudfish %s -> %s", current, version)
                self._notice = MSG_UPDATED.format(version)
            except Exception as e:
                log.exception("update failed")
                return self._fail(f"업데이트 실패: {e}")
            return self._state()

    def uninstall(self) -> dict:
        """Turn everything off and remove Mudfish and this plugin's saved data. Never raises."""
        with self._lock:
            self._error = self._notice = None
            self._close_relay()
            try:
                if self._tunnel_present():
                    self._teardown()
                self._restore_account()  # needs the daemon's session, so before stopping it
            except Exception as e:
                log.warning("uninstall: teardown failed: %s", e)
            for step in (lambda: self.system.stop_daemon(wait=False), self.system.remove_nm_connection,
                         lambda: self.installer.remove_all(self.installer.MUDFISH_ROOT)):
                try:
                    step()
                except Exception as e:
                    log.warning("uninstall step failed: %s", e)
            self.store.save({})
            self._static = None
            self._account_cache = (0.0, None)
            self._need_login = False
            self._failed_jwt = None
            log.info("mudfish removed")
            self._notice = MSG_REMOVED
            return self._state()

    def _start_daemon_and_prepare(self) -> None:
        installed = self.system.find_mudfish()
        self.system.ensure_daemon(installed[0], self.daemon_up)
        self._prepare()

    def nodes(self) -> list:
        with self._lock:
            self._refresh_rtts()
            return [dataclasses.asdict(n) for n in self._jp_nodes()]

    def connect(self) -> dict:
        with self._lock:
            self._error = self._notice = None
            installed = self.system.find_mudfish()
            if not installed:
                return self._state()
            started = False
            try:
                st = self._signed_in(installed)
                self._need_login = False
                if self._is_on(st):
                    return self._state()
                mode = self._vpn_mode()
                if mode == "item":
                    info = self._refresh_account(st, force=True)
                    if not any(it.get("active") for it in (info or {}).get("items", [])):
                        return self._fail(MSG_NO_ACTIVE_ITEMS)
                    self._with_auth_retry(st, lambda s: self._apply_sid(s, 0))
                    active_sid = None
                else:
                    self._refresh_rtts()
                    node = self._target_node()
                    if node is None:
                        return self._fail(MSG_RTT)
                    self._with_auth_retry(st, lambda s: self._apply_sid(s, node.sid))
                    active_sid = node.sid
                self.store.update(routes_before=sorted(host_routes(self.system.route_text())), active_sid=active_sid)
                started = True
                self.client.start()
                if not self._wait(lambda: self._is_on(self.client.status()), CONNECT_TIMEOUT):
                    return self._fail(MSG_TIMEOUT if self._teardown() else MSG_STILL_UP)
                self.store.update(connected_since=self.clock())
            except SigninError:
                return self._abort(started, MSG_RELOGIN)
            except Exception as e:
                log.exception("connect failed")
                return self._abort(started, f"연결 실패: {e}")
            return self._state()

    def disconnect(self) -> dict:
        with self._lock:
            self._error = self._notice = None
            if not self._teardown():
                return self._fail(MSG_STILL_UP)
            return self._state()

    def set_node(self, choice: str) -> dict:
        with self._lock:
            self._error = self._notice = None
            try:
                if choice == "auto":
                    self.store.update(node_mode="auto", manual_sid=None)
                else:
                    self.store.update(node_mode="manual", manual_sid=int(choice))
                st = self.client.status()
                if self._is_on(st) and self._vpn_mode() == "full":
                    self._reapply(st)
            except SigninError:
                self._mark_need_login()
                return self._fail(MSG_RELOGIN)
            except Exception as e:
                log.exception("node change failed")
                return self._fail(f"노드 변경 실패: {e}")
            return self._state()

    def set_mode(self, mode: str) -> dict:
        with self._lock:
            self._error = self._notice = None
            mode = str(mode)
            if mode not in VPN_MODES:
                return self._fail(MSG_BAD_MODE)
            if mode == self._vpn_mode():
                return self._state()
            try:
                st = self.client.status()
            except Exception:
                st = None
            if not (st and self._is_on(st)):
                self.store.update(vpn_mode=mode)
                if mode == "item" and st and st.get("isSignedIn"):
                    self._refresh_account(st, force=True)
                return self._state()
            try:
                st = self.client.ensure_signed_in()
                if mode == "item":
                    info = self._refresh_account(st, force=True)
                    if not any(it.get("active") for it in (info or {}).get("items", [])):
                        return self._fail(MSG_NO_ACTIVE_ITEMS)
                    self._with_auth_retry(st, lambda s: self._apply_sid(s, 0))
                    self.store.update(vpn_mode="item", active_sid=None)
                else:
                    self._refresh_rtts()
                    node = self._target_node()
                    if node is None:
                        return self._fail(MSG_RTT)
                    self._with_auth_retry(st, lambda s: self._apply_sid(s, node.sid))
                    self.store.update(vpn_mode="full", active_sid=node.sid)
                self._restart_core()
                self._ip_cache = (0.0, None)
            except SigninError:
                self._mark_need_login()
                return self._fail(MSG_RELOGIN)
            except Exception as e:
                log.exception("mode change failed")
                return self._fail(f"모드 변경 실패: {e}")
            return self._state()

    def set_item(self, iid: int, rid: int, active: bool) -> dict:
        with self._lock:
            self._error = self._notice = None
            installed = self.system.find_mudfish()
            if not installed:
                return self._state()
            try:
                st = self._signed_in(installed)
                self._with_auth_retry(
                    st,
                    lambda s: self.client.set_item_active(s["jwt"], s["api_server"], int(iid), int(rid), bool(active)),
                )
                self._refresh_account(st, force=True)
                if self._is_on(st) and self._vpn_mode() == "item":
                    self.client.rt_refresh()
            except SigninError:
                self._mark_need_login()
                return self._fail(MSG_RELOGIN)
            except Exception as e:
                log.exception("item toggle failed")
                return self._fail(f"아이템 변경 실패: {e}")
            return self._state()

    def check_resume(self, offset: float) -> bool:
        """Feed boottime-minus-monotonic; a jump means the Deck slept. Then any tunnel is torn down,
        because NetworkManager drops Mudfish's relay route on wake and the tunnel black-holes traffic."""
        with self._lock:
            prev, self._sleep_offset = self._sleep_offset, offset
            if prev is None or offset - prev <= RESUME_JUMP:
                return False
            if self._tunnel_present():
                log.info("resume detected; turning VPN off")
                self._error = None
                self._notice = MSG_SLEEP if self._teardown() else None
                if self._notice is None:
                    self._error = MSG_STILL_UP
            return True

    def start_login(self) -> dict:
        """Open the short-lived LAN relay to the launcher UI; the panel shows its URL as a QR code."""
        with self._lock:
            if self._relay is not None and self._relay.active:
                return self._state()
            ip = self.system.lan_ip()
            if not ip or self.relay_factory is None:
                self._notice = MSG_NO_LAN
                return self._state()
            relay = self.relay_factory()
            port = relay.start()
            self._relay = relay
            self._relay_url = f"http://{ip}:{port}/_mfd/{relay.token}"
            log.info("login relay open on %s:%d for %ss", ip, port, int(relay.expires_at - self.clock()))
            return self._state()

    def stop_login(self) -> dict:
        with self._lock:
            self._close_relay()
            self._account_cache = (0.0, self._account_cache[1])
            return self._state()

    def retry_restore(self) -> None:
        """Background retry of a pending account restore; never while a tunnel is up."""
        with self._lock:
            if self.store.load().get("fullvpn_restore") and not self._tunnel_present():
                self._restore_account()

    def shutdown(self) -> None:
        """Plugin unload (Deck shutdown/restart, Decky restart): never leave a tunnel or relay behind."""
        with self._lock:
            self._close_relay()
            if self._tunnel_present():
                log.info("unload; turning VPN off")
                self._teardown()

    # ---- internals ----------------------------------------------------------------------------

    def _fail(self, message: str) -> dict:
        self._error = message
        return self._state()

    def _mark_need_login(self) -> None:
        """Remember which session failed so state() can tell when a new login (e.g. from the phone) lands."""
        self._need_login = True
        try:
            st = self.client.status()
            self._failed_jwt = st.get("jwt") if st.get("isSignedIn") else None
        except Exception:
            self._failed_jwt = None

    def _abort(self, started: bool, message: str) -> dict:
        if message == MSG_RELOGIN:
            self._mark_need_login()
        if started:
            if not self._teardown():
                message = MSG_STILL_UP
        else:
            self._restore_account()  # the account may already point at our node
        return self._fail(message)

    def _track_login(self, st: Optional[dict]) -> None:
        """Drop an expired relay; once a new session appears after a failed login, close the relay."""
        if self._relay is not None and not self._relay.active:
            self._close_relay()
        if not (self._need_login and st and st.get("isSignedIn") and st.get("jwt")):
            return
        if st["jwt"] == self._failed_jwt:
            return
        self._need_login = False
        self._failed_jwt = None
        if self._error == MSG_RELOGIN:
            self._error = None
        self._close_relay()
        self._account_cache = (0.0, None)
        self._notice = MSG_LOGGED_IN

    def _close_relay(self) -> None:
        if self._relay is not None:
            self._relay.stop()
        self._relay = self._relay_url = None

    def _wait(self, cond, seconds) -> bool:
        for _ in range(seconds):
            if cond():
                return True
            self.sleep(1)
        return cond()

    def _teardown(self) -> bool:
        """Stop the core, confirm tap0 is gone, remove the node routes Mudfish left, clear session state.
        Returns False (keeping the route snapshot for a retry) when the tunnel is still up."""
        try:
            self.client.stop()
        except Exception as e:
            log.warning("stop failed: %s", e)
        if not self._wait(lambda: not self.system.tap_up(), DISCONNECT_TIMEOUT):
            return False
        before = self.store.load().get("routes_before")
        try:
            lines = leftover_routes(set(before) if before is not None else None, self.system.route_text())
            if lines:
                log.info("removing %d leftover node routes", self.system.delete_routes(lines))
        except Exception as e:
            log.warning("route cleanup failed: %s", e)
        self.store.update(routes_before=None, connected_since=None, active_sid=None)
        self._ip_cache = (0.0, None)
        self._account_cache = (0.0, self._account_cache[1])
        self._restore_account()
        return True

    def _restore_account(self) -> bool:
        """Put the account's Full VPN node back to what it was before we connected.
        On failure the saved value stays and retry_restore()/prepare() try again later."""
        saved = self.store.load().get("fullvpn_restore")
        if not saved:
            return True

        def put_back(st):
            conf = self.client.prog_conf(st["jwt"], st["api_server"])
            if (conf.get("mudfishFullvpnSid") or 0, conf.get("mudfishFullvpnVid") or 0) != (saved["sid"], saved["vid"]):
                conf.update(mudfishFullvpnSid=saved["sid"], mudfishFullvpnVid=saved["vid"])
                self.client.save_prog_conf(st["jwt"], st["api_server"], conf)

        try:
            self._with_auth_retry(self.client.ensure_signed_in(), put_back)
        except Exception as e:
            log.warning("restoring the account Full VPN setting failed: %s", e)
            return False
        self.store.update(fullvpn_restore=None)
        log.info("account Full VPN setting restored (sid=%s)", saved["sid"])
        return True

    def _is_on(self, st: dict) -> bool:
        return bool(st.get("core_running") and st.get("client_ready") and self.system.tap_up())

    def _tunnel_present(self) -> bool:
        if self.system.tap_up():
            return True
        try:
            return bool(self.client.status().get("core_running"))
        except Exception:
            return False

    def _signed_in(self, installed) -> dict:
        self.system.ensure_daemon(installed[0], self.daemon_up)
        return self.client.ensure_signed_in()

    def daemon_up(self) -> bool:
        try:
            self.client.status()
            return True
        except Exception:
            return False

    def _with_auth_retry(self, st: dict, fn):
        """Run a cloud call; if the daemon's jwt was rejected, force a fresh signin once and retry."""
        try:
            return fn(st)
        except AuthError:
            return fn(self.client.ensure_signed_in(force=True))

    def _refresh_rtts(self) -> None:
        try:
            rtts = self.client.rtts()
        except Exception:
            rtts = {}
        if rtts:
            self.store.update(rtts={str(k): v for k, v in rtts.items()}, rtts_at=self.clock())

    def _cached_rtts(self) -> dict:
        data = self.store.load()
        if not data.get("rtts") or self.clock() - (data.get("rtts_at") or 0) > RTT_TTL:
            return {}
        return {int(k): v for k, v in data["rtts"].items()}

    def _static_nodes(self, st: Optional[dict] = None) -> list:
        if self._static is None:
            saved = self.store.load().get("static_nodes")
            if saved:
                self._static = saved
            elif st and st.get("isSignedIn") and st.get("jwt"):
                self._static = self._with_auth_retry(st, lambda s: self.client.static_nodes(s["jwt"], s["api_server"]))
                self.store.update(static_nodes=self._static)
        return self._static or []

    def _jp_nodes(self, st: Optional[dict] = None) -> list:
        if st is None:
            try:
                st = self.client.status()
            except Exception:
                st = None
        return japan_nodes(self._static_nodes(st), self._cached_rtts())

    def _find(self, sid: int, nodes: list) -> Node:
        return next((n for n in nodes if n.sid == sid), Node(sid, f"#{sid}", None))

    def _target_node(self) -> Optional[Node]:
        data = self.store.load()
        nodes = self._jp_nodes()
        if data.get("node_mode") == "manual" and data.get("manual_sid"):
            return self._find(int(data["manual_sid"]), nodes)
        return pick_auto(nodes)

    def _vpn_mode(self, data: Optional[dict] = None) -> str:
        mode = (data if data is not None else self.store.load()).get("vpn_mode")
        return mode if mode in VPN_MODES else "full"

    def _refresh_account(self, st: Optional[dict], force: bool = False) -> Optional[dict]:
        at, value = self._account_cache
        if not force and value is not None and self.clock() - at < ACCOUNT_TTL:
            return value
        if not (st and st.get("isSignedIn") and st.get("jwt")):
            return value
        try:
            info = self._with_auth_retry(st, lambda s: self.client.account_info(s["jwt"], s["api_server"]))
            self._account_cache = (self.clock(), info)
            return info
        except Exception as e:
            log.warning("account info fetch failed: %s", e)
            return value

    def _restart_core(self) -> None:
        self.client.stop()
        self._wait(lambda: not self.system.tap_up(), DISCONNECT_TIMEOUT)
        self.client.start()
        if not self._wait(lambda: self._is_on(self.client.status()), CONNECT_TIMEOUT):
            raise RuntimeError(MSG_TIMEOUT if self._teardown() else MSG_STILL_UP)

    def _apply_sid(self, st: dict, sid: int) -> dict:
        """Point the account's Full VPN node at sid (0 disables Full VPN for Item mode)."""
        conf = self.client.prog_conf(st["jwt"], st["api_server"])
        if (conf.get("mudfishFullvpnSid") or 0) == sid and not (conf.get("mudfishFullvpnVid") or 0):
            return {"need_restart": False, "conf": conf, "changed": False}
        if not self.store.load().get("fullvpn_restore"):
            # Remember the account's own setting (e.g. what the PC uses) once, to put back on teardown.
            self.store.update(fullvpn_restore={"sid": conf.get("mudfishFullvpnSid") or 0,
                                               "vid": conf.get("mudfishFullvpnVid") or 0})
        conf.update(mudfishFullvpnSid=sid, mudfishFullvpnVid=0)
        resp = self.client.save_prog_conf(st["jwt"], st["api_server"], conf)
        return {"need_restart": bool(resp.get("need_restart")), "conf": conf, "changed": True}

    def _reapply(self, st: dict) -> None:
        node = self._target_node()
        if node is None:
            return
        st = self.client.ensure_signed_in()
        result = self._with_auth_retry(st, lambda s: self._apply_sid(s, node.sid))
        self.store.update(active_sid=node.sid)
        if not result["changed"]:
            return
        if result["need_restart"]:
            self._restart_core()
        else:
            self.client.fullvpn_refresh(node.sid, result["conf"].get("mudfishFullvpnExceptions") or "")
        self._ip_cache = (0.0, None)

    def _public_ip(self) -> Optional[dict]:
        at, value = self._ip_cache
        if value is None or self.clock() - at > PUBLIC_IP_TTL:
            value = self.system.public_ip()
            self._ip_cache = (self.clock(), value)
        return value

    def _state(self) -> dict:
        data = self.store.load()
        out = {"phase": "off", "message": None, "vpn_mode": self._vpn_mode(data),
               "node_mode": data.get("node_mode") or "auto", "node": None,
               "ip": None, "country": None, "connected_since": None, "tunnel": False,
               "need_login": False, "login": None, "mudfish": None, "restore_pending": False,
               "credit": None, "items": []}
        installed = self.system.find_mudfish()
        out["mudfish"] = {"version": self.system.version_of(installed[0]) if installed else None,
                          "latest": data.get("latest_version")}
        if not installed:
            out.update(phase="missing", message=self._error or self._notice or MSG_MISSING)
            return out
        try:
            st = self.client.status()
        except Exception:
            st = None
        self._track_login(st)
        out["need_login"] = self._need_login
        if self._relay is not None:
            out["login"] = {"url": self._relay_url, "expires_at": self._relay.expires_at}
        tap = self.system.tap_up()
        on = bool(st) and self._is_on(st)
        out["tunnel"] = tap or bool(st and st.get("core_running"))
        out["restore_pending"] = bool(self.store.load().get("fullvpn_restore")) and not out["tunnel"]
        if st:
            self._refresh_rtts()
            if st.get("isSignedIn") and not self._need_login:
                account = self._refresh_account(st)
                if account:
                    out["credit"] = account.get("credit")
                    out["items"] = account.get("items") or []
        nodes = self._jp_nodes(st)
        if self._error == MSG_RTT and pick_auto(nodes) is not None:
            self._error = None
        if on:
            since = data.get("connected_since")
            if since is None:
                since = self.clock()
                self.store.update(connected_since=since)
            if out["vpn_mode"] == "full":
                ip = self._public_ip() or {}
                out.update(phase="on", connected_since=since, ip=ip.get("ip"), country=ip.get("country"))
            else:
                out.update(phase="on", connected_since=since)
        elif st is None and tap:
            out.update(phase="error", message=MSG_NO_RESPONSE, connected_since=data.get("connected_since"))
        elif st and st.get("core_running"):
            out["phase"] = "connecting"
        elif not out["tunnel"]:
            if data.get("connected_since") is not None:
                self.store.update(connected_since=None)
            self._ip_cache = (0.0, None)
        if out["tunnel"] and not on and data.get("connected_since") is not None:
            out["connected_since"] = data["connected_since"]
        if self._error:
            if not on:
                out["phase"] = "error"
            if out["message"] is None:
                out["message"] = self._error
        elif self._notice and out["message"] is None:
            out["message"] = self._notice

        active = self.store.load().get("active_sid")
        if on and active:
            node = self._find(int(active), nodes)
        elif out["node_mode"] == "manual" and data.get("manual_sid"):
            node = self._find(int(data["manual_sid"]), nodes)
        else:
            node = pick_auto(nodes)
        out["node"] = dataclasses.asdict(node) if node else None
        return out
