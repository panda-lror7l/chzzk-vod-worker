import base64
import json
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import collect_x_clips as cx
import x_txid

AUTH = "a" * 40
CT0 = "b" * 160


def ok_search():
    return {
        "data": {
            "search_by_raw_query": {
                "search_timeline": {"timeline": {"instructions": [{"entries": []}]}}
            }
        }
    }


class TxidRetryTests(unittest.TestCase):
    def test_404_retries_once_with_fresh_txid(self):
        calls = {"http": [], "txid": []}

        def txid_fn(method, path, fresh=False):
            calls["txid"].append((method, path, fresh))
            return f"tx{len(calls['txid'])}"

        def http(url, method="GET", headers=None, data=None, timeout=30):
            calls["http"].append(dict(headers or {}))
            if len(calls["http"]) == 1:
                return 404, b"", {}
            return 200, json.dumps(ok_search()).encode(), {}

        data, cursor = cx.search_page(
            "#tabiclip filter:videos -filter:retweets", None, (AUTH, CT0),
            http=http, query_ids=["Q"], txid_fn=txid_fn,
        )
        self.assertEqual(len(calls["http"]), 2)
        self.assertEqual(calls["txid"][0][2], False)
        self.assertEqual(calls["txid"][1][2], True)
        self.assertEqual(calls["http"][0]["x-client-transaction-id"], "tx1")
        self.assertEqual(calls["http"][1]["x-client-transaction-id"], "tx2")
        expected_path = urllib.parse.urlsplit(calls["http"] and cx.build_search_url(
            "#tabiclip filter:videos -filter:retweets", None, query_id="Q"
        )).path
        self.assertEqual(calls["txid"][0][1], expected_path)
        self.assertIsNone(cursor)

    def test_404_without_txid_does_not_retry_same_query(self):
        count = {"n": 0}

        def http(url, method="GET", headers=None, data=None, timeout=30):
            count["n"] += 1
            return 404, b"", {}

        with self.assertRaises(cx.SearchError):
            cx.search_page("#x", None, (AUTH, CT0), http=http, query_ids=["Q1", "Q2"])
        self.assertEqual(count["n"], 2)

    def test_txid_provider_failure_disables_header(self):
        def boom(*args, **kwargs):
            raise x_txid.XClIdError("blocked")

        original = x_txid.XClientTxId.create
        x_txid.XClientTxId.create = staticmethod(boom)
        try:
            provider = cx.make_txid_provider((AUTH, CT0), log_fn=lambda m: None)
            self.assertEqual(provider("GET", "/p"), "")
            self.assertEqual(provider("GET", "/p"), "")
        finally:
            x_txid.XClientTxId.create = original

    def test_state_roundtrip_and_cached_provider(self):
        gen = x_txid.XClientTxId([1, 2, 3, 4, 5, 6, 7, 8], "55ac20100100")
        state = gen.to_state()
        restored = x_txid.XClientTxId.from_state(state)
        self.assertEqual(restored.vk_bytes, gen.vk_bytes)
        self.assertEqual(restored.anim_key, gen.anim_key)
        self.assertIsNone(x_txid.XClientTxId.from_state({"vk": [1, 2], "animKey": "x"}))
        self.assertIsNone(x_txid.XClientTxId.from_state(None))

        called = {"create": 0}

        def no_network(*args, **kwargs):
            called["create"] += 1
            return gen

        original = x_txid.XClientTxId.create
        x_txid.XClientTxId.create = staticmethod(no_network)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out_path = Path(tmp) / "txid.json"
                provider = cx.make_txid_provider(
                    (AUTH, CT0), log_fn=lambda m: None, prev_state=state, out_path=str(out_path)
                )
                token = provider("GET", "/i/api/graphql/Q/SearchTimeline")
                self.assertTrue(token)
                self.assertEqual(called["create"], 0)
                # 404 로 fresh 요청이 오면 새로 만들고 파일로 저장한다
                fresh_token = provider("GET", "/i/api/graphql/Q/SearchTimeline", True)
                self.assertTrue(fresh_token)
                self.assertEqual(called["create"], 1)
                self.assertTrue(out_path.exists())
                saved = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["animKey"], "55ac20100100")
        finally:
            x_txid.XClientTxId.create = original


class TxidParseTests(unittest.TestCase):
    def test_parse_vk_bytes(self):
        html = '<html><head><meta name="twitter-site-verification" content="AQIDBA==" /></head></html>'
        self.assertEqual(x_txid.parse_vk_bytes(html), [1, 2, 3, 4])
        with self.assertRaises(x_txid.XClIdError):
            x_txid.parse_vk_bytes("<html></html>")

    def test_get_scripts_list_x_web(self):
        html = '<script type="module" src="https://abs.twimg.com/x-web/assets/index-abc.js"></script>'
        self.assertEqual(
            x_txid.get_scripts_list(html),
            ["https://abs.twimg.com/x-web/assets/index-abc.js"],
        )

    def test_get_scripts_list_cloudflare_challenge(self):
        html = '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
        with self.assertRaises(x_txid.XClIdError):
            x_txid.get_scripts_list(html)

    def test_parse_anim_arr(self):
        path1 = "M0 0" + "C" + " ".join(str(i) for i in range(11)) + "C" + " ".join(str(i) for i in range(11, 22))
        path2 = "M1 1" + "C" + " ".join(str(i) for i in range(11)) + "C" + " ".join(str(i) for i in range(11, 22))
        html = (
            '<svg id="loading-x-anim-0"><g><path d="M9 9"/><path d="' + path2 + '"/></g></svg>'
            '<svg id="loading-x-anim-1"><g><path d="M9 9"/><path d="' + path1 + '"/></g></svg>'
        )
        frames = x_txid.parse_anim_arr(html, [0, 0, 0, 0, 0, 0])
        self.assertEqual(len(frames), 2)
        self.assertTrue(all(isinstance(v, float) for v in frames[0]))

    def test_calc_returns_url_safe_token(self):
        vk_bytes = [1, 2, 3, 4, 5, 6, 7, 8]
        frames = [0, 0, 0, 255, 255, 255, 120, 0, 0, 1, 1]
        anim_key = x_txid.calc_anim_key(frames, 0.0)
        gen = x_txid.XClientTxId(vk_bytes, anim_key)
        token = gen.calc("GET", "/i/api/graphql/Q/SearchTimeline")
        self.assertEqual(token, base64.b64encode(base64.b64decode(token + "==")).decode().strip("="))
        self.assertNotEqual(token, gen.calc("GET", "/i/api/graphql/Q/Other"))
        self.assertEqual(len(gen.vk_bytes), 8)


if __name__ == "__main__":
    unittest.main()
