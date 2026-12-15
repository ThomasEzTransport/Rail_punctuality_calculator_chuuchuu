"""Replacement trains in the SBB open data (Ist-Daten): find them and drop the stops of the trains they replace.

SBB counts a replacement train and not the part of the original train it substitutes (email from SBB, 27 Nov 2026,
see documentation/). The feed has no link between the two, so it is rebuilt here from the stops:

    - a replacement is a trip flagged `extra_train` (ZUSATZFAHRT_TF) whose stops are not cancelled;
    - an original stop is a CANCELLED stop of a trip that is not an extra train;
    - the replacement inherits the planned times of the original: same stop, same day, same planned arrival
      (its first stop has no arrival: same planned departure). That is the stop-level match;
    - the train numbers of a pair are often related (716 / 70716, 106 / 10106, 17378 / 87378): same last 3 digits.

Pair tiers (replacement trip, original trip), n = number of replacement stops matched on cancelled original stops:
    A  n >= 1 and the numbers share their last 3 digits       accepted
    B  n >= 2 and no number relation                          accepted (numbering is not systematic: 8480 / 30980)
    C  n == 1 and no number relation                          rejected (coincidence: same stop, same minute)

Only the cancelled original stops matched by an accepted pair are dropped. Non-cancelled stops of the original
are never touched (IC 716 keeps its real arrival at Zuerich HB). Replacements are never modified: their delay is
actual - planned arrival, and that planned arrival is the original one (checked in `check_planned_times`).

Used by Swiss_pipeline.ipynb (Step 1b) once the stops have been parsed (columns used: date, trip_id, stopId,
plannedArrival, plannedDeparture, cancelled, extra_train).
"""

import numpy as np
import pandas as pd

MIN_COMMON_TRAILING_DIGITS = 3        # number relation between a replacement and its original
MIN_STOPS_WITHOUT_NUMBER_RELATION = 2  # tier B

PAIR_KEYS = ["date", "trip_id_r", "trip_id_o"]


def train_number(trip_id):
    """Train number of a FAHRT_BEZEICHNER ('ch:1:sjyid:100001:10106-004' -> '10106'), NaN when there is none."""
    return trip_id.astype(str).str.extract(r"(\d+)-\d+$")[0]


def common_trailing_digits(a, b):
    """Number of identical last characters of two strings, element by element (NaN -> 0)."""
    out = np.zeros(len(a), dtype="int64")
    for i, (x, y) in enumerate(zip(a, b)):
        if isinstance(x, str) and isinstance(y, str):
            n = 0
            for cx, cy in zip(reversed(x), reversed(y)):
                if cx != cy:
                    break
                n += 1
            out[i] = n
    return out


def _stop_candidates(data):
    """Replacement stops (extra train, not cancelled) and original stops (not extra, cancelled), as light tables."""
    extra = data["extra_train"].to_numpy()
    cancelled = data["cancelled"].to_numpy()
    cols = ["date", "trip_id", "stopId", "plannedArrival", "plannedDeparture"]

    def light(mask):
        t = data.loc[mask, cols].copy()
        t["stopId"] = t["stopId"].astype(str)
        t["trip_id"] = t["trip_id"].astype(str)
        t["row"] = t.index
        return t

    return light(extra & ~cancelled), light(~extra & cancelled)


def match_stops(data):
    """All (replacement stop, cancelled original stop) pairs with the same day, stop and planned time."""
    repl, orig = _stop_candidates(data)
    by_arrival = repl[repl["plannedArrival"].notna()].merge(
        orig, on=["date", "stopId", "plannedArrival"], suffixes=("_r", "_o"))
    # first stop of a replacement: no arrival, matched on the planned departure
    by_departure = repl[repl["plannedArrival"].isna() & repl["plannedDeparture"].notna()].merge(
        orig, on=["date", "stopId", "plannedDeparture"], suffixes=("_r", "_o"))
    matches = pd.concat([
        by_arrival[["date", "trip_id_r", "trip_id_o", "row_r", "row_o"]].assign(matched_on="arrival"),
        by_departure[["date", "trip_id_r", "trip_id_o", "row_r", "row_o"]].assign(matched_on="departure"),
    ], ignore_index=True)
    return matches, repl, orig


def link_pairs(matches):
    """One row per (replacement trip, original trip) with its tier; `accepted` = tier A or B."""
    pairs = (matches.groupby(PAIR_KEYS)
             .agg(n_stops_matched=("row_r", "nunique"), n_original_stops=("row_o", "nunique"))
             .reset_index())
    pairs["number_r"] = train_number(pairs["trip_id_r"])
    pairs["number_o"] = train_number(pairs["trip_id_o"])
    pairs["number_relation"] = common_trailing_digits(pairs["number_r"], pairs["number_o"]) >= MIN_COMMON_TRAILING_DIGITS
    pairs["tier"] = np.select(
        [pairs["number_relation"], pairs["n_stops_matched"] >= MIN_STOPS_WITHOUT_NUMBER_RELATION],
        ["A", "B"], default="C")
    pairs["accepted"] = pairs["tier"].isin(["A", "B"])
    return pairs


def check_planned_times(data, pairs):
    """For accepted pairs: replacement stops with a planned arrival that the original also serves (any status).
    Returns (n_same_planned_arrival, n_different_planned_arrival, details of the different ones)."""
    acc = pairs.loc[pairs["accepted"], PAIR_KEYS]
    if acc.empty:
        return 0, 0, pd.DataFrame()
    cols = ["date", "trip_id", "stopId", "plannedArrival"]
    base = data.loc[data["plannedArrival"].notna(), cols].copy()
    base["stopId"] = base["stopId"].astype(str)
    base["trip_id"] = base["trip_id"].astype(str)
    repl = (base.merge(acc, left_on=["date", "trip_id"], right_on=["date", "trip_id_r"])
            .drop(columns="trip_id").rename(columns={"plannedArrival": "plannedArrival_r"}))
    orig = (base.merge(acc[["date", "trip_id_o"]].drop_duplicates(), left_on=["date", "trip_id"], right_on=["date", "trip_id_o"])
            .drop(columns="trip_id").rename(columns={"plannedArrival": "plannedArrival_o"}))
    both = repl.merge(orig, on=["date", "stopId", "trip_id_o"])
    # a replacement can cover several originals and a loop line can visit a stop twice: the replacement stop is fine
    # when ANY linked original visit has the same planned arrival
    both["same"] = both["plannedArrival_r"] == both["plannedArrival_o"]
    per_stop = both.groupby(["date", "trip_id_r", "stopId", "plannedArrival_r"])["same"].any().reset_index()
    return int(per_stop["same"].sum()), int((~per_stop["same"]).sum()), per_stop[~per_stop["same"]]


def remove_replaced_stops(data, drop_all_cancelled_on_linked=False):
    """Drop the cancelled stops of the original trains that an accepted replacement substitutes.

    `drop_all_cancelled_on_linked` (default False) also drops the cancelled stops of a linked original that no replacement
    stop is matched to. Returns (data without those stops, audit table of the pairs, stats dict, replacement stops whose planned arrival
    differs from the original's). `data` needs a unique index.
    """
    matches, repl, orig = match_stops(data)
    pairs = link_pairs(matches) if len(matches) else pd.DataFrame(
        columns=PAIR_KEYS + ["n_stops_matched", "n_original_stops", "number_r", "number_o",
                             "number_relation", "tier", "accepted"])
    accepted = matches.merge(pairs.loc[pairs["accepted"], PAIR_KEYS], on=PAIR_KEYS) if len(matches) else matches
    rows_to_drop = pd.Index(accepted["row_o"].unique()) if len(accepted) else pd.Index([])
    if drop_all_cancelled_on_linked and len(pairs):
        # variant: every cancelled stop of a linked original goes, also those no replacement stop is matched to
        linked = pairs.loc[pairs["accepted"], ["date", "trip_id_o"]].drop_duplicates()
        o_all = orig.merge(linked, left_on=["date", "trip_id"], right_on=["date", "trip_id_o"])
        rows_to_drop = rows_to_drop.union(pd.Index(o_all["row"].unique()))

    # trips that lose every stop vanish; trips that keep some become truncated journeys
    orig_rows = data.groupby(["date", "trip_id"], observed=True).size() if len(rows_to_drop) else None
    dropped_by_trip = (data.loc[rows_to_drop].groupby(["date", "trip_id"], observed=True).size()
                       if len(rows_to_drop) else pd.Series(dtype="int64"))
    fully_removed = int((dropped_by_trip == orig_rows.reindex(dropped_by_trip.index)).sum()) if len(rows_to_drop) else 0

    # cancelled stops that stay on a linked original (no replacement stop for them, e.g. a rail-works section)
    linked_o = pairs.loc[pairs["accepted"], ["date", "trip_id_o"]].drop_duplicates() if len(pairs) else pd.DataFrame()
    left_cancelled = 0
    if len(linked_o):
        o_rows = orig.merge(linked_o, left_on=["date", "trip_id"], right_on=["date", "trip_id_o"])
        left_cancelled = int((~o_rows["row"].isin(rows_to_drop)).sum())

    n_same, n_diff, planned_diff = check_planned_times(data, pairs) if len(pairs) else (0, 0, pd.DataFrame())

    linked_r = set(zip(pairs.loc[pairs["accepted"], "date"], pairs.loc[pairs["accepted"], "trip_id_r"])) if len(pairs) else set()
    repl_trips = repl.drop_duplicates(["date", "trip_id"])
    n_repl_trips = len(repl_trips)
    n_repl_linked = sum((d, t) in linked_r for d, t in zip(repl_trips["date"], repl_trips["trip_id"]))

    stats = dict(
        replacement_trips=n_repl_trips,
        replacement_trips_linked=n_repl_linked,
        replacement_trips_unlinked=n_repl_trips - n_repl_linked,
        pairs_tier_A=int((pairs["tier"] == "A").sum()), pairs_tier_B=int((pairs["tier"] == "B").sum()),
        pairs_tier_C_rejected=int((pairs["tier"] == "C").sum()),
        original_stops_dropped=len(rows_to_drop),
        original_trips_fully_removed=fully_removed,
        cancelled_stops_left_on_linked_originals=left_cancelled,
        planned_arrival_same=n_same, planned_arrival_different=n_diff,
    )
    audit = pairs.rename(columns={
        "trip_id_r": "replacement_trip", "trip_id_o": "original_trip", "number_r": "replacement_number",
        "number_o": "original_number"})
    clean = data.drop(index=rows_to_drop).reset_index(drop=True)
    return clean, audit, stats, planned_diff
