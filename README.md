# MyKad Subsidy Log Analyzer

A tool that reads fuel station outdoor payment terminal (OPT) logs and explains, for every
MyKad fuel subsidy transaction, **whether the subsidy was applied and why not**, with the exact
log line numbers as evidence.

I built the original version while working in L1 application support, to investigate customer
complaints that their MyKad subsidy was not applied. Manually reading thousands of log lines per
complaint was slow, so I wrote this tool to find each transaction, follow it step by step, and
show the evidence.

![The desktop app: result counts at the top, every MyKad transaction on the left, and on the right why transaction #24 did not get the subsidy, with the log lines that prove it](docs/screenshot.png)

> **About the data:** this portfolio edition runs on an **invented log format** with **synthetic
> data**. The real terminal log format belongs to the vendor and is confidential, so every state
> name, message field and code here is made up. IC numbers in the demo data use the unused
> place-of-birth code `00`, and card numbers are the card networks' public test numbers.

## Privacy and sensitive data

Terminal logs contain personal and payment data, so the tool treats them carefully:

| Data | What the tool does |
|---|---|
| MyKad IC number | masked as soon as the file is read: `XXXXXX-XX-1234` |
| Card number (PAN) | masked as soon as the file is read: `************1111`. Only numbers that pass the Luhn check are masked, so ordinary long numbers are left alone |
| RRN, STAN, subsidy reference | replaced with `<hidden>` wherever a log line is shown |
| Card scheme, amount, pump, time | shown, because they are needed to identify the transaction |

Masking happens before parsing, so no later step, report or screen ever sees the full numbers.
The tool works offline, and its saved report keeps the same masking.

## What it shows

For each MyKad transaction the tool reports one of five results:

| Result | Meaning |
|---|---|
| **Subsidy applied** | MyKad read accepted, subsidy order reserved, committed and settled |
| **Fuelled without subsidy** | the pump was released with no subsidy order, e.g. a key press skipped the MyKad step, the prompt timed out, or the subsidy host failed |
| **Cancelled** | the sale was cancelled before fuelling (abort key or timeout) |
| **No MyKad needed** | a fleet card, where no subsidy step is expected |
| **Unclear** | the log section ends before the transaction finishes |

and then **why**, as numbered reasons with evidence:
- each MyKad read attempt and *why* it failed: card swiped instead of inserted, no chip detected, or chip found but no valid data
- which screens the terminal showed ("MyKad invalid", "MyKad unreadable")
- how the MyKad prompt ended: which key was pressed and **how many seconds after the prompt**. A press under 1.5 s is flagged as a *likely reflex or buffered key*, a common reason customers skip the subsidy without realising.
- timeouts, cancellations, subsidy host errors
- whether the pump was released at the subsidised or the standard price

It reports evidence. It does not decide who is at fault.

## Quick start

Requires Python 3.9+. No other packages are needed. The optional `tkinterdnd2` add-on enables drag and drop in the app.

**Desktop app:** double-click `Start_Analyzer.bat`, then drag `data/logs/opt_site_demo.log` onto the window.

**Command line:**
```
python analyzer.py data/logs/opt_site_demo.log                     # list transactions, pick one to inspect
python analyzer.py data/logs/opt_site_demo.log --show 24           # explain transaction #24
python analyzer.py data/logs/opt_site_demo.log --pump 3 --from 09:00 --to 10:00
python analyzer.py data/logs/opt_site_demo.log --report --sales    # sales table + key findings, saved to a .txt
python analyzer.py data/logs/opt_site_demo.log --answer-key data/answer_key.csv   # accuracy check
```

**More demo data:** `python generate_logs.py --sales 1000 --seed 7`

## Example output

```
 Transaction #24   Lane 10 (pump 4)   2026-03-02 06:15:14   duration 28.5s
 RESULT: NOT SUCCESSFUL - MyKad read failed, pump released WITHOUT subsidy

 WHY / LOG EVIDENCE   (line numbers are lines in the log file)
  1. MyKad read FAILED - 2 read result(s), none accepted
       line 1477  ... "card": {"source": "INSERTED", "chipFound": true, "verdict": "NODATA"}
                   => read failed (chip detected, but no valid MyKad data returned)
       line 1500  ... "card": {"source": "INSERTED", "chipFound": false, "verdict": "NODATA"}
                   => read failed (no chip detected)
  2. Terminal showed the 'MyKad invalid' screen x1 and then the 'MyKad unreadable' screen
  3. A key press (CONFIRM key) ended the MyKad prompt and the next state was 'ReleasePump'
  4. Pump released without a subsidy order
  5. No subsidy order reserve/commit in this transaction (lines 1460-1547)
```

## Accuracy

The generator writes an answer key with the true outcome of every sale. The analyzer never
reads it while analyzing; it is only used afterwards to check the results.

| Demo data | Sales | Correct (result + cause) |
|---|---|---|
| seed 42 (default) | 401 | **401 (100%)** |

"Cause" means how a failed sale left the MyKad prompt: a key press or a timeout.

## How it works

1. **Read and mask:** the whole file is read and IC and card numbers are masked before any other step.
2. **Group into entries:** a line with a timestamp starts an entry, and the lines after it (multi-line JSON messages) belong to it. Every entry keeps its real line number, so evidence always points to the right line.
3. **Follow each lane separately:** each lane (pump) has its own state machine. The tool tracks the sale flow and ignores parallel machines such as settlement uploads.
4. **Build each MyKad sale:** a sale starts when the MyKad prompt is shown and collects reads, key presses with timing, screens, timeouts, subsidy order steps and the pump release.
5. **Decide and explain:** fixed rules give the result. `explain()` turns the collected evidence into numbered reasons.
6. **Present:** an interactive list in the terminal, a text report, or the desktop app (result cards that filter the list, pump and time filters, and the evidence beside each transaction).

## Project files

| File | What it is |
|---|---|
| `analyzer.py` | the analysis engine and command-line tool |
| `analyzer_gui.pyw` | the desktop app (Tkinter, drag and drop) |
| `Start_Analyzer.bat` | one-click launcher for Windows |
| `generate_logs.py` | synthetic data generator in the invented log format, with an answer key |
| `data/logs/opt_site_demo.log` | demo log: 401 MyKad sales on 6 pumps, about 27,000 lines |
| `data/answer_key.csv` | the true outcome of each demo sale |
| `docs/screenshot.png` | screenshot of the desktop app (demo data only) |

## Demo log format (invented)

```
2026-03-02T06:00:47.852 | INFO  | LANE-08 | FLOW.sale | >> IdentPrompt [seq 354]
2026-03-02T06:00:48.038 | INFO  | LANE-08 | OPT-IO | send msg#1573 screen=IDENT_PROMPT
{ ...multi-line JSON: screen, timeout, reader settings, enabled buttons... }
2026-03-02T06:00:48.488 | INFO  | LANE-08 | OPT-IO | reply msg#1573
{"result": 0, "confirmKey": false, "abortKey": false, "fnKey": 2}
2026-03-02T06:00:48.791 | INFO  | LANE-08 | FLOW.sale | >> ReleasePump [seq 355]
2026-03-02T06:00:49.062 | INFO  | LANE-08 | PUMP | released at standard price (all grades)
```

Lane number = pump number + 6. Change it with `--lane-offset` if needed.

## Limitations

- The rules depend on the log's wording. A different terminal vendor would need new patterns.
- The 1.5 s "reflex press" threshold is a judgement call, not a vendor rule.
- Accuracy is measured on synthetic data. Real logs have quirks the generator doesn't model.
- Card numbers written with spaces or dashes (`4111 1111 ...`) are not masked; real terminal logs usually write them as one block or already masked.
- Masking protects what the tool shows. The original log file still contains the full data, so it must be stored and shared under the company's rules.

## Author

Muhammad Hadwan Bin Mohd Hisham. I designed the analysis logic and rules from real support
cases, and wrote the code with AI assistance.
