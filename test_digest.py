"""Offline regression tests. No external packages, credentials or real HTTP."""
import json
import os
import runpy
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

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
    return dict(headline=headline, index=0, body=body, emoji="📌", url="https://wrong.invalid")


def verdict():
    return [{"i": 0, "event_day": "2026-12-17", "time_quote": "December 17, 2026"}]


def reply(value):
    return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(value))])


class TestDigest(unittest.TestCase):
    def setUp(self):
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
