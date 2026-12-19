#!/usr/bin/env python3
"""
Synthetic OPT log generator for the MyKad Subsidy Log Analyzer.

Writes a fake log from a fuel station's outdoor payment terminals (OPT) in an
INVENTED format, plus an answer key that records what really happened in each
MyKad sale. The format copies the *kind* of structure real terminal logs have
(per-lane state machines, multi-line JSON messages, a three-step subsidy order,
key-press timing) but every name, field and code is made up for this project.
It is not any vendor's real format.

All personal data is fake: IC numbers use the unused place-of-birth code "00".

Usage:
    python generate_logs.py                     # 400 MyKad sales, seed 42
    python generate_logs.py --sales 1000 --seed 7
"""

import argparse
import csv
import json
import random
from datetime import datetime, timedelta
from pathlib import Path

LANE_OFFSET = 6           # lane number = pump number + 6 (lane 7 = pump 1)
PUMPS = 6
START = datetime(2026, 3, 2, 6, 0, 0)
SUBSIDISED_UNIT = 199     # sen per litre with the subsidy (example value)
STANDARD_UNIT = 260       # sen per litre without it (example value)

# scenario -> (weight, expected status, expected cause of leaving the MyKad prompt)
SCENARIOS = {
    "APPLIED":                (55, "OK",         "none"),
    "APPLIED_AFTER_RETRY":    (8,  "OK",         "none"),
    "SKIPPED_FAST":           (7,  "NO SUBSIDY", "key"),      # reflex key press < 1.5 s
    "SKIPPED_SLOW":           (4,  "NO SUBSIDY", "key"),
    "READ_FAIL_THEN_CONFIRM": (6,  "NO SUBSIDY", "key"),
    "TIMEOUT_RELEASE":        (4,  "NO SUBSIDY", "timeout"),
    "TIMEOUT_CANCEL":         (3,  "CANCELLED",  "timeout"),
    "ABORT_KEY":              (4,  "CANCELLED",  "key"),
    "FLEET":                  (5,  "NO MYKAD",   "none"),
    "SUBSIDY_HOST_ERROR":      (4,  "NO SUBSIDY", "none"),
}
LOG_ENDS_EARLY = ("CHECK", "none")   # one sale at the very end is cut off


def fake_ic(rng):
    birth = datetime(1960, 1, 1) + timedelta(days=rng.randint(0, 16000))
    return f"{birth:%y%m%d}-00-{rng.randint(0, 9999):04d}"


def stamp(t):
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}"


class Lane:
    """Writes the log entries of one lane (one pump), in time order."""

    def __init__(self, rng, lane, t):
        self.rng, self.lane, self.t = rng, lane, t
        self.blocks = []                                   # (time, entry text)
        self.seq = {"sale": rng.randint(100, 900), "settle": rng.randint(100, 900)}
        self.state = {"sale": None, "settle": None}
        self.msg = rng.randint(1000, 5000)

    def wait(self, a, b):
        self.t += timedelta(seconds=self.rng.uniform(a, b))

    def write(self, comp, msg, level="INFO", body=None):
        head = f"{stamp(self.t)} | {level:<5} | LANE-{self.lane:02d} | {comp} | {msg}"
        self.blocks.append((self.t, "\n".join([head] + (body or []))))
        written = self.t
        self.t += timedelta(milliseconds=self.rng.randint(2, 30))
        return written

    def goto(self, name, machine="sale", rc=0):
        """Leave the current state and enter a new one. Returns the enter time."""
        prev = self.state[machine]
        if prev:
            self.write(f"FLOW.{machine}", f"<< {prev[0]} [seq {prev[1]}] rc={rc}")
        self.seq[machine] += 1
        self.state[machine] = (name, self.seq[machine])
        return self.write(f"FLOW.{machine}", f">> {name} [seq {self.seq[machine]}]")

    def send(self, screen, body):
        self.msg += 1
        self.write("OPT-IO", f"send msg#{self.msg} screen={screen}",
                   body=json.dumps(body, indent=2).split("\n"))
        return self.msg

    def reply(self, num, body, level="INFO"):
        self.write("OPT-IO", f"reply msg#{num}", level=level, body=[json.dumps(body)])


# ---------------------------------------------------------------------------
# Building blocks of a sale
# ---------------------------------------------------------------------------
IDENT_PROMPT = {"screenId": 2041, "waitSec": 30,
                "reader": {"mode": "INSERT", "chipCheck": True},
                "buttons": [False, True, False, False]}
NO_KEYS = {"result": 0, "confirmKey": False, "abortKey": False, "fnKey": None}


def prompt(w):
    """Show the MyKad prompt. Returns (enter time, message number)."""
    entered = w.goto("IdentPrompt")
    w.wait(0.05, 0.3)
    return entered, w.send("IDENT_PROMPT", IDENT_PROMPT)


def read_pass(w, num, ic):
    w.wait(3, 8)
    w.reply(num, dict(NO_KEYS, card={"source": "INSERTED", "chipFound": True,
                                     "verdict": "PASS", "idNo": ic}))
    w.wait(0.2, 0.8)
    w.goto("IdentReadOkEject")
    w.wait(1, 3)


def read_fail(w, num, last=False):
    w.wait(3, 8)
    kind = w.rng.choice(["NODATA", "SWIPED", "NOCHIP"])
    card = {"NODATA": {"source": "INSERTED", "chipFound": True, "verdict": "NODATA"},
            "SWIPED": {"source": "SWIPED", "chipFound": False, "verdict": "NODATA"},
            "NOCHIP": {"source": "INSERTED", "chipFound": False, "verdict": "NODATA"}}[kind]
    w.reply(num, dict(NO_KEYS, card=card))
    w.wait(0.2, 0.8)
    w.goto("IdentReadFailedEject", rc=7)
    w.wait(1, 2)
    w.goto("ShowIdentUnreadable" if last else "ShowIdentInvalid")
    w.wait(2, 4)


def subsidy_reserve_commit(w, ic):
    w.goto("SubsidyLookup")
    w.wait(0.5, 2)
    w.write("SUBSIDY", f"reserve OK ref=SUB-{w.rng.randint(10**7, 10**8 - 1)} id={ic}")
    w.wait(0.3, 1)
    w.write("SUBSIDY", f"commit OK ref=SUB-{w.rng.randint(10**7, 10**8 - 1)}")
    w.wait(0.2, 0.8)


def release(w, amount, subsidised):
    w.goto("ReleasePump")
    w.wait(0.05, 0.3)
    unit = SUBSIDISED_UNIT if subsidised else STANDARD_UNIT
    body = ["  status: GRANTED (00)", f"  grade 1 unit={unit} limit={amount:.2f}"]
    w.write("PUMP", f"pump release request pump={w.lane - LANE_OFFSET}", body=body)
    w.write("PUMP", f"pump release request pump={w.lane - LANE_OFFSET}", body=body)  # echo, ~20 ms later
    if not subsidised:
        w.write("PUMP", "released at standard price (all grades)")
    w.wait(0.5, 2)
    w.goto("Fuelling")
    w.wait(20, 90)
    w.write("PUMP", f"fuelling complete litres={amount * 100 / unit:.2f}")
    w.goto("SaleComplete")
    w.wait(0.5, 2)
    if subsidised:
        w.write("SUBSIDY", f"settle OK ref=SUB-{w.rng.randint(10**7, 10**8 - 1)}")
        w.wait(0.2, 1)
    w.goto("Idle")


def cancel(w):
    w.goto("CancelSale")
    w.wait(1, 3)
    w.goto("Idle")


def noise(w):
    """Lines a real log has that have nothing to do with the sale."""
    r = w.rng.random()
    if r < 0.15:
        w.goto("BatchUpload", machine="settle")
        w.wait(1, 4)
        w.goto("SettleIdle", machine="settle")
    elif r < 0.35:
        w.write("SUBSIDY", "no queued offline subsidy")


TEST_PANS = {  # well-known public test card numbers (they pass the Luhn check but belong to no one)
    "VISA": "4111111111111111",
    "MASTERCARD": "5555555555554444",
    "MYDEBIT": "4012888888881881",
    "FLEET": "6011000990139424",
}


def sale(w, scenario, rng):
    """Write one complete sale. Returns the answer key row."""
    amount = float(rng.choice([20, 30, 40, 50, 60, 80, 100]))
    ic = fake_ic(rng)
    fleet = scenario == "FLEET"

    # payment card first, then pre-authorisation
    w.goto("PayCardScreen")
    w.wait(0.05, 0.3)
    n = w.send("PAY_PROMPT", {"screenId": 1010, "waitSec": 60,
                              "reader": {"mode": "INSERT", "chipCheck": True},
                              "buttons": [False, False, False, False]})
    w.wait(3, 10)
    scheme = "FLEET" if fleet else rng.choice(["VISA", "MASTERCARD", "MYDEBIT"])
    # card numbers are the networks' published TEST numbers, never real cards; the analyzer masks them on load
    w.reply(n, dict(NO_KEYS, card={"source": "INSERTED", "chipFound": True,
                                   "verdict": "PASS", "scheme": scheme, "pan": TEST_PANS[scheme]}))
    w.wait(0.2, 1)
    w.goto("PreauthWait")
    w.wait(1, 3)
    w.write("PAY", f"preauth approved amount={amount:.2f} rrn={rng.randint(10**11, 10**12 - 1)} stan={n % 1000000:06d}")
    w.wait(0.2, 0.8)

    start, num = prompt(w)

    if scenario == "APPLIED":
        read_pass(w, num, ic)
        subsidy_reserve_commit(w, ic)
        release(w, amount, True)

    elif scenario == "APPLIED_AFTER_RETRY":
        for _ in range(rng.randint(1, 2)):
            read_fail(w, num)
            _, num = prompt(w)
        read_pass(w, num, ic)
        subsidy_reserve_commit(w, ic)
        release(w, amount, True)

    elif scenario in ("SKIPPED_FAST", "SKIPPED_SLOW"):
        if scenario == "SKIPPED_FAST":
            w.wait(0.3, 1.3)
        else:
            w.wait(2.5, 12)
        w.reply(num, dict(NO_KEYS, fnKey=2))
        w.wait(0.1, 0.4)
        release(w, amount, False)

    elif scenario == "READ_FAIL_THEN_CONFIRM":
        tries = rng.randint(1, 3)
        for i in range(tries):
            read_fail(w, num, last=(i == tries - 1))
            _, num = prompt(w)
        w.wait(1, 5)
        w.reply(num, dict(NO_KEYS, confirmKey=True))
        w.wait(0.1, 0.4)
        release(w, amount, False)

    elif scenario in ("TIMEOUT_RELEASE", "TIMEOUT_CANCEL"):
        w.wait(30, 30.5)
        w.write("OPT-IO", f"reply msg#{num} timed out (no response body)", level="WARN")
        w.reply(num, {"result": 2})
        w.wait(0.2, 1)
        if scenario == "TIMEOUT_RELEASE":
            release(w, amount, False)
        else:
            cancel(w)

    elif scenario == "ABORT_KEY":
        w.wait(2, 8)
        w.reply(num, dict(NO_KEYS, abortKey=True))
        w.wait(0.2, 0.8)
        cancel(w)

    elif scenario == "FLEET":
        w.wait(0.2, 0.6)
        w.write("SUBSIDY", "ident step bypassed: fleet card")
        w.wait(0.2, 0.6)
        release(w, amount, False)

    elif scenario == "SUBSIDY_HOST_ERROR":
        read_pass(w, num, ic)
        w.goto("SubsidyLookup")
        w.wait(5, 10)
        w.write("SUBSIDY", "reserve failed: subsidy host unreachable (code 503)", level="ERROR")
        w.wait(0.5, 1)
        release(w, amount, False)

    elif scenario == "LOG_ENDS_EARLY":
        read_pass(w, num, ic)
        subsidy_reserve_commit(w, ic)      # the log section ends here

    expected_status, expected_cause = (SCENARIOS[scenario][1:] if scenario in SCENARIOS
                                       else LOG_ENDS_EARLY)
    return {"lane": w.lane, "pump": w.lane - LANE_OFFSET, "start": stamp(start),
            "scenario": scenario, "expected_status": expected_status,
            "expected_cause": expected_cause}


def main():
    ap = argparse.ArgumentParser(description="Generate a fake OPT log in the invented format.")
    ap.add_argument("--sales", type=int, default=400, help="number of MyKad sales")
    ap.add_argument("--seed", type=int, default=42, help="same seed = same data")
    ap.add_argument("--out", default="data")
    args = ap.parse_args()

    rng = random.Random(args.seed)
    lanes = {p + LANE_OFFSET: Lane(rng, p + LANE_OFFSET, START + timedelta(seconds=rng.randint(0, 120)))
             for p in range(1, PUMPS + 1)}
    for w in lanes.values():
        w.goto("Idle")
        w.goto("SettleIdle", machine="settle")

    names = list(SCENARIOS)
    weights = [SCENARIOS[s][0] for s in names]
    key = []
    for _ in range(args.sales):
        w = min(lanes.values(), key=lambda x: x.t)        # next free pump gets the next customer
        noise(w)
        key.append(sale(w, rng.choices(names, weights=weights)[0], rng))
        w.wait(30, 300)

    # The log section ends while one more sale is still in progress: start it
    # just before the last line of the other lanes, so it is the last thing logged.
    last_line = max(b[0] for x in lanes.values() for b in x.blocks)
    w = min(lanes.values(), key=lambda x: x.t)
    w.t = max(w.t, last_line - timedelta(seconds=10))
    key.append(sale(w, "LOG_ENDS_EARLY", rng))
    end = w.t

    heartbeats = []
    t = START
    while t < end:
        heartbeats.append((t, f"{stamp(t)} | INFO  | ---- | SYS | heartbeat ok"))
        t += timedelta(minutes=5)

    blocks = sorted(heartbeats + [b for x in lanes.values() for b in x.blocks], key=lambda b: b[0])
    out = Path(args.out)
    (out / "logs").mkdir(parents=True, exist_ok=True)
    log_path = out / "logs" / "opt_site_demo.log"
    log_path.write_text("\n".join(text for _, text in blocks) + "\n", encoding="utf-8")

    key.sort(key=lambda r: r["start"])
    with open(out / "answer_key.csv", "w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=list(key[0]))
        wr.writeheader()
        wr.writerows(key)

    lines = sum(text.count("\n") + 1 for _, text in blocks)
    print(f"{len(key)} MyKad sales on {PUMPS} pumps, {lines:,} log lines, seed {args.seed}")
    print(f"  {log_path}\n  {out / 'answer_key.csv'}")
    for s in names + ["LOG_ENDS_EARLY"]:
        print(f"  {s:<24} {sum(r['scenario'] == s for r in key)}")


if __name__ == "__main__":
    main()
