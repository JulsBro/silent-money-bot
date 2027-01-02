"""Single-writer Telegram budget. The protected path is always the current main checkout."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4
from datetime import date

STATE = "delivery_state.json"
LOG = "sent_news_log.json"
LIMIT = 25


def digest(log):
    return hashlib.sha256(json.dumps(log, sort_keys=True).encode()).hexdigest()


def git(*args):
    result = subprocess.run(["git", *args], capture_output=True, timeout=30, check=True)
    return result.stdout.decode().strip()


def publish(state, history=None):
    # Never pull, force, rebase or retry on a conflict or ambiguous result.
    paths = [STATE]
    if history is not None:
        paths.append(LOG)
        Path(LOG).write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf8")
    Path(STATE).write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf8")
    git("commit", "--only", "-m", "Delivery checkpoint [skip ci]", "--", *paths)
    git("push", "origin", "HEAD:refs/heads/main")
    if git("ls-remote", "origin", "refs/heads/main").split() != [git("rev-parse", "HEAD"), "refs/heads/main"]:
        raise RuntimeError("Delivery checkpoint not confirmed")


def open_ledger(clock):
    if (os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("GITHUB_REF") != "refs/heads/main"
            or os.getenv("GITHUB_REPOSITORY") != "JulsBro/silent-money-bot"):
        raise RuntimeError("Delivery requires main workflow")
    return Ledger(clock, json.loads(git("show", "HEAD:" + STATE)), publish)


class Ledger:
    def __init__(self, clock, state, store):
        self.clock, self.store = clock, store
        self.day = clock().date().isoformat()
        if (not isinstance(state, dict) or set(state) != {
                "day", "used", "confirmed", "batch", "history", "weekly", "market", "held"}
                or type(state["used"]) is not int or type(state["confirmed"]) is not int
                or not 0 <= state["confirmed"] <= state["used"] <= LIMIT
                or type(state["weekly"]) is not bool or type(state["market"]) is not bool
                or state["weekly"] + state["market"] > state["used"]
                or not isinstance(state["batch"], str) or not state["batch"]
                or not isinstance(state["held"], dict)
                or any(not key or type(expiry) is not int or expiry < 1
                       for key, expiry in state["held"].items())
                or date.fromisoformat(state["day"]).isoformat() != state["day"]
                or state["day"] > self.day):
            raise RuntimeError("Corrupt ledger. Reconcile before sending")
        self.state = dict(state)
        if state["day"] < self.day:
            self.state.update(day=self.day, used=0, confirmed=0, weekly=False, market=False)
        self.state["held"] = {key: expiry for key, expiry in state["held"].items()
                              if expiry >= clock().timestamp()}
        self.planned = 0

    def history(self, fallback):
        try:
            log = json.loads(git("show", "HEAD:" + LOG))
        except (ValueError, subprocess.SubprocessError):
            log = fallback()
        if not isinstance(log, dict) or digest(log) != self.state["history"]:
            raise RuntimeError("History mismatch")
        return log

    def in_window(self):
        now = self.clock()
        return now.date().isoformat() == self.day and not (now.hour == 23 and now.minute >= 55)

    def available(self):
        return LIMIT - self.state["used"] if self.in_window() and not self.planned else 0

    def reserve(self, kinds, keys):
        # A single atomic reservation. Never refund ambiguous or unused slots.
        if (not kinds or len(kinds) > self.available() or set(kinds) - {"market", "weekly", "story"}
                or any(kinds.count(k) + self.state[k] > 1 for k in ("market", "weekly"))
                or len(keys) != kinds.count("story")):
            return False
        held = dict(self.state["held"])
        expiry = int(self.clock().timestamp()) + 72 * 3600 + 15 * 60
        for group in keys:
            if not group or held.keys() & group:
                return False
            held.update(dict.fromkeys(group, expiry))
        self.planned = len(kinds)
        self.state.update(used=self.state["used"] + self.planned, batch=uuid4().hex, held=held,
                          market=self.state["market"] or "market" in kinds,
                          weekly=self.state["weekly"] or "weekly" in kinds)
        self.store(dict(self.state))
        return True

    def finish(self, log, confirmed):
        if not self.planned or not 0 <= confirmed <= self.planned:
            raise RuntimeError("Receipt outside reservation")
        updated = dict(self.state, confirmed=self.state["confirmed"] + confirmed,
                       history=digest(log), batch=self.state["batch"] + "-closed")
        self.store(updated, log)
        self.state = updated
        self.planned = 0
