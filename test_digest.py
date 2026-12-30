"""Offline regression tests. No external packages, credentials or real HTTP."""
import json
import os
import runpy
from zoneinfo import ZoneInfo
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

# Preload before the entry tests replace file I/O.
BERLIN = ZoneInfo("Europe/Berlin")
env = dict(ANTHROPIC_API_KEY="offline", TELEGRAM_BOT_TOKEN="offline",
           TELEGRAM_CHANNEL_ID="offline")
http = Mock(spec=["get"])
modules = {"requests": http, "anthropic": Mock()}
with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, modules):
    import crypto_news_bot as bot


class Clock(datetime):
    @classmethod
    def utcnow(cls):
        return cls(2026, 12, 17, 15, 30)


def article(title="Payward launches xStocks", **changes):
    return dict(dict(title=title, source="Payward", lang="en",
                     description="Payward launches xStocks on December 17, 2026.",
                     published="2026-12-17T13:00:00Z", url="https://example.org/a"), **changes)


def draft(headline="Payward startet xStocks", body="Payward meldet den Start von xStocks."):
    return dict(headline=headline, index=0, body=body, emoji="📌")


def verdict():
    return [{"i": 0, "event_day": "2026-12-17", "time_quote": "December 17, 2026"}]


def reply(value, key="verdicts"):
    if isinstance(value, list) and value and isinstance(value[0], dict) and "index" in value[0]:
        key = "stories"
    value = {key: value}
    return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(value))])


class TestDigest(unittest.TestCase):
    def setUp(self):
        self.real_send = bot.send
        self.log = {}
        self.out = []
        self.rows = [article()]
        self.llm = Mock()
        self.llm.messages.create.side_effect = [reply([draft()]), reply(verdict())]
        self.enterContext(patch.multiple(
            bot, datetime=Clock, client=self.llm, fetch_all=lambda: self.rows,
            send=lambda msg: self.out.append(msg) or True,
            load_log=lambda: dict(self.log), save_log=self.log.update,
            prices_shown_today=lambda log: True, time=Mock()))

    def test_fresh_and_retry(self):
        bot.main()
        self.assertEqual(self.out, ['📌 <b>Payward startet xStocks</b>\n\n'
                                    'Payward meldet den Start von xStocks.\n\n'
                                    '📰 <a href="https://example.org/a">Payward</a>'])
        self.rows = [article("A second title", url="https://example.org/a?utm_source=rss")]
        bot.main()
        self.assertEqual(len(self.out), 1)
        self.assertEqual(self.llm.messages.create.call_count, 2)

    def test_sec_across_runs(self):
        self.log = bot.mark_sent([dict(_raw_title="SEC clarifies lending pool registration")], {})
        self.rows = [article("SEC staff: DeFi lending activities don't require registration",
                             url="https://example.org/b")]
        bot.main()
        self.llm.messages.create.assert_not_called()
        self.assertFalse(self.out)

    def test_hearing(self):
        self.rows = [article("Drake urges Tornado Cash withdrawals",
                             description="Drake warned of a technical risk on December 17, 2026.")]
        self.llm.messages.create.side_effect = [
            reply([draft("Tornado Cash", "Drake warnt wegen einer Anhörung.")]), reply(verdict())]
        bot.main()
        self.assertFalse(self.out)

    def test_old_or_undated(self):
        self.rows = [article(published=d) for d in
                     ["2026-12-11T13:00:00Z", None, "bad", "2026-12-18T02:00:00Z"]]
        self.rows.append(article(event_at="2026-12-11"))
        bot.main()
        self.llm.messages.create.assert_not_called()

    def test_fresh_reprint(self):
        self.rows = [article(description="Payward launched xStocks on December 11, 2026.")]
        bot.main()
        self.assertFalse(self.out)

    def test_reviewer_veto_or_failure(self):
        for result in [reply([]), RuntimeError("offline"), reply([{"i": -1}])]:
            self.llm.messages.create.side_effect = [reply([draft()]), result]
            bot.main()
            self.assertFalse(self.out)

    def test_balance(self):
        rows = [article(source="First") for _ in range(150)] + [article(source="Last")]
        chosen, payload = bot.candidates(rows, Clock.utcnow())
        self.assertEqual(len(chosen), len(json.loads(payload)))
        self.assertLessEqual(len(payload), 13000)
        self.assertIn("Last", {r["source"] for r in chosen})

    def test_dates(self):
        self.assertTrue(bot.fresh("Tue, 15 Dec 2026 16:30:00 +0100", Clock.utcnow()))
        self.assertFalse(bot.fresh("2026-12-15T15:29:59Z", Clock.utcnow()))

    def test_reviewer_old_event(self):
        self.rows = [article(description="Payward launched xStocks on December 11, 2026.")]
        vote = dict(i=0, time_quote="December 11, 2026", event_day="2026-12-11")
        self.llm.messages.create.side_effect = [reply([draft()]), reply([vote])]
        bot.main()
        self.assertFalse(self.out)

    def test_dates_localized(self):
        for quote in ("17. Dezember", "17 декабря", "today", "Thursday"):
            self.assertTrue(bot.matches_day(quote, "2026-12-17", Clock.utcnow()))
        self.assertFalse(bot.matches_day("December 17, 2025", "2026-12-17", Clock.utcnow()))

    def test_failed_send(self):
        with patch.object(bot, "send", return_value=False):
            bot.main()
        self.assertNotIn(bot.news_key(self.rows[0]["title"]), self.log)

    def test_status_and_cause(self):
        for body in ["Die SEC hat es genehmigt.", "Der Kurs stieg wegen der Aussage."]:
            self.assertFalse(bot.supported(draft(body=body), article()))

    def test_invalid_votes(self):
        good = verdict()[0]
        for data in ({}, [good, good], [good, {}], [dict(good, i=True)],
                     [dict(good, extra=1)], [dict(good, event_day="2026-02-31")]):
            with self.assertRaises(ValueError):
                bot.parse_verdicts(reply(data).content, 2)
        with self.assertRaises(ValueError):
            bot.parse_verdicts(reply([]).content * 2, 1)

    def test_invalid_selection(self):
        for value in ({}, [None], [draft(), draft()], [dict(draft(), index=True)],
                      [dict(draft(), index=-1)], [dict(draft(), url="https://wrong.invalid")],
                      [dict(draft(), emoji=None)], [dict(draft(), emoji="SEC")], [draft(body=" ")], [draft(body="<b>")]):
            with self.assertRaises(ValueError):
                bot.parse_selection(reply(value, "stories").content, 2, 2)
        for raw in ('[{"index":0,"index":0,"emoji":"📌","headline":"H","body":"B"}]',
                    '[] PRIVATE', '[] []', '~~~[]~~~'):
            with self.assertRaises(ValueError):
                bot.parse_selection([SimpleNamespace(type="text", text=raw)], 2, 2)

    def test_receipts(self):
        for receipt in (None, {}, {"ok": False, "result": {"message_id": 3}},
                        *({"ok": True, "result": {"message_id": i}} for i in (None, True, 0, -1, "1"))):
            with patch.object(bot, "requests") as net:
                net.post.return_value.json.return_value = receipt
                self.assertFalse(self.real_send("offline"))
                net.post.assert_called_once()

    def test_timestamp_boundary(self):
        now = Clock(2026, 12, 30, 17, 42)
        for quote, day, expected in [
            ("2026-12-29T00:42:00+07:00", "28", "accepted"),
            ("2026-12-29T00:41:59+07:00", "28", "outside_48h"),
            ("2026-12-28", "28", "outside_48h"),
            ("2026-12-29", "29", "accepted"),
            ("2026-12-29 at 18:30", "29", "ambiguous_clock"),
            ("2026-12-29 at 18:30 CET", "30", "date_mismatch"),
            ("2026-12-30 at 18:30 CET", "30", "after_publication"),
            ("2026-12-29 at 23:15 EST", "30", "accepted"),
            ("2026-12-29 at 23:15+14:59", "29", "invalid_offset"),
            ("2026-12-11 at 11:22 UTC", "11", "outside_48h"),
        ]:
            with self.subTest(quote=quote):
                row = article(published="2026-12-30T17:00:00Z", article="Launched " + quote)
                vote = dict(event_day="2026-12-" + day, time_quote=quote)
                self.assertEqual(bot.evidence_status(row, vote, now), expected)
                vote["time_quote"] += "!"
                self.assertEqual(bot.evidence_status(row, vote, now), "not_literal")

    def test_partial_time(self):
        for full, fragment in [("2026-12-17T19:00:00Z", "2026-12-17"),
                               ("December 17, 2025", "December 17"),
                               ("19:00 UTC on December 17", "December 17"),
                               ("December 17 at 13:00 UTC+0200", "December 17 at 13:00 UTC")]:
            row = article(description=full)
            vote = dict(event_day="2026-12-17", time_quote=fragment)
            self.assertEqual(bot.evidence_status(row, vote, Clock.utcnow()), "partial_time")
        self.assertFalse(bot.matches_day("2026-12-11 and 2026-12-17", "2026-12-17", Clock.utcnow()))

    def test_berlin(self):
        for month, hour in [(12, 23), (7, 0)]:
            with patch.object(Clock, "utcnow", return_value=Clock(2026, month, 17, 22, 30)):
                self.assertEqual(bot.berlin_now().hour, hour)
                self.assertEqual(bot.mark_prices({})["__prices_date__"],
                                 f"2026-{month:02}-{17 if hour else 18}")

    def test_atom(self):
        xml = ('<feed xmlns="http://www.w3.org/2005/Atom">' +
               '<entry><title>Banco</title><link rel="self" href="https://example.org/self"/>'
               '<link href="https://example.org/b"/><updated>2026-12-17T14:00:00Z</updated>'
               '<summary>Banco anunciou</summary></entry>' * 10 + '</feed>')
        with patch.object(bot.requests, "get") as get:
            get.return_value.content = xml.encode()
            self.assertEqual(bot.fetch_rss("feed", "BCB", "bank", "pt"), [])
            get.return_value.content = xml.replace("updated", "published").encode()
            rows = bot.fetch_rss("feed", "BCB", "bank", "pt")
            self.assertEqual(len(rows), 10)
            self.assertEqual(rows[0]["url"], "https://example.org/b")
            self.assertEqual(rows[0]["description"], "Banco anunciou")

    def test_article_policy(self):
        from unittest.mock import MagicMock

        def response(status, body=b"", kind="text/plain"):
            ctx = MagicMock()
            obj = ctx.__enter__.return_value
            obj.status_code = status
            obj.headers = {"Content-Type": kind}
            obj.iter_content.return_value = [body]
            return ctx

        row = article(_feed="https://decrypt.co/feed", url="https://decrypt.co/123/news",
                      description="Payward launches xStocks")
        net = MagicMock()
        self.enterContext(patch.object(bot, "requests", net))
        get = net.Session.return_value.__enter__.return_value.get
        for link in ["https://decrypt.co.evil/123/news", "http://decrypt.co/123/news",
                     "https://decrypt.co/123/..", "https://decrypt.co/123/news?next=1"]:
            self.assertFalse(bot.article_text(dict(row, url=link), float("inf")))
        self.assertFalse(bot.article_text(row, 0))
        get.assert_not_called()
        for status in [403, 429, 302]:
            get.side_effect = [response(status)]
            self.assertFalse(bot.article_text(row, float("inf")))
            self.assertEqual(get.call_count, 1)
            get.reset_mock()
        get.side_effect = [response(200, b"User-agent: *\nDisallow: /")]
        self.assertFalse(bot.article_text(row, float("inf")))
        self.assertEqual(get.call_count, 1)
        allow = b"User-agent: *\nAllow: /"
        for status, body in [(403, b""), (429, b""), (302, b""), (200, b"x"*512001)]:
            get.reset_mock()
            get.side_effect = [response(200, allow), response(status, body, "text/html")]
            self.assertFalse(bot.article_text(row, float("inf")))
            self.assertEqual(get.call_count, 2)
        page = (b"<article><header>Updated</header><p>Launch on December 17, 2026."
                b"<script>PRIVATE</script></p></article>")
        get.side_effect = [response(200, allow), response(200, page, "text/html")]
        self.rows = [row]
        bot.main()
        self.assertEqual(row["article"], "Launch on December 17, 2026.")
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        for call in self.llm.messages.create.call_args_list:
            self.assertIn(row["article"], call.kwargs["messages"][0]["content"])
        self.assertEqual(len(self.out), 1)

    def test_dispositions(self):
        for response, reason in [(reply([]), "model_omission"), (RuntimeError(), "request_failure"),
                                 (reply(verdict()), "accepted"), (None, "history")]:
            self.log.clear()
            self.out.clear()
            if response is None:
                self.log[bot.news_key(draft()["headline"])] = Clock.utcnow().isoformat()
            self.llm.messages.create.side_effect = [reply([draft()]), response]
            with patch("builtins.print") as log:
                bot.main()
            lines = [c.args[0] for c in log.call_args_list if c.args and
                     str(c.args[0]).startswith("[verification] index=")]
            self.assertEqual(lines, [f"[verification] index=0 reason={reason}"])
            self.assertEqual(len(self.out), int(reason == "accepted"))

    def test_editorial_entry(self):
        import contextlib
        import io
        from unittest.mock import mock_open

        def response(text, reason="end_turn"):
            return SimpleNamespace(stop_reason=reason, content=[SimpleNamespace(type="text", text=text)])

        xml = (b"<rss><channel><item><title>Payward launches xStocks</title>"
               b"<description>Payward launches xStocks.</description>"
               b'<content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/">'
               + b"details " * 160 + b"Payward launches xStocks on December 17, 2026.</content:encoded>"
               b"<link>https://example.org/a</link><pubDate>Thu, 17 Dec 2026 13:00:00 GMT"
               b"</pubDate></item></channel></rss>")
        good = reply(verdict())
        bad = response(json.dumps(verdict()) + " PRIVATE")
        story = reply([draft(body='Payward meldet den Start von "xStocks".')])
        broken = response(story.content[0].text.replace(chr(92) + '"', '"'))
        self.assertRaises(json.JSONDecodeError, json.loads, broken.content[0].text)
        cases = [
            ([story, bad, response("[] []")], "[verification] exhausted", 0),
            ([story, bad, good], "[verification] malformed attempt=1", 1),
            ([story, reply([dict(verdict()[0], time_quote="yesterday")])], "[verification] eligible=0", 0),
            ([story, good], "[telegram] confirmed message_id=42", 1),
            ([broken, broken], "[selection] exhausted", 0),
            ([broken, story, good], "[selection] malformed attempt=1", 1),
            ([broken, story, bad, good], "[verification] malformed attempt=1", 1),
            ([response(story.content[0].text + " PRIVATE"), broken], "[selection] exhausted", 0),
            ([reply([draft(body="Die SEC hat es genehmigt.")])], "[selection] eligible=0", 0),
            ([story, good], "[telegram] unconfirmed", 1),
        ]
        for stage, prefix in (("selection", []), ("verification", [story])):
            for result, label in [(reply([], "stories" if not prefix else "verdicts"), "valid_empty"),
                                  (response("PRIVATE", "refusal"), "refused"),
                                  (response("[]", "max_tokens"), "truncated"),
                                  (response("[]", None), "incomplete"),
                                  (RuntimeError("PRIVATE"), "request_error")]:
                cases.append((prefix + [result], f"[{stage}] {label}", 0))
        for responses, status, sends in cases:
            with self.subTest(status=status), contextlib.ExitStack() as stack:
                api, net = Mock(), Mock()
                net.get.side_effect = lambda url, **kw: Mock(
                    status_code=200, content=xml if url == "https://decrypt.co/feed" else b"<rss/>")
                create = api.Anthropic.return_value.messages.create
                create.side_effect = responses
                confirmed = sends and status != "[telegram] unconfirmed"
                net.post.return_value.json.return_value = {
                    "ok": True, "result": {"message_id": 42} if confirmed else {}}
                stack.enter_context(patch.dict(os.environ, env, clear=True))
                stack.enter_context(patch.dict(sys.modules, {"requests": net, "anthropic": api}))
                stack.enter_context(patch("datetime.datetime", Clock))
                stack.enter_context(patch("time.sleep"))
                stack.enter_context(patch("os.path.exists", return_value=True))
                files = mock_open(read_data='{"__prices_date__":"2026-12-17"}')
                stack.enter_context(patch("builtins.open", files))
                log = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                runpy.run_path("crypto_news_bot.py", run_name="__main__")
                self.assertEqual(create.call_count, len(responses))
                self.assertEqual(net.post.call_count, sends)
                for call in create.call_args_list:
                    self.assertIn("December 17, 2026", call.kwargs["messages"][0]["content"])
                if sends:
                    self.assertIn('"xStocks"', net.post.call_args.kwargs["json"]["text"])
                    self.assertIn(f"confirmed_stories={int(confirmed)}", log.getvalue())
                if not confirmed:
                    self.assertNotIn("[telegram] confirmed", log.getvalue())
                if not sends:
                    files().write.assert_not_called()
                self.assertNotIn("PRIVATE", log.getvalue())
                self.assertIn(status, log.getvalue())

    def test_script_entry_offline(self):
        # Actual workflow entry with only stale RSS. No HTTP post method exists.
        xml = (b"<rss><channel><item><title>A very old publication on markets</title>"
               b"<link>https://example.org/old</link><pubDate>Sat, 01 Jan 2000 00:00:00 GMT"
               b"</pubDate></item></channel></rss>")
        http.get.return_value = Mock(status_code=200, content=xml)
        from unittest.mock import mock_open
        with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, modules), \
             patch("os.path.exists", return_value=True), patch("builtins.open", mock_open(read_data="{}")):
            runpy.run_path("crypto_news_bot.py", run_name="__main__")
        self.assertTrue(http.get.called)
        modules["anthropic"].Anthropic.return_value.messages.create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
