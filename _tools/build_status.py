"""Publish status.csv — the health record the Excel staleness banner reads.

The workbook pulls this like any other query and compares it against TODAY() on the
user's machine, so the banner fires without anyone here noticing anything is wrong.

Columns (one data row):
  generated_utc         when this file was written (i.e. when the refresh last ran)
  coverage_end          last hour of actual data
  last_complete_year    latest fully-complete calendar year in the data
  frozen_history_end    last year in master_fixed.parquet (what CI builds on)
  charts_built_for_year the year the delivered charts' series were generated for
  expected_refresh_days how many days may pass before a refresh is considered overdue
  health_state          "ok", or "stale-series" when this publish leaned on stored data
  health_note           which series, and how far behind, in words
  health_tabs           the exhibits that series feeds, so a reader knows what to distrust

WHY health_state EXISTS (Fred, 2026-08-23: "make sure that a refresh within the excel,
following a partially failed or fully failed GitHub run, works fine"). A FULLY failed run
publishes nothing, so generated_utc stops moving and the workbook's staleness banner fires
on age — that path already worked. A PARTIALLY failed one is the gap: since the bounded
fallback landed, a run whose fetch failed for one series can publish using the stored copy,
so generated_utc moves, the banner goes green, and one feed is quietly up to three days
behind. The declaration existed only on the public web page, which is not the thing anyone
opens. These two columns put it in the workbook.
"""
from __future__ import annotations

import glob
import json
import os
from datetime import datetime, timezone

import pandas as pd

import config as cfg
from completeness import cutoffs

OUT = os.path.join(cfg.OUTPUT_DIR, "csv", "charts")
PUB = os.path.join(cfg.ROOT, "published", "charts")

# How many days may pass before the workbook and the status page cry stale.
#
# 10, chosen 2026-08-03 to flag a SINGLE missed run — Fred's ask was to catch "anytime a
# run that should have gone through didn't". Runs are on the 2nd, 10th, 18th and 26th, so
# the largest ordinary gap is 8 days (18th to 26th, and 2nd to 10th), falling to 7 at the
# month wrap and less in February.
#
# It deliberately is NOT set to the gap itself. The alarm measures time since the last
# SUCCESSFUL run, and GitHub does not start a scheduled job on time — it queues on shared
# runners, and the one scheduled run available to measure sat 2h02m behind its cron. A
# threshold equal to the cadence would therefore trip a few hours before every ordinary
# run and cry wolf every time, which trains the reader to ignore the one alarm that
# matters. Two days of slack over the 8-day maximum keeps it silent when nothing is
# wrong, and still fires about two days after a genuinely missed run — well before the
# following run would mask it.
#
# If you change the cron dates, change this too. History: 45 under the old monthly-only
# schedule, briefly 14 and then 9 during a short-lived weekly cadence, now 10.
EXPECTED_REFRESH_DAYS = 10

# Written by fetch.py whenever a required series did not come back fresh, one per country,
# and copied here by the build job. Absent is the ordinary case and means everything was
# fetched live.
GAPS_GLOB = os.path.join(cfg.META_DIR, "fetch-gaps*.json")

# WHICH EXHIBITS EACH RAW SERIES FEEDS (Fred, 2026-08-23: "can the status sheet show what
# graphs are affected and out of date?").
#
# Hand-written and deliberately so. The figures read pre-computed summary tables rather than
# the raw series, so a dependency graph would have to be traced through summaries.py and
# would be wrong the first time someone added a table. This is checked instead: a test
# asserts every tab named here exists in add_status_sheet.URL_TABS, so the list can go stale
# in the direction of being incomplete but can never name an exhibit that is not there.
#
# Derived by reading the builders, not by guessing:
#   * capture is GENERATION-WEIGHTED price (summaries._capture walks the gen_ columns), so a
#     generation gap reaches every capture exhibit, not just the generation mix.
#   * net load is demand minus wind and solar, so it is the one exhibit `load` alone touches.
#   * everything price-shaped comes off the price series and nothing else.
SERIES_TABS = {
    "price": ["Fig1_PriceSD", "Fig2_Intraday", "Fig2_Intraday_avg", "Fig3_NegHours",
              "Fig3_CumNeg", "Fig4_Duration", "Fig6_MinMax", "A_MonthPrice", "G2_MonthDuck",
              "Fig5_Capture", "Fig5_Capture_abs", "CaptureMonthly", "C_CaptureErosion",
              "Fig7_GenMix", "D_NetloadDuck"],
    "generation": ["Fig7_GenMix", "Fig5_Capture", "Fig5_Capture_abs", "CaptureMonthly",
                   "B_Penetration", "C_CaptureErosion", "D_NetloadDuck", "G1_SolarPeak"],
    "load": ["D_NetloadDuck"],
    "capacity": ["Fig9_Capacity"],
}


def tabs_for(series_names):
    """Exhibit tabs fed by any of these series, in the sheet's own left-to-right order."""
    order = [t for _, t in enumerate(sum(SERIES_TABS.values(), []))]
    hit = set()
    for s in series_names:
        for key, tabs in SERIES_TABS.items():
            if s.startswith(key):
                hit.update(tabs)
    seen, out = set(), []
    for tab in order:
        if tab in hit and tab not in seen:
            seen.add(tab); out.append(tab)
    return out


def health():
    """(state, note, tabs) for this publish, from whatever gap records the fetch left behind.

    Only `stale` matters here. A `fatal` gap means the run does not reach this point at
    all: fetch.py exits non-zero and nothing publishes. So the only condition a PUBLISHED
    status row can carry is "we published, and one series came from storage".
    """
    stale = []
    for p in sorted(glob.glob(GAPS_GLOB)):
        try:
            stale += json.load(open(p)).get("stale") or []
        except Exception:
            continue
    if not stale:
        return "ok", "", []
    seen, parts = set(), []
    for g in stale:
        key = g.get("series", "?")
        if key in seen:
            continue
        seen.add(key)
        parts.append(f"{key} from stored data to {g.get('covers_to','?')} "
                     f"({g.get('days_old','?')}d old)")
    return "stale-series", "; ".join(parts), tabs_for(seen)


def incomplete_months(c: dict, frozen_end) -> list[str]:
    """Closed months after the frozen history whose PRICE series has missing hours.

    WHY (2026-12-19, Fred's card 'Gap check'). On 11 Dec November went out with the whole
    21 Nov delivery day missing for DE and FR, and every check passed: coverage asks whether a
    month is present, not whether it is complete. ENTSO-E served the day a week later and the
    next run then tripped the settled-value check. Flagging it at publish time says so when it
    happens. It warns and never stops the publish: a gap ENTSO-E has not filled is still the
    best data there is.
    """
    p = os.path.join(cfg.PROC_DIR, "hourly_master.parquet")
    if not os.path.exists(p):
        return []
    df = pd.read_parquet(p, columns=["country", "ts_utc", "price"])
    t = pd.to_datetime(df["ts_utc"], utc=True)
    lcm = c.get("last_complete_month")                      # (year, month)
    if not lcm:
        return []
    first = int(frozen_end) + 1 if str(frozen_end).strip() else t.dt.year.max()
    ym = t.dt.year * 100 + t.dt.month
    keep = (t.dt.year >= first) & (ym <= lcm[0] * 100 + lcm[1])
    d = df[keep].assign(ym=ym[keep])
    miss = d[d["price"].isna()].groupby(["country", "ym"]).size()
    out = []
    for (country, k), n in miss.items():
        out.append(f"{country} {k // 100}-{k % 100:02d}: {n} h of price missing")
    return out


def main():
    c = cutoffs()

    fixed = os.path.join(cfg.PROC_DIR, "master_fixed.parquet")
    frozen_end = ""
    if os.path.exists(fixed):
        d = pd.read_parquet(fixed, columns=["ts_utc"])
        frozen_end = int(pd.to_datetime(d.ts_utc, utc=True).dt.year.max())

    row = {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "coverage_end": pd.Timestamp(c["coverage_end"]).strftime("%Y-%m-%d %H:%M"),
        "last_complete_year": c["last_complete_year"],
        "frozen_history_end": frozen_end,
        # The delivered charts carry one series per year up to this year. A later
        # completed year needs a generate.py rebuild — see ROLLOVER.md.
        "charts_built_for_year": c["last_complete_year"],
        "expected_refresh_days": EXPECTED_REFRESH_DAYS,
    }
    # APPENDED, never inserted. The Status sheet addresses the loaded row by column letter
    # ($A$2 through $F$2, and now $O$2), so a new column in the middle would silently
    # re-point every one of those formulas at the wrong field.
    row["health_state"], row["health_note"], _tabs = health()
    row["health_tabs"] = ", ".join(_tabs)
    # Said in the note, not the state: the Status sheet keys its banner on
    # health_state == "stale-series", and a new state value would need a workbook rebuild.
    gaps = incomplete_months(c, frozen_end)
    if gaps:
        msg = "closed month with missing price hours: " + "; ".join(gaps)
        row["health_note"] = "; ".join(x for x in (row["health_note"], msg) if x)
        print(f"::warning title=Closed month incomplete::{msg}", flush=True)

    # Rolling-window labels (w1..wN), read directly by the annual bar charts' series
    # names. These are the ONLY reason the legend can roll on a refresh: a chart series
    # name pointing at a cell renders that cell's text, so when this row is republished
    # with a later window the legend follows, without the workbook being rebuilt.
    # They must stay in step with chart_csv.add_window, which fills the matching
    # {country}_w{i} data columns from the same cfg.window_years() list.
    for i, y in enumerate(cfg.window_years(c["last_complete_year"]), start=1):
        row[f"w{i}"] = y
    # Slot 8 — the current year-to-date, matching slot 8 of line_windows. Published
    # so the workbook can show it and chart labels can read it from a cell
    # (Fred asked for a visible W8 on the Status tab, 2026-08-06).
    row[f"w{cfg.WINDOW_YEARS + 1}"] = c["last_complete_year"] + 1
    # Move the health pair to the end, after the rolling-window labels, so w1..wN keep the
    # positions the chart series names already point at.
    hs, hn, ht = (row.pop("health_state"), row.pop("health_note"), row.pop("health_tabs"))
    row["health_state"], row["health_note"], row["health_tabs"] = hs, hn, ht
    df = pd.DataFrame([row])
    for d in (OUT, PUB):
        os.makedirs(d, exist_ok=True)
        df.to_csv(os.path.join(d, "status.csv"), index=False, encoding="utf-8")
    print("  status.csv", row, flush=True)


if __name__ == "__main__":
    main()
