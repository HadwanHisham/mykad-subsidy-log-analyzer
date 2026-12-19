#!/usr/bin/env python3
"""
analyzer.py - find the MyKad / subsidy / pump release / error evidence in an OPT log.

Portfolio edition: reads the invented demo log format produced by generate_logs.py.
(The original tool was written for a real vendor's log format, which is confidential.)

Usage:
    python analyzer.py data/logs/opt_site_demo.log                 list MyKad transactions, then pick one to inspect
    python analyzer.py LOG --pump 3                                only pump 3 (lane = pump + 6)
    python analyzer.py LOG --from 09:00 --to 10:00                 only that time window
    python analyzer.py LOG --show 16                               go straight to transaction #16 (no menu)
    python analyzer.py LOG --report                                full report (table + findings + timeline) saved to <name>.analysis.txt
    python analyzer.py LOG --list                                  list pump releases and exit
    python analyzer.py LOG --answer-key data/answer_key.csv        measure accuracy against the generator's answer key

For the selected transaction you get: the result (successful or not), WHY, and the log lines
(with line numbers in the log file) that show it. IC numbers are masked as soon as the file is read.

It flags evidence, it does not decide who is at fault.
"""
import argparse
import csv
import json
import re
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

LANE_OFFSET = 6        # lane number = pump number + 6 (lane 7 = pump 1); change with --lane-offset
QUIET_RCS = {0}        # return codes on routine transitions; hidden unless --all-states
FAST_KEY_SECONDS = 1.5 # a key press this soon after the prompt is flagged as a likely reflex press

TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}) \| (\w+)\s*\| ")
LANE_RE = re.compile(r"\| LANE-(\d+) \|")
STATE_RE = re.compile(r"FLOW\.(\w+) \| (>>|<<) (\w+) \[seq (\d+)\](?: rc=(\d+))?")
INTEREST = re.compile(r"ident|subsidy|release|invalid|unreadable|fail|declin|error|cancel|reject|complete|pay", re.I)
BAD_STATE = re.compile(r"fail|invalid|unreadable|declin|error|reject", re.I)
SUBSIDY_RE = re.compile(r"subsidy", re.I)
ERROR_RE = re.compile(r"\b(error|exception|declin\w*|reject\w*|fail\w*|timed out|unreachable)\b", re.I)
SUBSIDY_OK_RE = re.compile(r"\| SUBSIDY \| (reserve|commit|settle) OK", re.I)
NOISE_RE = re.compile(r"no queued offline subsidy")
SCRUB_RE = re.compile(r"\b(ref|rrn|stan|traceId)=\S+", re.I)  # transaction references, hidden in output
IC_RE = re.compile(r"\b\d{6}-\d{2}-(\d{4})\b")                # MyKad IC number
PAN_RE = re.compile(r"(?<![\d-])\d{13,19}(?![\d-])")          # possible card number (checked with Luhn)
PREAUTH_AMT_RE = re.compile(r"preauth approved amount=([\d.]+)")

# The subsidy order has three steps; these map them to the sale fields.
SUBSIDY_STEPS = {"reserve": "create", "commit": "confirm", "settle": "finalize"}


# ---------------------------------------------------------------------------------------------
#  Reading and masking
# ---------------------------------------------------------------------------------------------
def luhn_ok(digits):
    """Card numbers end with a Luhn check digit; this avoids masking ordinary long numbers."""
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def mask_private(text):
    """Mask IC numbers and card numbers, keeping the last 4 digits. Returns (text, {"IC": n, "card": n})."""
    text, n_ic = IC_RE.subn(r"XXXXXX-XX-\1", text)
    n_card = 0

    def card(m):
        nonlocal n_card
        s = m.group(0)
        if not luhn_ok(s):
            return s
        n_card += 1
        return "*" * (len(s) - 4) + s[-4:]

    text = PAN_RE.sub(card, text)
    return text, {"IC": n_ic, "card": n_card}


def masked_text(counts):
    return f"{counts['IC']:,} IC numbers and {counts['card']:,} card numbers masked"


def load_lines(path):
    """Read a log file and mask IC and card numbers before anything else sees them. Returns (lines, counts)."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    text, counts = mask_private(text)
    lines = text.split("\n")  # same line numbering as a text editor
    if lines and lines[-1] == "":
        lines.pop()
    return lines, counts


class Entry:
    def __init__(self, ts, level, head, lineno):
        self.ts, self.level, self.head, self.lineno = ts, level, head, lineno
        self.extra = []

    @property
    def full(self):
        return "\n".join([self.head] + self.extra)

    @property
    def vt(self):
        """Lane number (named vt to match the original tool's 'virtual terminal')."""
        m = LANE_RE.search(self.head)
        return int(m.group(1)) if m else None


def parse(lines):
    """Group lines into entries: a line with a timestamp starts an entry, the lines after it belong to it."""
    entries, cur = [], None
    for n, line in enumerate(lines, 1):
        line = line.rstrip("\r\n")
        m = TS_RE.match(line)
        if m:
            ts = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S.%f")
            cur = Entry(ts, m.group(2), line, n)
            entries.append(cur)
        elif cur is None:
            cur = Entry(None, "", line, n)
            entries.append(cur)
        else:
            cur.extra.append(line)
    return entries


def fmt_ts(ts):
    return ts.strftime("%H:%M:%S.") + f"{ts.microsecond // 1000:03d}" if ts else "--:--:--.---"


def loads(s):
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return None


def scrub(text):
    return SCRUB_RE.sub(lambda m: m.group(1) + "=<hidden>", text)


def body_of(e):
    """The JSON body written on the lines after an OPT-IO entry."""
    return loads("\n".join(e.extra))


def describe_prompt(b):
    parts = [f"screen {b.get('screenId')}"]
    if "waitSec" in b:
        parts.append(f"timeout {b['waitSec']}s")
    rd = b.get("reader")
    if isinstance(rd, dict):
        parts.append(f"reader {rd.get('mode')}, chip check={rd.get('chipCheck')}")
    btn = [i + 1 for i, v in enumerate(b.get("buttons", [])) if v]
    if btn:
        parts.append(f"buttons enabled: {btn}")
    return ", ".join(parts)


def describe_reply(b):
    known = ("result", "confirmKey", "abortKey", "fnKey", "clearKey", "card")
    parts = [f"{k}={b[k]}" for k in known[:-1] if k in b and b[k] not in (None, False)]
    cd = b.get("card")
    if isinstance(cd, dict):
        card_keys = ("source", "chipFound", "verdict", "scheme")
        parts += [f"{k}={cd[k]}" for k in card_keys if k in cd]
        hidden = [k for k in cd if k not in card_keys]
        if hidden:
            parts.append("other card keys not shown: " + ",".join(hidden))
    hidden = [k for k in b if k not in known]
    if hidden:
        parts.append("other keys not shown: " + ",".join(hidden))
    return ", ".join(parts)


def new_sale(e, vt=None, amount=None):
    return dict(start=e.ts, start_line=e.lineno, vt=vt, amount=amount, fails=0, read_ok=False, create=False,
                confirm=False, finalize=False, auth=None, key=None, cancel=False, fleet=False, closed=False,
                prompts=0, end=None, end_line=None, ev=[], reads=[], keys=[])


def line_of(e, needle):
    """Real line number (in the log file) of the first line of this entry that contains `needle`."""
    if needle in e.head:
        return e.lineno
    for i, x in enumerate(e.extra, 1):
        if needle in x:
            return e.lineno + i
    return e.lineno


def note(sale, e, kind, text, line=None, mean=None):
    """Remember one piece of evidence (log line number + what it shows) for this sale."""
    sale["ev"].append(dict(kind=kind, line=line or e.lineno, ts=e.ts, text=text, mean=mean))


def key_desc(b):
    if b.get("confirmKey"):
        return "CONFIRM key"
    if b.get("fnKey") is not None:
        return f"function key {b['fnKey']}"
    if b.get("clearKey"):
        return "CLEAR key"
    if b.get("abortKey"):
        return "ABORT key"
    return None


def read_meaning(r):
    if str(r["accepted"]).upper() == "PASS":
        return "read accepted"
    if r["read_from"] == "SWIPED":
        return "not accepted (card was swiped, not inserted)"
    if r["chip"] is False:
        return "read failed (no chip detected)"
    if r["chip"]:
        return "read failed (chip detected, but no valid MyKad data returned)"
    return "not accepted"


def sale_outcome(s):
    if s["fleet"]:
        return " ", "no MyKad needed for this card (e.g. fleet card)"
    if s["cancel"] and not s["auth"]:
        return "?", "CANCELLED, never fuelled"
    if s["finalize"]:
        return "+", "SUBSIDY APPLIED (subsidy order settled)"
    if s["auth"] and not s["create"]:
        return "!", "FUELLED WITHOUT SUBSIDY (no subsidy order reserved)"
    if s["auth"]:
        return "?", "subsidy order reserved, settle not seen in this log section"
    return "?", "incomplete in this log section"


def analyze(entries, only_vt, all_states):
    events, findings, sales, ctx = [], [], [], {}

    def add(e, tag, msg, flag=" "):
        events.append((fmt_ts(e.ts), e.vt, tag, msg, flag))

    for e in entries:
        vt = e.vt
        if vt is None or (only_vt is not None and vt != only_vt):
            continue
        if NOISE_RE.search(e.head):
            continue
        c = ctx.setdefault(vt, dict(states={}, sends={}, card_results=[], card_seen=set(), last_card=None, pending_ok=None,
                                    sale=None, auth_sale=None, last_auth=None, subsidy_hits=0, amount=None))
        full = e.full
        pm = PREAUTH_AMT_RE.search(e.head)
        if pm:
            c["amount"] = pm.group(1)
            add(e, "INFO", f"pre-auth amount {pm.group(1)}")
            continue

        # --- prompt timed out ----------------------------------------------
        if "timed out" in e.head and "reply msg#" in e.head:
            if c["sale"] and not c["sale"]["closed"]:
                note(c["sale"], e, "timeout", "Log says the prompt reply timed out (no response body)")
            add(e, "TIMEOUT", "prompt reply timed out", "!")
            continue

        # --- state transitions -------------------------------------------
        sm = STATE_RE.search(e.head)
        if sm:
            machine, arrow, name, sid, rc = sm.groups()
            kind = "Enter" if arrow == ">>" else "Exit"
            label = f"{name} (seq {sid})"
            low = name.lower()
            wanted = all_states or INTEREST.search(name)
            if machine == "settle":
                continue  # runs in parallel with the fuel sale; would confuse the sale tracking
            if kind == "Enter":
                if c["states"].get(machine) != (name, sid):  # track each state machine separately
                    c["states"][machine] = (name, sid)
                    bad = bool(BAD_STATE.search(name))
                    if wanted:
                        add(e, "STATE", label, "!" if bad else " ")
                    sale, po = c["sale"], c["pending_ok"]
                    if low == "identprompt":
                        if sale is None or sale["closed"]:
                            sale = c["sale"] = new_sale(e, vt, c["amount"])
                            c["last_card"] = None
                            sales.append((vt, sale))
                        sale["prompts"] += 1
                        note(sale, e, "prompt", f"MyKad prompt shown (screen {sale['prompts']}, state 'IdentPrompt')")
                    elif sale and not sale["closed"]:
                        if low == "identreadfailedeject":
                            sale["fails"] += 1
                            note(sale, e, "readfail", "State 'IdentReadFailedEject'")
                        elif low == "identreadokeject":
                            sale["read_ok"] = True
                            note(sale, e, "readok", "State 'IdentReadOkEject'")
                        elif low == "cancelsale":
                            sale["cancel"], sale["closed"] = True, True
                            sale["end"], sale["end_line"] = e.ts, e.lineno
                            note(sale, e, "cancel", "Transaction cancelled (state 'CancelSale')")
                        elif low == "showidentinvalid":
                            note(sale, e, "invalid", "Terminal screen: 'ShowIdentInvalid'")
                        elif low == "showidentunreadable":
                            note(sale, e, "cannot", "Terminal screen: 'ShowIdentUnreadable'")
                        elif SUBSIDY_RE.search(name):
                            note(sale, e, "substep", f"Subsidy step: {name}")
                    if low == "releasepump":
                        if sale and not sale["closed"]:
                            sale["auth"], sale["key"], sale["closed"] = e.ts, (po["key"] if po else None), True
                            sale["end"], sale["end_line"] = e.ts, e.lineno
                            c["auth_sale"] = sale
                            note(sale, e, "auth", "Pump release started (state 'ReleasePump')")
                        if po:
                            card = c["last_card"] or "no MyKad read result seen"
                            fast = (" (very fast, likely reflex or buffered key)"
                                    if po["delta"] is not None and po["delta"] < FAST_KEY_SECONDS else "")
                            d = f"{po['delta']:.2f}s after the prompt" if po["delta"] is not None else "timing unknown"
                            findings.append(("!", f"Lane {vt}: pump release started right after {po['key']} press at "
                                                  f"{fmt_ts(e.ts)} ({d}){fast}. Last MyKad result before it: {card}."))
                            c["pending_ok"] = None
                    elif "ident" not in low:
                        c["pending_ok"] = None
            elif rc and int(rc) not in QUIET_RCS and wanted:
                add(e, "STATE-EXIT", f"{label} rc={rc}", "?")
            continue

        # --- subsidy order results / MyKad not needed -----------------------------
        m = SUBSIDY_OK_RE.search(e.head)
        if m:
            step = SUBSIDY_STEPS[m.group(1).lower()]
            if step == "finalize" and c["auth_sale"]:
                c["auth_sale"]["finalize"] = True
                note(c["auth_sale"], e, "suborder", f"Subsidy order {m.group(1)} OK")
            elif c["sale"] and step in ("create", "confirm"):
                c["sale"][step] = True
                note(c["sale"], e, "suborder", f"Subsidy order {m.group(1)} OK")
            add(e, "SUBSIDY", f"subsidy order {m.group(1)} OK", "+")
            continue
        if "ident step bypassed" in e.head:
            if c["sale"]:
                c["sale"]["fleet"] = True
                note(c["sale"], e, "fleet", "Log says 'ident step bypassed: fleet card'")
            add(e, "INFO", "MyKad not required for this card (fleet card)")
            continue
        if "released at standard price" in e.head:
            s2 = c["auth_sale"]
            if s2 and s2["auth"] and e.ts and (e.ts - s2["auth"]).total_seconds() < 5:
                note(s2, e, "allprod", "Log says 'released at standard price' (pump released without a subsidy order)")
            add(e, "NO-SUBSIDY?", "pump released at standard price (seen when the MyKad step was skipped)", "?")
            continue

        # --- request sent to the OPT --------------------------------------
        m = re.search(r"send msg#(\d+)", e.head)
        if m:
            num = m.group(1)
            c["sends"][num] = e.ts
            b = body_of(e)
            if isinstance(b, dict):
                add(e, "PROMPT", f"msg {num}: {describe_prompt(b)}")
            continue

        # --- reply from the OPT -------------------------------------------
        m = re.search(r"reply msg#(\d+)$", e.head)
        if m:
            num = m.group(1)
            b = body_of(e)
            sent = c["sends"].get(num)
            delta = (e.ts - sent).total_seconds() if (sent and e.ts) else None
            after = f" after {delta:.1f}s" if delta is not None else ""
            if isinstance(b, dict):
                flag = " "
                cd = b.get("card")
                sale_open = c["sale"] if (c["sale"] and not c["sale"]["closed"]) else None
                st = c["states"].get("sale")
                in_ident = bool(st) and "ident" in st[0].lower()
                if isinstance(cd, dict) and "verdict" in cd and in_ident:
                    # 'card' is also used for payment-card reads; only MyKad-step results are counted
                    val = str(cd["verdict"])
                    c["last_card"] = f"verdict={val}"
                    if num not in c["card_seen"]:
                        c["card_seen"].add(num)
                        c["card_results"].append(val)
                    flag = {"PASS": "+", "NODATA": "!"}.get(val.upper(), "?")
                    if sale_open:
                        rd = dict(accepted=val, read_from=cd.get("source"), chip=cd.get("chipFound"))
                        sale_open["reads"].append(rd)
                        bits = [f"verdict={val}"] + [f"{k}={str(cd[k]).lower() if isinstance(cd[k], bool) else cd[k]}"
                                                     for k in ("source", "chipFound") if k in cd]
                        note(sale_open, e, "read", "MyKad read result: " + ", ".join(bits),
                             e.lineno + 1, read_meaning(rd))
                kd = key_desc(b)
                if kd and sale_open:
                    ln = e.lineno + 1
                    sale_open["keys"].append(dict(desc=kd, line=ln, delta=delta))
                    note(sale_open, e, "key", f"Key press: {kd}" + (f" ({delta:.1f}s after the prompt was sent)" if delta is not None else ""), ln)
                if b.get("result") == 2 and sale_open:
                    note(sale_open, e, "timeoutreply", "Prompt reply result=2 (timeout)", e.lineno + 1)
                if b.get("confirmKey"):
                    c["pending_ok"] = {"delta": delta, "key": "CONFIRM key"}
                    flag = "?"
                elif b.get("fnKey") is not None:
                    c["pending_ok"] = {"delta": delta, "key": f"function key {b['fnKey']}"}
                    flag = "?"
                if b.get("abortKey"):
                    findings.append(("!", f"Lane {vt}: ABORT key pressed (msg {num}) at {fmt_ts(e.ts)}."))
                    flag = "!"
                add(e, "REPLY", f"msg {num}{after}: {describe_reply(b)}", flag)
            continue

        # --- pump release message (logged twice ~20ms apart per sale; show one) ------------
        if "pump release request" in e.head and "status:" in full:
            if c["last_auth"] and e.ts and (e.ts - c["last_auth"]).total_seconds() < 1:
                continue
            c["last_auth"] = e.ts
            rc = re.search(r"status: (\w+) \((\w+)\)", full)
            pump = re.search(r"pump=(\d+)", full)
            prices = re.findall(r"grade (\d+) unit=(\d+)", full)
            desc = f"response {rc.group(1)} ({rc.group(2)})" if rc else "response code not found"
            if pump:
                desc += f", pump {pump.group(1)}"
            if prices:
                desc += ", unit prices as logged: " + ", ".join(f"grade{g}={p}" for g, p in prices)
            add(e, "PUMP", desc, "+" if rc and rc.group(1).upper() == "GRANTED" else "?")
            continue

        # --- generic keywords (errors first, so a subsidy error is not filed as plain subsidy info) ---
        text = scrub(e.head.split(" | ", 4)[-1].strip())[:150]
        if e.level.upper() in ("ERROR", "WARN", "WARNING", "FATAL") or ERROR_RE.search(e.head):
            add(e, "ERROR?", text, "!")
            if c["sale"] and not c["sale"]["closed"]:
                note(c["sale"], e, "warn", f"Log {e.level.strip() or 'line'}: {text[:90]}")
        elif SUBSIDY_RE.search(e.head):
            c["subsidy_hits"] += 1
            add(e, "SUBSIDY", text, "?")

    # --- per-lane summary findings ----------------------------------------------
    for vt, c in ctx.items():
        if c["card_results"]:
            cnt = Counter(v.upper() for v in c["card_results"])
            vals = ", ".join(f"{k} x{n}" for k, n in cnt.items())
            flag = "!" if "NODATA" in cnt else "+"
            findings.insert(0, (flag, f"Lane {vt}: MyKad read results (verdict): {vals}. PASS = read accepted, "
                                      "NODATA = read failed (MyKad step only)."))
        mine = [s for v, s in sales if v == vt]
        if mine:
            cnt = Counter(sale_outcome(s)[1].split(" (")[0] for s in mine)
            findings.insert(1, (" ", f"Lane {vt}: {len(mine)} MyKad sale(s): " + "; ".join(f"{n} x {k}" for k, n in cnt.items()) + "."))
            for s in mine:
                if sale_outcome(s)[0] == "!":
                    k = f" after {s['key']}" if s["key"] else ""
                    findings.append(("!", f"Lane {vt}: sale at {fmt_ts(s['start'])} fuelled without a subsidy order{k} "
                                          f"(failed reads: {s['fails']})."))
    return events, findings, sales


def parse_t(s):
    for f in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, f).time()
        except ValueError:
            pass
    raise SystemExit(f"Bad time '{s}'. Use HH:MM or HH:MM:SS, for example 13:40")


def filter_window(entries, t_from, t_to):
    if not (t_from or t_to):
        return entries
    a = parse_t(t_from) if t_from else None
    b = parse_t(t_to) if t_to else None
    return [e for e in entries if e.ts and (a is None or e.ts.time() >= a) and (b is None or e.ts.time() <= b)]


def list_transactions(entries, only_vt):
    """One row per pump release, so you can spot the transaction by time / lane / pump."""
    last_bad, pre, last_row, rows = {}, {}, {}, []
    for e in entries:
        vt = e.vt
        if vt is None or e.ts is None or (only_vt is not None and vt != only_vt):
            continue
        full = e.full
        if "reply msg#" in e.head and re.search(r'"verdict":\s*"NODATA"', full):
            last_bad[vt] = e.ts
        m = PREAUTH_AMT_RE.search(e.head)
        if m:
            pre[vt] = m.group(1)
        if "pump release request" in e.head and "status:" in full:
            if vt in last_row and (e.ts - last_row[vt]).total_seconds() < 1:
                continue
            last_row[vt] = e.ts
            rc = re.search(r"status: (\w+)", full)
            pump = re.search(r"pump=(\d+)", full)
            bad = last_bad.get(vt)
            remark = "MyKad read NODATA in the 2 min before" if bad and (e.ts - bad).total_seconds() <= 120 else ""
            rows.append(f"  {fmt_ts(e.ts)}  Lane {vt:<3} pump {pump.group(1) if pump else vt - LANE_OFFSET:<3} "
                        f"{rc.group(1) if rc else '?':<10} preAuth {pre.get(vt, '?'):<8} {remark}")
    head = "PUMP RELEASES (candidate transactions)\n  time          lane     pump    response   pre-auth  note"
    return head + "\n" + ("\n".join(rows) if rows else "  (none found)")


def sales_table(sales):
    out = ["MYKAD SALES (one row per MyKad prompt sequence)   [+] subsidy applied  [!] no subsidy  [?] check",
           "  prompt time    lane  failed reads  read ok  pump released    key              outcome"]
    for vt, s in sales:
        flag, text = sale_outcome(s)
        out.append(f"  {flag} {fmt_ts(s['start'])}  {vt:<5} {s['fails']:<12} {'yes' if s['read_ok'] else 'no':<8} "
                   f"{fmt_ts(s['auth']) if s['auth'] else '-':<15}  {s['key'] or '-':<15}  {text}")
    return "\n".join(out)


def build_report(name, events, findings, sales, only_vt, sales_only):
    out = [f"=== LOG ANALYSIS: {name}" + (f" (lane {only_vt} only)" if only_vt is not None else "") + " ===", ""]
    if sales:
        out += [sales_table(sales), ""]
    out += ["KEY FINDINGS   ([!] problem evidence, [?] check/confirm, [+] normal)"]
    out += [f"  [{f}] {t}" for f, t in findings] or ["  (nothing flagged)"]
    if not sales_only:
        out += ["", "TIMELINE"]
        for ts, vt, tag, msg, flag in events:
            out.append(f"  {flag} {ts}  Lane {vt}  {tag:<11} {msg}")
    out += ["", "NOTES",
            "  - Screen IDs are numbers only; the on-screen text comes from the terminal's screen table.",
            "  - A CONFIRM or function key press that ends the MyKad prompt leads straight to ReleasePump with no subsidy order.",
            "  - 'GRANTED' on the pump release is the payment/pump approval, not proof of subsidy.",
            "  - Subsidy applied = subsidy order reserve -> commit -> settle all OK in the log.",
            "  - Check the receipt and the lines before/after the sale (subsidy host replies)."]
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------
#  Transaction picker: list -> choose one -> summary (why it failed) + log evidence with line numbers
# ---------------------------------------------------------------------------------------------
MAX_EVIDENCE = 6  # evidence lines shown under each reason (the full flow is listed at the bottom)


def status(s):
    """Short result word for a MyKad sale (same rules as sale_outcome)."""
    if s["fleet"]:
        return "NO MYKAD"
    if s["cancel"] and not s["auth"]:
        return "CANCELLED"
    if s["finalize"]:
        return "OK"
    if s["auth"] and not s["create"]:
        return "NO SUBSIDY"
    return "CHECK"


def read_split(s):
    bad = [r for r in s["reads"] if str(r["accepted"]).upper() != "PASS"]
    good = [r for r in s["reads"] if str(r["accepted"]).upper() == "PASS"]
    return bad, good


def end_cause(s):
    """How the MyKad prompt was left: ('timeout'|'key'|None, description). Whichever is latest in the log wins."""
    last_key = s["keys"][-1] if s["keys"] else None
    to = [x for x in s["ev"] if x["kind"] == "timeout"]
    if to and (not last_key or to[-1]["line"] > last_key["line"]):
        return "timeout", "prompt timeout"
    if last_key:
        return "key", last_key["desc"]
    return None, None


def short_what(s):
    """One-line description for the list."""
    st, (bad, good) = status(s), read_split(s)
    k = end_cause(s)[1]
    if st == "OK":
        return "Subsidy applied" + (f" (after {len(bad)} failed read(s))" if bad else "")
    if st == "NO MYKAD":
        return "MyKad not needed for this card"
    lead = f"MyKad read failed x{len(bad)}" if bad and not good else ("MyKad read OK" if good else "no read result")
    if st == "CANCELLED":
        tail = "cancelled" + (f" ({k})" if k else "")
    elif st == "NO SUBSIDY":
        tail = "pump released WITHOUT subsidy" + (f" ({k})" if k else "")
    elif s["auth"]:
        tail = "pump released, subsidy settle not seen in this log section"
    else:
        tail = "not finished in this log section"
    return f"{lead}, {tail}"


def explain(s):
    """Return (headline, [(reason, [evidence items])]) for one MyKad sale."""
    st = status(s)
    bad, good = read_split(s)
    ev = lambda *kinds: [x for x in s["ev"] if x["kind"] in kinds]
    span = f"lines {s['start_line']}-{s['end_line'] or s['ev'][-1]['line']}"
    failed_read = "MyKad read failed, " if bad and not good else ("MyKad read was OK but " if good and st != "OK" else "")
    headline = {
        "OK": "SUCCESSFUL - subsidy applied",
        "NO MYKAD": "MyKad step not needed for this card (no subsidy step expected)",
        "CANCELLED": f"NOT SUCCESSFUL - {failed_read}transaction cancelled, no subsidy",
        "NO SUBSIDY": f"NOT SUCCESSFUL - {failed_read}pump released WITHOUT subsidy",
        "CHECK": "UNCLEAR - the log section ends before the transaction finishes",
    }[st]

    why = []
    # 1. the MyKad read itself
    if st != "NO MYKAD":
        if not s["reads"]:
            why.append(("No MyKad read result was logged for this transaction", []))
        elif bad and not good:
            why.append((f"MyKad read FAILED - {len(bad)} read result(s), none accepted", ev("read")))
        elif bad:
            why.append((f"MyKad read failed {len(bad)} time(s) before a successful read", ev("read")))
        else:
            why.append(("MyKad read OK (verdict=PASS)", ev("read")))
    # 2. what the terminal showed after a failed read
    scr = ev("invalid", "cannot")
    if scr:
        n_inv = len(ev("invalid"))
        txt = f"Terminal showed the 'MyKad invalid' screen x{n_inv}" if n_inv else "Terminal showed:"
        if ev("cannot"):
            txt += (" and then" if n_inv else "") + " the 'MyKad unreadable' screen"
        why.append((txt, scr))
    # 3. how the sale left the MyKad step
    if st in ("CANCELLED", "NO SUBSIDY"):
        how, desc = end_cause(s)
        nxt = "'CancelSale'" if st == "CANCELLED" else "'ReleasePump'"
        if how == "timeout":
            why.append((f"The MyKad prompt timed out (no key press or card result arrived before the timeout); next state was {nxt}",
                        ev("timeoutreply")[-1:] + ev("timeout")[-1:] + (ev("cancel") if st == "CANCELLED" else [])))
        elif how == "key":
            kev = [x for x in ev("key") if x["line"] == s["keys"][-1]["line"]]
            if st == "CANCELLED":
                why.append((f"Ended by a key press ({desc}), which led to {nxt}", kev + ev("cancel")))
            else:
                why.append((f"A key press ({desc}) ended the MyKad prompt and the next state was {nxt}", kev))
        elif st == "CANCELLED":
            why.append(("'CancelSale' was entered but no key press was found just before it "
                        "(could be a timeout or a POS-side cancel) - check the lines around it", ev("cancel")))
    # 4. the end result
    if st == "CANCELLED":
        why.append(("Pump was never released and no subsidy order was reserved", []))
    elif st == "NO SUBSIDY":
        why.append(("Pump released without a subsidy order", ev("auth", "allprod")))
        why.append((f"No subsidy order reserve/commit in this transaction ({span})", []))
    elif st == "OK":
        why.append(("Subsidy order reserve -> commit -> settle all OK", ev("suborder")))
        why.append(("Pump released", ev("auth")))
    elif st == "NO MYKAD":
        why.append(("MyKad not required for this card", ev("fleet")))
    elif s["auth"]:
        why.append(("Subsidy order reserved, but settle not seen in this log section (log may end early)", ev("suborder", "auth")))
    else:
        why.append(("Transaction did not reach cancel or pump release in this log section", ev("suborder")))
    if ev("warn"):
        why.append(("Warnings/errors logged during the transaction", ev("warn")))
    return headline, why


def raw_line(lines, n):
    """The log line as it is in the file (timestamp trimmed, private references hidden)."""
    t = lines[n - 1].rstrip("\r\n") if 0 < n <= len(lines) else ""
    t = re.sub(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3} \| ", "", t)
    t = scrub(t)
    return t if len(t) <= 190 else t[:187] + "..."


def print_list(txs, only_problems=False):
    rows = [(n, vt, s) for n, (vt, s) in enumerate(txs, 1) if not (only_problems and status(s) in ("OK", "NO MYKAD"))]
    print(f"\n  {'#':>3}  {'Date/Time':<19}  {'Lane':<4} {'Pump':<4}  {'Result':<10}  What happened")
    print("  " + "-" * 100)
    for n, vt, s in rows:
        print(f"  {n:>3}  {s['start']:%Y-%m-%d %H:%M:%S}  {vt:<4} {vt - LANE_OFFSET:<4}  {status(s):<10}  {short_what(s)}")
    if not rows:
        print("  (none)")
    cnt = Counter(status(s) for _, s in txs)
    names = {"OK": "subsidy applied", "CANCELLED": "cancelled", "NO SUBSIDY": "fuelled without subsidy",
             "NO MYKAD": "no MyKad needed", "CHECK": "unclear"}
    print("\n  " + f"{len(txs)} MyKad transaction(s): " + ", ".join(f"{n} {names[k]}" for k, n in cnt.items()))


def print_detail(n, vt, s, lines, logname):
    headline, why = explain(s)
    end_line = s["end_line"] or s["ev"][-1]["line"]
    bar = "=" * 100
    dur = f"   duration {(s['end'] - s['start']).total_seconds():.1f}s" if s["end"] else ""
    print(f"\n{bar}\n Transaction #{n}   Lane {vt} (pump {vt - LANE_OFFSET})   {s['start']:%Y-%m-%d %H:%M:%S}{dur}")
    print(f" Log lines {s['start_line']} - {end_line}" + (f"   pre-auth amount {s['amount']}" if s["amount"] else ""))
    print(f"\n RESULT: {headline}\n\n WHY / LOG EVIDENCE   (line numbers are lines in the log file)")
    for i, (text, items) in enumerate(why, 1):
        print(f"  {i}. {text}")
        for it in items[:MAX_EVIDENCE]:
            print(f"       line {it['line']:<7} {fmt_ts(it['ts'])}  {raw_line(lines, it['line'])}")
            if it.get("mean"):
                print(f"{'':<34}=> {it['mean']}")
        if len(items) > MAX_EVIDENCE:
            print(f"       ... {len(items) - MAX_EVIDENCE} more (see the full flow below)")
    print("\n FULL FLOW (every step recorded for this transaction)")
    for it in s["ev"]:
        print(f"       line {it['line']:<7} {fmt_ts(it['ts'])}  {it['text']}")
    a = (s["start"] - timedelta(seconds=5)).strftime("%H:%M:%S")
    b = ((s["end"] or s["start"]) + timedelta(seconds=5)).strftime("%H:%M:%S")
    print(f"\n To read the raw lines, open {logname} at line {s['start_line']}.")
    print(f" Full timeline for this period:  python analyzer.py {logname} --report --lane {vt} --from {a} --to {b}")
    print(" (This shows the log evidence, not who is at fault.)")
    print(bar)


def pick_numbers(text, total):
    """'16', '3 5', '3,5' or '3-6' -> [3, 5] ... ; returns (numbers, bad_tokens)."""
    nums, bad = [], []
    for tok in re.split(r"[,\s]+", text.strip()):
        if not tok:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", tok)
        if not m:
            bad.append(tok)
            continue
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        nums += [x for x in range(a, b + 1) if x not in nums] if a <= b else []
    return nums, bad


def browse(txs, lines, logname, show=None):
    if not txs:
        print("No MyKad transactions found in this log (or time window). Try --report to see the full analysis.")
        return
    if show:
        nums, _ = pick_numbers(show, len(txs))
        for n in nums:
            if 1 <= n <= len(txs):
                print_detail(n, txs[n - 1][0], txs[n - 1][1], lines, logname)
            else:
                print(f"No transaction #{n} (valid numbers: 1-{len(txs)})")
        return
    print_list(txs)
    if not sys.stdin.isatty():
        print("\n  (Not an interactive terminal. Use --show N to see one transaction, e.g.  --show 1)")
        return
    help_txt = "number to view (e.g. 16, or 3,5 or 3-6)  |  l = full list  |  p = problems only  |  q = quit"
    print(f"\n  Choose: {help_txt}")
    while True:
        try:
            ans = input("\n  Transaction #> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if ans in ("q", "quit", "exit"):
            return
        if ans in ("l", "list", "a", "all"):
            print_list(txs)
        elif ans in ("p", "problems"):
            print_list(txs, only_problems=True)
        elif not ans or ans in ("?", "h", "help"):
            print(f"  Choose: {help_txt}")
        else:
            nums, bad = pick_numbers(ans, len(txs))
            if bad or not nums:
                print(f"  Not understood. Choose: {help_txt}")
            for n in nums:
                if 1 <= n <= len(txs):
                    print_detail(n, txs[n - 1][0], txs[n - 1][1], lines, logname)
                else:
                    print(f"  No transaction #{n} (valid numbers: 1-{len(txs)})")


# ---------------------------------------------------------------------------------------------
#  Accuracy check against the generator's answer key (read only after the analysis is done)
# ---------------------------------------------------------------------------------------------
def check_accuracy(txs, key_path):
    with open(key_path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    found = {(vt, s["start"].strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]): s for vt, s in txs}
    correct, wrong = 0, []
    for r in rows:
        s = found.pop((int(r["lane"]), r["start"]), None)
        if s is None:
            wrong.append(f"  lane {r['lane']} {r['start']}  {r['scenario']}: not found by the analyzer")
            continue
        got_status, got_cause = status(s), (end_cause(s)[0] or "none")
        need_cause = r["expected_status"] in ("NO SUBSIDY", "CANCELLED")
        if got_status == r["expected_status"] and (not need_cause or got_cause == r["expected_cause"]):
            correct += 1
        else:
            wrong.append(f"  lane {r['lane']} {r['start']}  {r['scenario']}: expected {r['expected_status']}/"
                         f"{r['expected_cause']}, got {got_status}/{got_cause}")
    extra = [f"  lane {vt} {start}: found by the analyzer but not in the answer key" for vt, start in found]
    print(f"\nACCURACY vs {Path(key_path).name}: {correct}/{len(rows)} correct ({correct / len(rows):.1%})"
          f" - result and, for failed sales, the cause (key press or timeout)")
    for line in (wrong + extra)[:20]:
        print(line)
    if len(wrong) + len(extra) > 20:
        print(f"  ... {len(wrong) + len(extra) - 20} more")


def main():
    global LANE_OFFSET
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="List the MyKad/subsidy transactions in an OPT log and explain any one of them.")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--lane", type=int, help="only analyze this lane number")
    ap.add_argument("--pump", type=int, help="only analyze this pump number (lane = pump + lane offset)")
    ap.add_argument("--lane-offset", type=int, default=LANE_OFFSET, help=f"lane = pump + this number (default {LANE_OFFSET})")
    ap.add_argument("--from", dest="t_from", help="start time, e.g. 13:40")
    ap.add_argument("--to", dest="t_to", help="end time, e.g. 13:50")
    ap.add_argument("--show", metavar="N", help="show transaction number N directly (e.g. 16, or 3,5 or 3-6) instead of the menu")
    ap.add_argument("--list", action="store_true", help="list pump releases (candidate transactions) and exit")
    ap.add_argument("--report", action="store_true", help="full report (table, findings, timeline) saved to <name>.analysis.txt")
    ap.add_argument("--sales", action="store_true", help="with --report: only the MyKad sales table and findings (no timeline)")
    ap.add_argument("--all-states", action="store_true", help="with --report: list every state change")
    ap.add_argument("--answer-key", help="demo data only: compare results with the generator's answer_key.csv")
    args = ap.parse_args()
    LANE_OFFSET = args.lane_offset
    if args.pump is not None:
        args.lane = args.pump + LANE_OFFSET

    for f in args.files:
        src = Path(f)
        lines, masked = load_lines(src)
        entries = filter_window(parse(lines), args.t_from, args.t_to)
        if args.list:
            print(list_transactions(entries, args.lane))
            continue
        events, findings, sales = analyze(entries, args.lane, args.all_states)
        if args.report:
            report = build_report(src.name, events, findings, sales, args.lane, args.sales)
            src.with_name(f"{src.stem}.analysis.txt").write_text(report, encoding="utf-8")
            print(report)
            print(f"\nSaved: {src.stem}.analysis.txt")
            continue
        txs = sorted(sales, key=lambda t: (t[1]["start"], t[0]))
        print(f"=== {src.name}" + (f" (lane {args.lane} only)" if args.lane is not None else "")
              + f"   {len(lines):,} lines read, {masked_text(masked)}")
        if args.answer_key:
            check_accuracy(txs, args.answer_key)
            continue
        browse(txs, lines, src.name, args.show)


if __name__ == "__main__":
    main()
