import json
import unittest

from mudfish_decky.client import AuthError, MudfishClient, MudfishError, SigninError

BASE = "http://127.0.0.1:8282"
SIGNED_OUT = {"status": 200, "isSignedIn": False, "autologin": True, "username": "u", "token_v3": "123",
              "item_conf_mode": "simple", "version": "6.6.0", "api_server": "api.mudfish.net", "jwt": ""}
SIGNIN_OK = {"status": 200, "token_v3": "456", "jwt": "JWT", "expert_mode": 0, "lang": "ko_KR", "alias_enable": 0}


class FakeTransport:
    def __init__(self, routes):
        self.routes = routes  # (method, url) -> list of response dicts/bytes, consumed in order
        self.calls = []

    def __call__(self, method, url, body, headers):
        self.calls.append((method, url, body, headers))
        queue = self.routes[(method, url)]
        resp = queue.pop(0) if len(queue) > 1 else queue[0]
        return 200, resp if isinstance(resp, bytes) else json.dumps(resp).encode()

    def calls_to(self, method, url):
        return [c for c in self.calls if c[0] == method and c[1] == url]


class SslContextTest(unittest.TestCase):
    def test_uses_first_existing_system_bundle(self):
        import ssl
        from mudfish_decky.client import ssl_context
        loaded = []

        class Ctx:
            def load_verify_locations(self, cafile):
                loaded.append(cafile)

        ctx = ssl_context(["/nope/a.pem", __file__, "/nope/b.pem"], factory=lambda: Ctx())
        self.assertIsInstance(ctx, Ctx)
        self.assertEqual(loaded, [__file__])
        self.assertIsInstance(ssl_context([], factory=ssl.create_default_context), ssl.SSLContext)


class ClientTest(unittest.TestCase):
    def test_ensure_signed_in_noop_when_signed(self):
        t = FakeTransport({("GET", BASE + "/do/mudrun/status"): [dict(SIGNED_OUT, isSignedIn=True)]})
        MudfishClient(BASE, t).ensure_signed_in()
        self.assertEqual(t.calls_to("POST", "https://api.mudfish.net/signin_ng_v3"), [])

    def test_ensure_signed_in_replays_autologin(self):
        t = FakeTransport({
            ("GET", BASE + "/do/mudrun/status"): [SIGNED_OUT, dict(SIGNED_OUT, isSignedIn=True, jwt="JWT")],
            ("POST", "https://api.mudfish.net/signin_ng_v3"): [SIGNIN_OK],
            ("POST", BASE + "/do/auth"): [{"status": 200, "msg": "OK"}],
        })
        st = MudfishClient(BASE, t).ensure_signed_in()
        self.assertTrue(st["isSignedIn"])
        (_, _, body, headers), = t.calls_to("POST", "https://api.mudfish.net/signin_ng_v3")
        self.assertIn("multipart/form-data; boundary=", headers["Content-Type"])
        text = body.decode()
        self.assertIn('name="autologin"\r\n\r\nON\r\n', text)
        self.assertIn('name="password"\r\n\r\n123\r\n', text)
        (_, _, auth_body, _), = t.calls_to("POST", BASE + "/do/auth")
        auth = json.loads(auth_body)
        self.assertEqual(auth["password"], "123")
        self.assertIs(auth["remember_me"], True)
        self.assertEqual(auth["jwt"], "JWT")
        self.assertEqual(auth["token_v3"], "456")

    def test_ensure_signed_in_raises_on_401(self):
        t = FakeTransport({
            ("GET", BASE + "/do/mudrun/status"): [SIGNED_OUT],
            ("POST", "https://api.mudfish.net/signin_ng_v3"): [{"status": 401}],
        })
        with self.assertRaises(SigninError):
            MudfishClient(BASE, t).ensure_signed_in()

    def test_ensure_signed_in_force_skips_shortcut(self):
        t = FakeTransport({
            ("GET", BASE + "/do/mudrun/status"): [dict(SIGNED_OUT, isSignedIn=True)],
            ("POST", "https://api.mudfish.net/signin_ng_v3"): [SIGNIN_OK],
            ("POST", BASE + "/do/auth"): [{"status": 200, "msg": "OK"}],
        })
        MudfishClient(BASE, t).ensure_signed_in(force=True)
        self.assertEqual(len(t.calls_to("POST", "https://api.mudfish.net/signin_ng_v3")), 1)

    def test_ensure_signed_in_http_401_is_signin_error(self):
        t = FakeTransport({("GET", BASE + "/do/mudrun/status"): [SIGNED_OUT]})
        real = t.__call__

        def transport(method, url, body, headers):
            if "signin_ng_v3" in url:
                return 401, b"{}"
            return real(method, url, body, headers)

        with self.assertRaises(SigninError):
            MudfishClient(BASE, transport).ensure_signed_in()

    def test_ensure_signed_in_without_token_is_signin_error(self):
        t = FakeTransport({("GET", BASE + "/do/mudrun/status"): [dict(SIGNED_OUT, autologin=True, token_v3="")]})
        with self.assertRaises(SigninError):
            MudfishClient(BASE, t).ensure_signed_in()

    def test_logged_out_launcher_is_signin_error_without_calling_cloud(self):
        # After /logout.html the launcher reports autologin=False and token_v3="0".
        t = FakeTransport({("GET", BASE + "/do/mudrun/status"): [dict(SIGNED_OUT, autologin=False, token_v3="0")]})
        with self.assertRaises(SigninError):
            MudfishClient(BASE, t).ensure_signed_in()
        self.assertEqual(t.calls_to("POST", "https://api.mudfish.net/signin_ng_v3"), [])

    def test_graphql_without_user_is_auth_error(self):
        t = FakeTransport({("POST", "https://api.mudfish.net/graphql"): [{"errors": ["unauthorized"]}]})
        with self.assertRaises(AuthError):
            MudfishClient(BASE, t).prog_conf("JWT", "api.mudfish.net")

    def test_prog_http_401_is_auth_error(self):
        def transport(method, url, body, headers):
            return 401, b"{}"

        with self.assertRaises(AuthError):
            MudfishClient(BASE, transport).save_prog_conf("JWT", "api.mudfish.net", {})

    def test_start_accepts_201(self):
        t = FakeTransport({("POST", BASE + "/do/mudfish/start"): [{"status": 201}]})
        MudfishClient(BASE, t).start()

    def test_start_raises_on_500(self):
        t = FakeTransport({("POST", BASE + "/do/mudfish/start"): [{"status": 500}]})
        with self.assertRaises(MudfishError):
            MudfishClient(BASE, t).start()

    def test_rtts_while_measuring_is_empty(self):
        t = FakeTransport({("GET", BASE + "/do/rtt/staticnodes"): [{"status": 300, "n_checked": 3}]})
        self.assertEqual(MudfishClient(BASE, t).rtts(), {})

    def test_save_prog_conf_sends_authorization_header(self):
        t = FakeTransport({("POST", "https://api.mudfish.net/prog"): [{"status": 200, "need_restart": False}]})
        resp = MudfishClient(BASE, t).save_prog_conf("JWT", "api.mudfish.net", {"mudfishFullvpnSid": 11})
        self.assertFalse(resp["need_restart"])
        (_, _, body, headers), = t.calls
        self.assertEqual(headers["Authorization"], "JWT")
        self.assertEqual(json.loads(body), {"mudfishFullvpnSid": 11})

    def test_prog_conf_reads_graphql(self):
        conf = {"mudfishFullvpnSid": 0, "mudfishFullvpnExceptions": ""}
        t = FakeTransport({("POST", "https://api.mudfish.net/graphql"):
                           [{"data": {"user": {"progConf": conf}}}]})
        self.assertEqual(MudfishClient(BASE, t).prog_conf("JWT", "api.mudfish.net"), conf)
        self.assertIn("mudfishFullvpnExceptions", json.loads(t.calls[0][2])["query"])

    def test_fullvpn_refresh_posts_form_and_accepts_empty_body(self):
        t = FakeTransport({("POST", BASE + "/do/fullvpn/refresh"): [b""]})
        MudfishClient(BASE, t).fullvpn_refresh(504, "")
        (_, _, body, headers), = t.calls
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertEqual(body, b"sid=504&exceptions=")

    def test_account_info_reads_credit_and_items(self):
        t = FakeTransport({
            ("POST", "https://api.mudfish.net/graphql"): [{
                "data": {
                    "conf": {"defaultPriceKrw": 135},
                    "user": {
                        "dataPlan": "PPT",
                        "dataPlanVoucherExist": False,
                        "dataPlanVoucherExpireDiff": -1,
                        "payCredits": 2700,
                        "payCurrency": "KRW",
                        "payExchangeRatefrom": 1,
                        "items": [
                            {"iid": 42, "rid": 7, "name": "Game A", "active": 1,
                             "destinationName": "JP Tokyo", "route": "JP Asia", "routeAutoselect": False},
                            {"iid": 99, "rid": 3, "name": "Game B", "active": False,
                             "destinationName": "KR Seoul", "route": "", "routeAutoselect": True},
                        ],
                    },
                }
            }]
        })
        info = MudfishClient(BASE, t).account_info("JWT", "api.mudfish.net")
        self.assertEqual(info["credit"], {
            "amount": 2700.0,
            "currency": "KRW",
            "data_plan": "PPT",
            "gb_left": 20.0,
            "voucher_exist": False,
            "voucher_expire_diff": -1,
        })
        self.assertEqual(info["items"], [
            {"iid": 42, "rid": 7, "name": "Game A", "active": True, "destination": "JP Tokyo", "route": "JP Asia"},
            {"iid": 99, "rid": 3, "name": "Game B", "active": False, "destination": "KR Seoul", "route": "자동 선택"},
        ])

    def test_account_info_without_user_is_auth_error(self):
        t = FakeTransport({("POST", "https://api.mudfish.net/graphql"): [{"errors": ["expired"]}]})
        with self.assertRaises(AuthError):
            MudfishClient(BASE, t).account_info("JWT", "api.mudfish.net")

    def test_set_item_active_posts_conf_onoff(self):
        t = FakeTransport({("POST", "https://api.mudfish.net/item/conf_onoff"): [{"status": 200}]})
        MudfishClient(BASE, t).set_item_active("JWT", "api.mudfish.net", 42, 7, True)
        (_, _, body, headers), = t.calls
        self.assertEqual(headers["Authorization"], "JWT")
        self.assertEqual(json.loads(body), {"iid": "42", "rid": "7", "onoff": True})

    def test_set_item_active_raises_on_error_status(self):
        t = FakeTransport({("POST", "https://api.mudfish.net/item/conf_onoff"): [{"status": 400, "msg": "bad"}]})
        with self.assertRaises(MudfishError):
            MudfishClient(BASE, t).set_item_active("JWT", "api.mudfish.net", 42, 7, False)

    def test_rt_refresh_accepts_200_and_empty_body_and_rejects_error(self):
        t = FakeTransport({("GET", BASE + "/do/rt/refresh"): [{"status": 200}, b"", {"status": 500, "msg": "err"}]})
        client = MudfishClient(BASE, t)
        client.rt_refresh()
        client.rt_refresh()
        with self.assertRaises(MudfishError):
            client.rt_refresh()


if __name__ == "__main__":
    unittest.main()
