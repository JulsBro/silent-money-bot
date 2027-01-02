"""Offline regression tests. No external packages, credentials or real HTTP."""
import json
import os
import runpy
import delivery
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
    return [{"i": 0, "german": True, "event_day": "2026-12-17", "time_quote": "December 17, 2026"}]


def reply(value, key="verdicts"):
    if isinstance(value, list) and value and isinstance(value[0], dict) and "index" in value[0]:
        key = "stories"
    value = {key: value}
    return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(value))])


def sandbox_ledger(clock):
    ledger = delivery.Ledger(clock, dict(day=clock().date().isoformat(), used=0, confirmed=0, market=False, batch="fixture", held={},
                                         weekly=False, history=delivery.digest({})), Mock())
    ledger.history = lambda fallback: fallback()
    return ledger


class TestMarket(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(delivery, "open_ledger", side_effect=sandbox_ledger))
        from datetime import timezone
        self.ts = int(Clock.utcnow().replace(tzinfo=timezone.utc).timestamp()) - 180
        self.global_data = dict(updated_at=self.ts, total_market_cap={"usd": 3.42e12},
                                market_cap_change_percentage_24h_usd=1.2, total_volume={"usd": 98.5e9},
                                market_cap_percentage={"btc": 57.4, "usdt": 6.25})
        self.prices = {k: dict(usd=v, usd_24h_change=c, last_updated_at=self.ts)
                       for k, v, c in [("bitcoin", 90000, 1), ("ethereum", 3100, -2),
                                       ("solana", 141, 0), ("pax-gold", 3900, None)]}
        self.net = Mock()
        self.net.get.side_effect = self.get
        self.net.post.return_value.json.return_value = {"ok": True, "result": {"message_id": 41}}
        self.enterContext(patch.dict(os.environ, dict(env, GITHUB_EVENT_NAME="schedule"), clear=True))
        self.enterContext(patch.multiple(bot, requests=self.net, datetime=Clock, time=Mock(), save_log=Mock()))

    def get(self, url, **kwargs):
        response = Mock(status_code=200, content=b"<rss/>")
        if url == "https://api.coingecko.com/api/v3/global":
            response.json.return_value = {"data": self.global_data}
        elif url == "https://api.coingecko.com/api/v3/simple/price":
            response.json.return_value = self.prices
        return response

    def test_snapshot(self):
        text, observation = bot.fetch_market_snapshot({})
        self.assertEqual(observation, {"timestamp": self.ts, "share": 6.25})
        for fragment in ["CoinGecko", "3,42 Bio. USD", "+1,20 %", "98,50 Mrd. USD",
                         "BTC-Dominanz  57,40 %", "USDT-Dominanz  6,25 %", "90.000,00 USD",
                         "ETH  3.100,00 USD", "SOL  141,00 USD", "Gold (PAXG)  3.900,00 USD"]:
            self.assertIn(fragment, text)
        self.assertNotIn("Prozentpunkte", text)
        self.assertNotIn("Nachrichten folgen", text)
        self.assertNotIn("USDT.D", text)
        self.assertEqual(self.net.get.call_count, 2)

    def test_mobile_layout(self):
        sections = bot.fetch_market_snapshot({})[0].split("\n\n")
        self.assertEqual(len(sections), 4)
        self.assertIn("17.12.2026 · 16:27 CET · CoinGecko", sections[0])
        self.assertTrue(sections[1].startswith("<b>USDT-Dominanz"))
        self.assertIn("\nBTC-Dominanz", sections[1])
        self.assertIn("(+1,20 %) in 24 Std.", sections[2])
        self.assertEqual([line.split()[0] for line in sections[3].splitlines()[1:]],
                         ["BTC", "ETH", "SOL", "Gold"])

    def test_comparison(self):
        previous = {"timestamp": self.ts - 30 * 3600, "share": 6.55}
        log = {"__prices_date__": "2026-12-16", "__usdt_snapshot__": previous}
        text, _ = bot.fetch_market_snapshot(log)
        self.assertIn("-0,30 Prozentpunkte\nseit 16.12.2026, 10:27 CET", text)
        for invalid in [None, {}, dict(previous, share=True), dict(previous, timestamp=self.ts),
                        dict(previous, timestamp=self.ts - 10 * 86400)]:
            log["__usdt_snapshot__"] = invalid
            self.assertNotIn("Prozentpunkte", bot.fetch_market_snapshot(log)[0])

    def test_missing_or_malformed(self):
        self.global_data.update(total_volume=None, market_cap_percentage={"usdt": float("nan")},
                                market_cap_change_percentage_24h_usd=False)
        self.prices["bitcoin"]["usd_24h_change"] = None
        self.prices["ethereum"]["last_updated_at"] -= 7200
        self.prices["solana"]["usd"] = float("inf")
        del self.prices["pax-gold"]
        text, observation = bot.fetch_market_snapshot({})
        self.assertIsNone(observation)
        for fragment in ["Dominanz", "24 Std.", "ETH", "SOL", "Gold", "nan", "inf"]:
            self.assertNotIn(fragment, text)
        self.assertIn("BTC  90.000,00 USD", text)

    def test_invalid_global(self):
        for invalid in [None, {}, dict(self.global_data, updated_at=self.ts - 7200),
                        dict(self.global_data, updated_at=self.ts + 7200),
                        dict(self.global_data, total_market_cap={"usd": 0})]:
            self.global_data = invalid
            bot.market_candidate({}, sandbox_ledger(bot.berlin_now))
        self.net.get.side_effect = RuntimeError("private")
        bot.market_candidate({}, sandbox_ledger(bot.berlin_now))
        self.net.post.assert_not_called()

    def test_global_only_when_prices_fail(self):
        self.net.get.side_effect = [self.get("https://api.coingecko.com/api/v3/global"),
                                    RuntimeError("offline")]
        text, _ = bot.fetch_market_snapshot({})
        self.assertIn("USDT-Dominanz", text)
        self.assertNotIn("PAXG", text)
        self.assertNotIn("0,00 USD", text)

    def test_rejected_story_still_allows_market(self):
        api = Mock()
        api.messages.create.side_effect = [reply([draft()]), reply([])]
        log = {}
        with patch.multiple(bot, load_log=lambda: {}, save_log=log.update,
                            fetch_all=lambda: [article()], client=api):
            bot.main()
        self.net.post.assert_called_once()
        self.assertIn("USDT-Dominanz", self.net.post.call_args.kwargs["json"]["text"])
        self.assertEqual(log["__prices_date__"], "2026-12-17")
        self.assertNotIn(bot.news_key(draft()["headline"]), log)
        self.assertEqual(api.messages.create.call_count, 2)

    def test_backup_marker(self):
        from unittest.mock import mock_open
        gist = {"__recent_titles__": ["headline"]}
        backup = {"__prices_date__": "2026-12-17", "__recent_titles__": ["older"]}
        self.net.get.side_effect = None
        self.net.get.return_value.json.return_value = {
            "files": {"silent_money_log.json": {"content": json.dumps(gist)}}}
        with patch.multiple(bot, GIST_TOKEN="offline", GIST_ID="offline"), \
                patch("os.path.exists", return_value=True), patch("builtins.open", mock_open(
                    read_data=json.dumps(backup))):
            log = bot.load_log()
        self.assertEqual(log["__recent_titles__"], ["headline"])
        bot.market_candidate(log, sandbox_ledger(bot.berlin_now))
        self.net.post.assert_not_called()

    def test_ambiguous_market_does_not_discard_verified_story(self):
        log = {}
        self.net.post.return_value.json.side_effect = [
            {"ok": True, "result": {}}, {"ok": True, "result": {"message_id": 7}},
            {"ok": True, "result": {"message_id": 8}}]
        api = Mock()
        api.messages.create.side_effect = [reply([draft()]), reply(verdict())]
        with patch.multiple(bot, load_log=lambda: dict(log), save_log=log.update,
                            fetch_all=lambda: [article()], client=api):
            bot.main()
            self.assertNotIn("__usdt_snapshot__", log)
            self.assertNotIn("__prices_date__", log)
            self.assertIn(bot.news_key(draft()["headline"]), log)
            self.assertEqual(self.net.post.call_count, 2)

    def test_weekly_and_manual(self):
        with patch.multiple(bot, load_log=lambda: {}, fetch_all=lambda: []):
            with patch.object(Clock, "utcnow", return_value=Clock(2026, 12, 20, 18)):
                bot.main()
            with patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch"):
                bot.main()
        self.net.get.assert_not_called()
        self.net.post.assert_not_called()

    def test_workflow_entry_market_only(self):
        from unittest.mock import mock_open
        api = Mock()
        state = {}
        for success in (False, True, True):
            self.net.post.reset_mock()
            self.net.post.return_value.json.return_value = {
                "ok": True, "result": {"message_id": 123} if success else {}}
            files = mock_open(read_data=json.dumps(state))
            with patch.dict(sys.modules, {"requests": self.net, "anthropic": api}), \
                    patch("datetime.datetime", Clock), patch("time.sleep"), \
                    patch("os.path.exists", return_value=True), patch("builtins.open", files):
                runpy.run_path("crypto_news_bot.py", run_name="__main__")
            if state:
                self.net.post.assert_not_called()
                files().write.assert_not_called()
                continue
            self.net.post.assert_called_once()
            text = self.net.post.call_args.kwargs["json"]["text"]
            self.assertIn("USDT-Dominanz", text)
            self.assertNotIn("Nachrichten", text)
            if not success:
                files().write.assert_not_called()
                continue
            state = json.loads("".join(call.args[0] for call in files().write.call_args_list))
            self.assertEqual(state["__prices_date__"], "2026-12-17")
            self.assertEqual(state["__usdt_snapshot__"]["timestamp"], self.ts)
        api.Anthropic.return_value.messages.create.assert_not_called()


class TestDigest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(delivery, "open_ledger", side_effect=sandbox_ledger))
        self.real_send = bot.send
        self.log = {}
        self.out = []
        self.rows = [article()]
        self.llm = Mock()
        self.llm.with_options.return_value = self.llm
        self.llm.messages.create.side_effect = [reply([draft()]), reply(verdict())]
        self.enterContext(patch.multiple(
            bot, datetime=Clock, client=self.llm, fetch_all=lambda: self.rows,
            send=lambda msg: self.out.append(msg) or True,
            load_log=lambda: dict(self.log), save_log=self.log.update,
            prices_shown_today=lambda log: True, time=Mock()))

    def test_german_names(self):
        self.assertTrue(bot.german_draft("New York prüft den RAISE Act",
                                         "Die Debatte zum RAISE Act findet in New York statt."))

    def test_proper_names_and_verbs(self):
        for headline in ["Securities and Exchange Commission untersucht Coinbase",
                         "Bitcoin durchbricht Kursmarke", "Ethereum überholt Solana",
                         "BlackRock beantragt Bitcoin-ETF", "Coinbase integriert Lightning Network"]:
            self.assertTrue(bot.german_draft(headline, "Die Börse nennt weitere Einzelheiten."))
        self.assertTrue(bot.german_draft("Die SEC ermittelt",
                                        "Die Securities and Exchange Commission untersucht Coinbase."))

    def test_repair_index_and_batch(self):
        rows = [article(), article("Other", url="https://example.org/b"), article("Third")]
        first = draft("Payward launches xStocks")
        third = dict(first, index=2)
        second = dict(draft(), index=1)
        for result in [reply([second]), reply([draft(), draft()]), RuntimeError("offline")]:
            self.llm.messages.create.reset_mock()
            self.llm.messages.create.side_effect = [result]
            repaired = bot.repair_selection([first, second, third], rows, '[{"i":0},{"i":1},{"i":2}]')
            self.assertEqual(repaired, [second])
            self.llm.messages.create.assert_called_once()

    def test_repair_long_and_history(self):
        self.log[bot.news_key(draft()["headline"])] = Clock.utcnow().isoformat()
        self.llm.messages.create.side_effect = [reply([draft(body="Die Börse meldet es. " * 30)]),
                                                reply([draft()])]
        bot.main()
        self.assertEqual(self.llm.messages.create.call_count, 2)
        self.assertFalse(self.out)

    def test_repair_preserves_source_and_duplicates(self):
        rows = [article("Other"), article("Payward launches xStocks", url="https://example.org/b")]
        self.llm.messages.create.side_effect = [
            reply([draft(), dict(draft("Payward launches xStocks"), index=1)]),
            reply([dict(draft(), index=1)])]
        result = bot.summarize(rows, [])
        self.assertEqual([row["index"] for row in result], [0])
        self.llm.messages.create.side_effect = [
            reply([dict(draft("Payward launches xStocks"), index=1)]),
            reply([dict(draft(), index=1)])]
        item, = bot.summarize(rows, [])
        self.assertEqual(item["index"], 1)
        self.assertEqual(item["url"], rows[1]["url"])
        self.assertEqual(item["_raw_title"], rows[1]["title"])

    def test_longer_german_and_original_link(self):
        text = ("Die Behörde veröffentlichte den Bericht am 17. Dezember. "
                "Die Angaben betreffen Bitcoin und Ethereum. "
                "Der Bericht nennt mehrere Anbieter. "
                "Die Aufsicht erläutert die einzelnen Schritte.")
        self.assertTrue(bot.german_draft("Die Behörde veröffentlicht Bericht", text))
        self.assertFalse(bot.german_draft("Die Behörde veröffentlicht Bericht", text + "a"*500 + "."))
        self.assertTrue(bot.source_link("https://www.sec.gov/newsroom/press-releases/test"))
        self.assertFalse(bot.source_link("https://www.cryptopanic.com/news/123"))

    def test_dates_and_priority(self):
        text = "x " * 700 + "Issued on December 17, 2026. " + "y " * 700
        newer = article("Latest", description="Undated event", published="2026-12-17T14:00:00Z")
        dated = article("Statement", description=text)
        rows, payload = bot.candidates([newer, dated], Clock.utcnow())
        self.assertIs(rows[0], dated)
        excerpt = json.loads(payload)[0]["desc"]
        self.assertIn("Issued on December 17, 2026.", excerpt)
        self.assertIn(excerpt, text)
        self.assertEqual(bot.evidence_status(dated, verdict()[0], Clock.utcnow()), "accepted")
        self.assertEqual(bot.evidence_status(newer, verdict()[0], Clock.utcnow()), "not_literal")
        old = article(description="Issued on December 11, 2026.")
        vote = dict(verdict()[0], event_day="2026-12-11", time_quote="December 11, 2026")
        self.assertEqual(bot.evidence_status(old, vote, Clock.utcnow()), "outside_48h")

    def test_reserves_same_batch(self):
        self.rows = [article("Test " + name, url="https://example.org/" + name)
                     for name in ("Alpha", "Beta", "Gamma", "Delta", "Sigma", "Theta", "Lambda")]
        stories = [dict(draft(row["title"] + " meldet Gewinne"), index=i)
                   for i, row in enumerate(self.rows)]
        votes = [dict(verdict()[0], i=i) for i in range(7)]
        for rejected in (0, 2):
            self.log.clear()
            self.out.clear()
            self.llm.messages.create.reset_mock()
            self.llm.messages.create.side_effect = [reply(stories), reply(votes[rejected:])]
            bot.main()
            self.assertEqual(len(self.out), 5)
            self.assertIn(stories[rejected]["headline"], self.out[0])
            self.assertEqual(self.llm.messages.create.call_count, 2)

    def test_language_and_layout(self):
        for value in [draft("Payward will launch xStocks"), draft("Payward launches xStocks"), draft(body="Payward launches xStocks."),
                      draft(body="Payward meldet den Start. Trading begins today."),
                      draft(body="Die Firma launches xStocks."), draft(body="Es ist soweit. " * 5),
                      draft(body="Die Firma\nmeldet den Start."), draft("Die Firma " + "a"*90)]:
            self.assertFalse(bot.german_draft(value["headline"], value["body"]))

    def test_language_verdict_required(self):
        schema = bot.output_format("verification")["schema"]["properties"]["verdicts"]["items"]
        self.assertIn("german", schema["required"])
        self.assertEqual(schema["properties"]["german"], {"type": "boolean"})
        vote = verdict()[0]
        del vote["german"]
        for value in [vote, dict(vote, german="true"), dict(vote, german=1)]:
            with self.assertRaises(ValueError):
                bot.parse_verdicts(reply([value]).content, 1)

    def test_html(self):
        self.rows = [article(source="A & B <test>", url="https://example.org/a?a=1&b=2",
                             title="A & B launches xStocks")]
        self.llm.messages.create.side_effect = [
            reply([draft("A & B startet xStocks", "A & B meldet den Start.")]), reply(verdict())]
        bot.main()
        self.assertEqual(self.out, ['📌 <b>A &amp; B startet xStocks</b>\n\n'
                                    'A &amp; B meldet den Start.\n\n'
                                    'Quelle · <a href="https://example.org/a?a=1&amp;b=2">'
                                    'A &amp; B &lt;test&gt;</a>'])

    def test_unsafe_link(self):
        for url in ['javascript:alert(1)', 'https://x/"onclick', 'https://a@b/', '//example.org',
                    'https://cryptopanic.com/news/123', 'https://news.google.com/rss/articles/a']:
            self.assertFalse(bot.source_link(url))
        self.rows = [article(url="javascript:alert(1)")]
        bot.main()
        self.assertFalse(self.out)
        self.assertFalse(self.log)

    def test_fresh_and_retry(self):
        bot.main()
        self.assertEqual(self.out, ['📌 <b>Payward startet xStocks</b>\n\n'
                                    'Payward meldet den Start von xStocks.\n\n'
                                    'Quelle · <a href="https://example.org/a">Payward</a>'])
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

    def test_new_development_across_sources(self):
        headline = "ExampleNet unterbricht Auszahlungen"
        self.log.update(bot.mark_sent([dict(headline=headline, _raw_title="ExampleNet pauses payouts",
                                       url="https://example.org/pause")], {"__recent_titles__": [headline]}))
        self.rows = [article("ExampleNet resumes payouts", url="https://example.org/resume",
                             description="ExampleNet resumed payouts on December 17, 2026.")]
        update = draft("ExampleNet erlaubt wieder Auszahlungen",
                       "Die Plattform hat die Auszahlungen am 17. Dezember 2026 wieder aufgenommen.")
        self.llm.messages.create.side_effect = [reply([update]), reply(verdict())]
        bot.main()
        self.assertEqual(len(self.out), 1)
        review = self.llm.messages.create.call_args.kwargs["messages"][0]["content"]
        for token in [headline, update["body"], "https://example.org/resume", "Original des Sprechers"]:
            self.assertIn(token, review)
        self.rows = [article("Payouts restart", url="https://example.org/reprint")]
        self.llm.messages.create.side_effect = [reply([update])]
        bot.main()
        self.assertEqual(len(self.out), 1)
        self.assertEqual(self.llm.messages.create.call_count, 3)

    def test_hearing(self):
        self.rows = [article("Drake urges Tornado Cash withdrawals",
                             description="Drake warned of a technical risk on December 17, 2026.")]
        self.llm.messages.create.side_effect = [
            reply([draft("Drake warnt vor Tornado Cash", "Drake warnt wegen einer Anhörung.")]), reply(verdict())]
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
        vote = dict(i=0, german=True, time_quote="December 11, 2026", event_day="2026-12-11")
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

    def test_history_window(self):
        times = {"boundary": "2026-12-14T15:30:00", "expired": "2026-12-14T15:29:59",
                 "offset": "2026-12-14T16:30:00+01:00", "broken": "unknown"}
        log = {bot.news_key(k): v for k, v in times.items()}
        log.update(__recent_titles__=[*times, "undated", None], __prices_date__="2026-12-17")
        cleaned = bot.clean_log(log)
        self.assertEqual(cleaned["__recent_titles__"], ["boundary", "offset"])
        self.assertEqual(cleaned["__prices_date__"], "2026-12-17")
        self.assertNotIn(bot.news_key("expired"), cleaned)
        self.assertNotIn(bot.news_key("undated"), cleaned)

    def test_expired_history_does_not_override_event_gate(self):
        headline = draft()["headline"]
        self.log.update(__recent_titles__=[headline])
        self.log[bot.news_key(headline)] = "2026-12-11T10:00:00"
        old = dict(i=0, german=True, time_quote="December 11, 2026", event_day="2026-12-11")
        self.rows = [article(description="Payward launched xStocks on December 11, 2026.")]
        self.llm.messages.create.side_effect = [reply([draft()]), reply([old]),
                                                reply([draft()]), reply(verdict())]
        bot.main()
        self.assertFalse(self.out)
        self.rows = [article()]
        bot.main()
        self.assertEqual(len(self.out), 1)
        self.rows = [article("Exchange reports another milestone", url="https://example.org/b")]
        self.llm.messages.create.side_effect = [reply([draft()])]
        bot.main()
        self.assertEqual(len(self.out), 1)
        self.assertEqual(self.llm.messages.create.call_count, 5)

    def test_hidden_evidence(self):
        for attr in ["hidden", 'HIDDEN="false"', 'style="color: red; DISPLAY: none !important;"']:
            for feed in [True, False]:
                with self.subTest(attr=attr, feed=feed):
                    html = (f"<article><div {attr}><div><p>Launch on December 17, 2026.</p></div>"
                            "<p>Still hidden.</p></div><p>Visible sentence.</p>"
                            "<div><p hidden>Invisible</p><p aria-hidden='true'>Public.</p></div></article>")
                    text = bot.visible_text(html, feed)
                    self.assertEqual(text, "Visible sentence. Public.")
                    row = article(description=text)
                    self.assertEqual(bot.evidence_status(row, verdict()[0], Clock.utcnow()), "not_literal")
                    row["description"] = bot.visible_text(
                        "<article><p><img hidden>Launch on December 17, 2026.</p></article>", feed)
                    self.assertEqual(bot.evidence_status(row, verdict()[0], Clock.utcnow()), "accepted")
        for tag in bot.ArticleText.EXCLUDE:
            self.assertEqual(bot.visible_text(f"<{tag}>secret</{tag}>public", True), "public")

    def test_feed_hidden_markup(self):
        with patch.object(bot.requests, "get") as get:
            for markup in ['<div hidden="hidden"><p>PRIVATE</p></div><p>Visible</p>',
                           '<![CDATA[<div hidden><p>PRIVATE</p></div><p>Visible</p>]]>']:
                get.return_value.content = (
                    '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Title</title>'
                    '<link href="https://example.org/"/><published>2026-12-17T11:00:00Z</published>'
                    f'<content>{markup}</content></entry></feed>').encode()
                rows = bot.fetch_rss("feed", "Source", "bank", "en")
                self.assertEqual(rows[0]["description"], "Visible")

    def test_article_admission(self):
        row = article(_feed="https://decrypt.co/feed", url="https://decrypt.co/123/news")
        bad = dict(row, url=row["url"] + "?id=PRIVATE")
        with patch.object(bot, "article_text", return_value="text" * 400) as fetch, \
                patch("builtins.print") as log:
            chosen, _ = bot.candidates([bad, row, article()], Clock.utcnow())
            fetch.assert_called_once()
            self.assertIs(fetch.call_args.args[0], row)
            self.assertIn(row, chosen)
            log.assert_any_call("[article] stage=candidates reason=url_ineligible count=1")
            log.assert_any_call("[article] stage=candidates reason=feed_ineligible count=1")
            log.assert_any_call("[article] stage=candidates reason=selection_input count=1")
            self.assertNotIn("PRIVATE", str(log.call_args_list))
            chosen, _ = bot.candidates([dict(row)], Clock.utcnow(), budget=400)
            self.assertFalse(chosen)
            log.assert_any_call("[article] stage=candidates reason=budget_excluded count=1")
            self.rows = [row]
            self.llm.messages.create.side_effect = [reply([], "stories")]
            bot.main()
            log.assert_any_call("[article] stage=verification admitted=0 excluded=1")
            self.assertFalse(self.out)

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
        for result, label in [
            (response(200, b"<p>PRIVATE paywall</p>", "text/html"), "publisher reason=policy"),
            (response(200, b"<article><p hidden>PRIVATE</p></article>", "text/html"), "parse reason=empty"),
            (response(200, b"PRIVATE", "application/json"), "publisher reason=headers"),
            (response(200, b"x"*512001, "text/html"), "publisher reason=size"),
            (response(429), "publisher reason=http_429"),
            (RuntimeError("PRIVATE"), "publisher reason=exception"),
        ]:
            get.side_effect = [response(200, allow), result]
            with patch("builtins.print") as log:
                self.assertFalse(bot.article_text(row, float("inf")))
                self.assertIn(label, str(log.call_args_list))
                self.assertNotIn("PRIVATE", str(log.call_args_list))
        with patch("builtins.print") as log:
            self.assertFalse(bot.article_text(row, 0))
            self.assertIn("robots reason=deadline", str(log.call_args_list))
            get.side_effect = [response(200, b"User-agent: *\nDisallow: /")]
            self.assertFalse(bot.article_text(row, float("inf")))
            self.assertIn("robots reason=policy", str(log.call_args_list))
        page = (b"<article><header>Updated</header><p>Launch on December 17, 2026."
                b"<script>PRIVATE</script></p></article>")
        get.side_effect = [response(200, allow), response(200, page, "text/html")]
        self.rows = [row]
        with patch("builtins.print") as log:
            bot.main()
            log.assert_any_call("[article] stage=verification admitted=1 excluded=0")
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

    def test_script_hidden_date_no_send(self):
        from unittest.mock import mock_open
        xml = (b"<rss><channel><item><title>Payward launches xStocks</title>"
               b"<description><![CDATA[<div hidden><p>Launch on December 17, 2026.</p></div>"
               b"<p>Payward launches xStocks.</p>]]></description>"
               b"<link>https://example.org/a</link><pubDate>Thu, 17 Dec 2026 13:00:00 GMT"
               b"</pubDate></item></channel></rss>")
        api, net = Mock(), Mock()
        net.get.side_effect = lambda url, **kw: Mock(
            status_code=200, content=xml if url == "https://decrypt.co/feed" else b"<rss/>")
        create = api.Anthropic.return_value.messages.create
        create.side_effect = [reply([draft()]), reply(verdict())]
        files = mock_open(read_data='{"__prices_date__":"2026-12-17"}')
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.dict(sys.modules, {"requests": net, "anthropic": api}))
        self.enterContext(patch("datetime.datetime", Clock))
        self.enterContext(patch("time.sleep"))
        self.enterContext(patch("os.path.exists", return_value=True))
        self.enterContext(patch("builtins.open", files))
        log = self.enterContext(patch("builtins.print"))
        runpy.run_path("crypto_news_bot.py", run_name="__main__")
        self.assertEqual(create.call_count, 2)
        for call in create.call_args_list:
            self.assertNotIn("December 17, 2026", call.kwargs["messages"][0]["content"])
        log.assert_any_call("[verification] index=0 reason=not_literal")
        net.post.assert_not_called()
        files().write.assert_not_called()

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
        story = reply([draft(body='Payward hat "xStocks" am 17. Dezember 2026 gestartet.')])
        broken = response(story.content[0].text.replace(chr(92) + '"', '"'))
        self.assertRaises(json.JSONDecodeError, json.loads, broken.content[0].text)
        english = reply([draft("Payward launches xStocks", "Payward launches xStocks.")])
        cases = [
            ([english, story, good], "[telegram] confirmed message_id=42", 1),
            ([english, story, reply([dict(verdict()[0], german=False)])], "reason=language", 0),
            ([english, story, reply([dict(verdict()[0], time_quote="today")])], "reason=not_literal", 0),
            ([english, broken], "[repair] exhausted", 0),
            ([english, english], "reason=language_or_layout", 0),
            ([english, reply([draft(body="Die SEC hat es genehmigt.")])], "reason=unsupported", 0),
            ([reply([draft("New York RAISE Act AI regulation in effect January 1")])],
             "reason=language_or_layout", 0),
            ([reply([draft(body="Die Firma meldet den Start. Trading begins today.")]), reply([], "stories")],
             "reason=language_or_layout", 0),
            ([story, reply([dict(verdict()[0], german=False)])], "reason=language", 0),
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
                instance = api.Anthropic.return_value
                instance.with_options.return_value = instance
                create = instance.messages.create
                create.side_effect = responses
                confirmed = sends and status != "[telegram] unconfirmed"
                net.post.return_value.json.return_value = {
                    "ok": True, "result": {"message_id": 42} if confirmed else {}}
                stack.enter_context(patch.dict(os.environ, env, clear=True))
                stack.enter_context(patch.dict(sys.modules, {"requests": net, "anthropic": api}))
                stack.enter_context(patch("datetime.datetime", Clock))
                stack.enter_context(patch("time.sleep"))
                stack.enter_context(patch("os.path.exists", return_value=True))
                files = mock_open(read_data=json.dumps({
                    "__prices_date__": "2026-12-17",
                    "__recent_titles__": ["EXPIRED", "UNDATED", "RECENT"],
                    bot.news_key("EXPIRED"): "2026-12-11T10:00:00",
                    bot.news_key("RECENT"): "2026-12-16T10:00:00"}))
                stack.enter_context(patch("builtins.open", files))
                log = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                runpy.run_path("crypto_news_bot.py", run_name="__main__")
                self.assertEqual(create.call_count, len(responses))
                self.assertLessEqual(instance.with_options.call_count, 1)
                if instance.with_options.called:
                    instance.with_options.assert_called_once_with(max_retries=0, timeout=30)
                self.assertEqual(net.post.call_count, sends)
                for call in create.call_args_list:
                    prompt = call.kwargs["messages"][0]["content"]
                    self.assertIn("December 17, 2026", prompt)
                    if "draft_title" not in prompt:
                        self.assertIn("- RECENT", prompt)
                    self.assertNotIn("EXPIRED", prompt)
                    self.assertNotIn("UNDATED", prompt)
                if sends:
                    self.assertEqual(net.post.call_args.kwargs["json"]["link_preview_options"],
                                     {"is_disabled": True})
                    body = 'Payward hat "xStocks" am 17. Dezember 2026 gestartet.'
                    prompt = create.call_args.kwargs["messages"][0]["content"]
                    self.assertIn(json.dumps(body), prompt)
                    self.assertIn("Payward launches xStocks on December 17, 2026.", prompt)
                    self.assertIn("Payward startet xStocks", prompt)
                    self.assertEqual(net.post.call_args.kwargs["json"]["text"],
                                     f'📌 <b>Payward startet xStocks</b>\n\n{body}\n\n'
                                     'Quelle · <a href="https://example.org/a">Decrypt</a>')
                    self.assertIn(f"confirmed_stories={int(confirmed)}", log.getvalue())
                if not confirmed:
                    self.assertNotIn("[telegram] confirmed", log.getvalue())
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



class TestDelivery(unittest.TestCase):
    def setUp(self):
        self.now = Clock(2026, 12, 17, 16, 30, tzinfo=BERLIN)
        self.log = {}
        self.state = dict(day="2026-12-17", used=0, confirmed=0, market=False, batch="fixture", held={}, weekly=False,
                          history=delivery.digest(self.log))
        self.writes = []

    def store(self, state, history=None):
        self.state = dict(state)
        if history is not None:
            self.log = json.loads(json.dumps(history))
        self.writes.append(dict(state))

    def reopen(self):
        return delivery.Ledger(lambda: self.now, self.state, self.store)

    def test_limit_across_restarts(self):
        for n in range(5):
            ledger = self.reopen()
            special = ["market"] if n == 0 else ["weekly"] if n == 4 else []
            keys = [{f"story-{n}-{i}"} for i in range(5 - len(special))]
            self.assertTrue(ledger.reserve(special + ["story"] * len(keys), keys))
            ledger.finish(self.log, 5)
        self.assertFalse(self.reopen().reserve(["story"], [{"other"}]))
        self.assertEqual(len(self.writes), 10)
        self.assertEqual(self.state["used"], 25)
        self.now = Clock(2026, 12, 18, 0, 1, tzinfo=BERLIN)
        self.assertTrue(self.reopen().reserve(["market"], []))
        self.assertEqual(self.state["used"], 1)

    def test_midnight_and_dst(self):
        self.now = Clock(2026, 12, 17, 23, 59, tzinfo=BERLIN)
        self.assertFalse(self.reopen().reserve(["story"], [{"a"}]))
        self.state.update(day="2026-10-25", used=24)
        self.now = Clock(2026, 10, 25, 2, 30, tzinfo=BERLIN, fold=0)
        ledger = self.reopen()
        self.assertTrue(ledger.reserve(["story"], [{"a"}]))
        ledger.finish(self.log, 1)
        self.now = self.now.replace(fold=1)
        self.assertFalse(self.reopen().reserve(["story"], [{"b"}]))

    def test_crash_and_day_change(self):
        ledger = self.reopen()
        self.assertTrue(ledger.reserve(["market", "story"], [{"title", "url"}]))
        self.assertFalse(self.reopen().reserve(["market"], []))
        self.assertEqual(self.reopen().available(), 23)
        self.assertFalse(self.reopen().reserve(["story"], [{"url"}]))
        self.assertTrue(self.reopen().reserve(["story"], [{"new"}]))
        self.now = self.now.replace(day=18)
        self.assertEqual(self.reopen().available(), 25)
        self.assertFalse(self.reopen().reserve(["story"], [{"title"}]))
        self.now = self.now.replace(day=21)
        self.assertTrue(self.reopen().reserve(["story"], [{"title"}]))

    def test_partial_receipts_and_restart(self):
        self.state.update(used=2, confirmed=2, market=True)
        ledger = self.reopen()
        self.assertEqual(ledger.available(), 23)
        self.assertTrue(ledger.reserve(["story"] * 2, [{"a"}, {"b"}]))
        ledger.finish(self.log, 1)
        self.assertEqual(self.state["confirmed"], 3)
        self.assertEqual(self.state["used"], 4)
        self.assertEqual(self.reopen().available(), 21)
        self.assertFalse(self.reopen().reserve(["story"], [{"b"}]))
        self.assertTrue(self.reopen().reserve(["story"], [{"c"}]))

    def test_ambiguous_reprint_then_unrelated_story(self):
        rows = [article()]
        api = Mock()
        api.messages.create.side_effect = [
            reply([draft()]), reply(verdict()),
            reply([draft("ExampleNet erweitert Angebot", "Die Plattform erweitert das Angebot.")]),
            reply(verdict())]
        with patch.object(delivery, "open_ledger", side_effect=lambda _: self.reopen()), \
                patch.object(delivery, "git", side_effect=lambda *_: json.dumps(self.log)), \
                patch.multiple(bot, datetime=Clock, time=Mock(), client=api, save_log=Mock(),
                               fetch_all=lambda: rows), \
                patch.object(bot, "send", side_effect=[False, True]) as send:
            bot.main()
            self.assertEqual(self.state["confirmed"], 0)
            self.assertEqual(self.state["used"], 1)
            self.assertNotIn(bot.news_key(draft()["headline"]), self.log)
            rows[:] = [article("New title", url="https://example.org/a?utm_source=rss"),
                       article("Payward launches xStocks", url="https://example.org/reprint")]
            bot.main()
            self.assertEqual(api.messages.create.call_count, 2)
            self.assertEqual(len(self.writes), 2)
            rows[:] = [article("ExampleNet expands services", url="https://example.org/b",
                               description="ExampleNet expanded services on December 17, 2026.")]
            bot.main()
            self.assertEqual(send.call_count, 2)
            self.assertIn("ExampleNet", send.call_args.args[0])
            self.assertEqual(self.state["used"], 2)
            self.assertEqual(self.state["confirmed"], 1)
            self.assertEqual(len(self.writes), 4)

    def test_corrupt_counter(self):
        for n in (True, -1, 26, "1", None):
            self.state["used"] = n
            with self.assertRaises(RuntimeError):
                self.reopen()
        self.state = {}
        with self.assertRaises(RuntimeError):
            self.reopen()

    def test_backup_must_match_checkpoint(self):
        ledger = self.reopen()
        with patch.object(delivery, "git", return_value="bad JSON"):
            self.assertEqual(ledger.history(lambda: {}), {})
            with self.assertRaises(RuntimeError):
                ledger.history(lambda: {"outdated": True})
        with patch.object(delivery, "git", return_value='{"stale": true}'):
            with self.assertRaises(RuntimeError):
                ledger.history(lambda: {})

    def test_no_send_on_write_conflict(self):
        ledger = self.reopen()
        ledger.store = Mock(side_effect=RuntimeError("conflict"))
        with patch.object(bot, "fetch_market_snapshot", return_value=("market", None)), \
                patch.object(delivery, "open_ledger", return_value=ledger), \
                patch.object(delivery, "git", return_value="{}"), \
                patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"), \
                patch.multiple(bot, berlin_now=lambda: self.now, fetch_all=lambda: []), \
                patch.object(bot, "send") as send, self.assertRaises(RuntimeError):
            bot.main()
        send.assert_not_called()
        ledger.store.assert_called_once()

    def test_concurrent_reservations(self):
        left, right = self.reopen(), self.reopen()

        def compare_and_swap(state):
            if self.state["used"]:
                self.assertNotEqual(self.state["batch"], state["batch"])
                raise RuntimeError("non-fast-forward")
            self.store(state)

        left.store = right.store = compare_and_swap
        self.assertTrue(left.reserve(["story"], [{"key"}]))
        with self.assertRaises(RuntimeError):
            right.reserve(["story"], [{"key"}])
        self.assertEqual(self.state["used"], 1)

    def test_failure_after_send_does_not_lock_other_news(self):
        ledger = self.reopen()
        ledger.reserve(["story"], [{"a"}])
        ledger.store = Mock(side_effect=RuntimeError("storage"))
        with self.assertRaises(RuntimeError):
            ledger.finish({"title": "confirmed"}, 1)
        self.assertFalse(self.reopen().reserve(["story"], [{"a"}]))
        self.assertTrue(self.reopen().reserve(["story"], [{"b"}]))

    def test_workflow_market_restarts_at_24(self):
        self.state.update(used=24)
        net = Mock()
        net.get.return_value.json.return_value = {"data": {
            "total_market_cap": {"usd": 123456}, "updated_at": int(self.now.timestamp())}}
        net.post.return_value.json.return_value = {"ok": True, "result": {"message_id": 42}}
        def read(*args):
            self.assertEqual(args[0], "show")
            return json.dumps(self.state if args[1].endswith(delivery.STATE) else self.log)
        def post(*args, **kwargs):
            self.assertTrue(self.state["market"])
            self.assertEqual(self.state["used"], 25)
            self.assertFalse(kwargs["allow_redirects"])
            return net.post.return_value
        net.post.side_effect = post
        runtime = dict(env, GITHUB_ACTIONS="true", GITHUB_REPOSITORY="JulsBro/silent-money-bot",
                       GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="schedule")
        from unittest.mock import mock_open
        with patch.dict(os.environ, runtime, clear=True), patch("datetime.datetime", Clock), \
                patch.dict(sys.modules, {"requests": net, "anthropic": Mock()}), \
                patch.object(delivery, "git", side_effect=read), patch("time.sleep"), \
                patch.object(delivery, "publish", side_effect=self.store), patch("builtins.open", mock_open()):
            for _ in range(2):
                runpy.run_path("crypto_news_bot.py", run_name="__main__")
        net.post.assert_called_once()
        self.assertEqual(self.log["__prices_date__"], "2026-12-17")
        self.assertEqual(self.state["confirmed"], 1)

    def test_sunday_header_and_story(self):
        self.now = Clock(2026, 12, 20, 19, 0, tzinfo=BERLIN)
        for start in (23, 24):
            self.state.update(day="2026-12-20", used=start, weekly=False, held={}, history=delivery.digest({}))
            ledger = self.reopen()
            with patch.object(delivery, "open_ledger", return_value=ledger), \
                    patch.object(delivery, "git", return_value="{}"), \
                    patch.multiple(bot, berlin_now=lambda: self.now, time=Mock(), save_log=Mock(),
                                   fetch_all=lambda: [article()], summarize=Mock(return_value=[
                                       dict(draft(), url="https://example.org/a",
                                            source_name="Payward", _source=article())]),
                                   self_check_duplicates=lambda rows, _: rows), \
                    patch.object(bot, "send", return_value=True) as send:
                bot.main()
            self.assertEqual(send.call_count, 25 - start)
            self.assertEqual(self.state["weekly"], start == 23)
            self.assertIn("Payward", send.call_args.args[0])
            self.assertEqual(self.state["used"], 25)

    def test_local_priority_and_privacy(self):
        rows = [article("Unrelated", source="B"), article("ExampleNet protocol", source="C"),
                article("Release", source="A", url="https://www.sec.gov/newsroom/release")]
        with patch.dict(os.environ, EDITORIAL_TOPICS="ExampleNet,PrivateSyntheticAlias"), \
                patch.object(bot, "datetime", Clock), patch.object(bot, "request_array", return_value=[]) as req, \
                patch("builtins.print") as output:
            chosen, payload = bot.candidates(rows, Clock.utcnow())
            bot.summarize(rows, [])
        self.assertEqual([r["source"] for r in chosen], ["A", "C", "B"])
        self.assertNotIn("PrivateSyntheticAlias", payload + str(output.call_args_list) + str(req.call_args))
        self.assertFalse(bot.editorial_priority(article("ExampleNetwork"), ["ExampleNet"])[1])

    def test_wrong_branch(self):
        with patch.dict(os.environ, GITHUB_REF="refs/heads/topic"), self.assertRaises(RuntimeError):
            delivery.open_ledger(lambda: self.now)


if __name__ == "__main__":
    unittest.main()
