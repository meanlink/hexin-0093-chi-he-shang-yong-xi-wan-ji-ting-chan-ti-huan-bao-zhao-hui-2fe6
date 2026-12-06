"""Plan an optimal two-pack van load for a canteen route, then reserve it whole."""
from hashlib import sha256
import json

from domain import catalogue, inventory, machine, picking
from domain.machine import message, number, reference, reject

VAN_CAPACITY = 2
MAX_ROUTE_STOPS = 8


def van_reference(value):
    van = reference(value, "van")
    if len(van) > 29:
        reject("Van reference must be at most 29 characters to leave room for ticket suffixes")
    return van


def parse_route(value):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ROUTE_STOPS:
        reject(f"Supply 1..{MAX_ROUTE_STOPS} route stops")
    stops, seen = [], set()
    for entry in value:
        if not isinstance(entry, dict):
            reject("Each route stop must be an object")
        serial = reference(entry.get("serial"), "serial")
        if serial in seen:
            reject("A machine can appear only once on a route", "duplicate_stop", 409)
        seen.add(serial)
        symptom = message(entry.get("symptom"), "symptom")
        if not catalogue.words(symptom):
            reject("Supply searchable symptom text")
        old_sku = entry.get("old_sku", "")
        if old_sku != "":
            old_sku = reference(old_sku, "old_sku")
        stops.append({"serial": serial, "symptom": symptom, "old_sku": old_sku})
    return stops


def fingerprint(depot, fit_time, stops):
    payload = json.dumps({"depot": depot, "fit_time": fit_time, "route": stops},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def screen_stop(conn, stop, fit_time, depot):
    asset, readings = machine.current(conn, stop["serial"])
    eligible, excluded = [], []
    lanes = catalogue.lane_candidates(conn, stop["symptom"], stop["old_sku"])
    for sku, score, evidence in picking.reciprocal_ranks(lanes):
        failures, cert, stock = picking.screen(conn, sku, asset, readings, fit_time, depot)
        if failures:
            excluded.append({"sku": sku, "reasons": failures})
            continue
        eligible.append({"sku": sku, "score": score, "lanes": evidence,
                         "certificate": cert["certificate"], "cert_revision": cert["revision"],
                         "units": [unit["unit"] for unit in stock]})
    return readings, eligible, excluded


def matched_repairs(packs, eligible_skus):
    """Largest matching between remaining packs and route stops; one pack mends one machine."""
    matched = {}

    def augment(pack, seen):
        for stop, skus in enumerate(eligible_skus):
            if packs[pack] in skus and stop not in seen:
                seen.add(stop)
                if stop not in matched or augment(matched[stop], seen):
                    matched[stop] = pack
                    return True
        return False

    return sum(1 for pack in range(len(packs)) if augment(pack, set()))


def plan_metrics(assignments, eligibles):
    preferred = sum(1 for stop, sku in assignments if eligibles[stop][0]["sku"] == sku)
    packs = [sku for _, sku in assignments]
    eligible_skus = [{candidate["sku"] for candidate in candidates} for candidates in eligibles]
    worst = min((matched_repairs([sku for sku in packs if sku != recalled], eligible_skus)
                 for recalled in set(packs)), default=0)
    return preferred, worst


def candidate_loads(eligibles):
    singles = [(stop, candidate["sku"]) for stop, candidates in enumerate(eligibles)
               for candidate in candidates]
    loads = [[single] for single in singles]
    for first, (stop_a, sku_a) in enumerate(singles):
        for stop_b, sku_b in singles[first + 1:]:
            if stop_a == stop_b:
                continue
            if sku_a == sku_b:
                stock = next(c["units"] for c in eligibles[stop_a] if c["sku"] == sku_a)
                if len(stock) < VAN_CAPACITY:
                    continue
            loads.append([(stop_a, sku_a), (stop_b, sku_b)])
    return loads


def choose_load(eligibles, serials):
    """Lexicographic on (preferred, worst-case, repairs) is never dominated by another load."""
    best, best_key, best_metrics = None, None, (0, 0)
    for load in candidate_loads(eligibles):
        preferred, worst = plan_metrics(load, eligibles)
        key = (-preferred, -worst, -len(load),
               tuple(sorted((serials[stop], sku) for stop, sku in load)))
        if best_key is None or key < best_key:
            best, best_key, best_metrics = load, key, (preferred, worst)
    return best, best_metrics


def plan(conn, body, role):
    van = van_reference(body.get("van"))
    depot = reference(body.get("depot"), "depot")
    fit_time = number(body.get("fit_time"), "fit_time",
                      picking.MIN_REQUEST_TIME, picking.MAX_REQUEST_TIME)
    stops = parse_route(body.get("route"))
    digest = fingerprint(depot, fit_time, stops)
    existing = conn.execute("SELECT * FROM van_manifests WHERE van=?", (van,)).fetchone()
    if existing is not None:
        if existing["fingerprint"] != digest:
            reject("Van manifest already covers a different route", "van_reuse", 409)
        return json.loads(existing["plan"])
    generation = catalogue.generation(conn)
    readings_by_stop, eligibles, stops_out = [], [], []
    for stop in stops:
        readings, eligible, excluded = screen_stop(conn, stop, fit_time, depot)
        readings_by_stop.append(readings)
        eligibles.append(eligible)
        stops_out.append({
            "serial": stop["serial"], "machine_revision": readings["revision"],
            "preferred_sku": eligible[0]["sku"] if eligible else None,
            "eligible": [{"sku": c["sku"], "score": round(c["score"], 8),
                          "available": len(c["units"]), "certificate": c["certificate"]}
                         for c in eligible],
            "excluded": excluded,
        })
    chosen, (preferred, worst) = choose_load(eligibles, [s["serial"] for s in stops])
    base = {"van": van, "depot": depot, "fit_time": fit_time,
            "catalogue_generation": generation, "stops": stops_out}
    if not chosen:
        return {**base, "load": [], "preferred_count": 0,
                "worst_case_after_recall": 0, "status": "review_required"}
    ordered = sorted(chosen, key=lambda a: (stops[a[0]]["serial"], a[1]))
    taken, load_out = {}, []
    for position, (stop, sku) in enumerate(ordered, 1):
        candidate = next(c for c in eligibles[stop] if c["sku"] == sku)
        unit = candidate["units"][taken.get(sku, 0)]
        taken[sku] = taken.get(sku, 0) + 1
        shortlist = f"{van}-S{position}"
        conn.execute("INSERT INTO shortlists VALUES(?,?,?,?,?,?,?,?)",
                     (shortlist, stops[stop]["serial"], readings_by_stop[stop]["revision"],
                      generation, fit_time, depot, stops[stop]["symptom"], stops[stop]["old_sku"]))
        for cand in eligibles[stop]:
            conn.execute("INSERT INTO shortlisted_packs VALUES(?,?,?,?,?)",
                         (shortlist, cand["sku"], cand["cert_revision"], cand["score"],
                          json.dumps(cand["lanes"], sort_keys=True)))
        load_out.append({"serial": stops[stop]["serial"], "sku": sku, "unit": unit,
                         "preferred": eligibles[stop][0]["sku"] == sku,
                         "shortlist": shortlist, "ticket": f"{van}-P{position}"})
    outcome = {**base, "load": load_out, "preferred_count": preferred,
               "worst_case_after_recall": worst, "status": "planned"}
    conn.execute("INSERT INTO van_manifests VALUES(?,?,?,?,?,?,?)",
                 (van, digest, depot, fit_time, "planned",
                  json.dumps(outcome, ensure_ascii=False, sort_keys=True), None))
    return outcome


def load(conn, body, role):
    van = van_reference(body.get("van"))
    manifest = conn.execute("SELECT * FROM van_manifests WHERE van=?", (van,)).fetchone()
    if manifest is None:
        reject("The van manifest is not known", "unknown_van", 404)
    if manifest["state"] == "loaded":
        return json.loads(manifest["loaded"])
    planned = json.loads(manifest["plan"])
    ready = []
    for entry in planned["load"]:
        saved = picking.shortlist(conn, entry["shortlist"])
        asset, readings = picking.ensure_current(conn, saved)
        failures, cert, units = picking.screen(conn, entry["sku"], asset, readings,
                                               saved["fit_time"], saved["depot"])
        if "sku_recalled" in failures:
            reject("A safety bulletin cancelled fulfillment", "terminal_recall", 409)
        if conn.execute(
            "SELECT 1 FROM pick_tickets WHERE unit=? AND state!='released'", (entry["unit"],)
        ).fetchone():
            reject("Planned unit is held by another ticket", "unit_occupied", 409)
        unit = next((row for row in units if row["unit"] == entry["unit"]), None)
        if unit is None:
            reject("Planned unit is no longer approved stock", "unit_unavailable", 409)
        if failures:
            reject(f"Pack is no longer eligible ({', '.join(failures)})", "ineligible_pack", 409)
        selected = conn.execute(
            "SELECT * FROM shortlisted_packs WHERE shortlist=? AND sku=?",
            (entry["shortlist"], entry["sku"]),
        ).fetchone()
        if selected["cert_revision"] != cert["revision"]:
            reject("Certificate changed since screening", "stale_certificate", 409)
        ready.append((entry, saved, unit, cert))
    tickets = []
    for entry, saved, unit, cert in ready:
        pick = inventory.hold(conn, entry["ticket"], entry["shortlist"], unit, cert["revision"])
        tickets.append({**pick, "serial": saved["serial"]})
    outcome = {"van": van, "state": "loaded", "depot": manifest["depot"],
               "fit_time": manifest["fit_time"],
               "preferred_count": planned["preferred_count"],
               "worst_case_after_recall": planned["worst_case_after_recall"],
               "tickets": tickets}
    conn.execute("UPDATE van_manifests SET state='loaded', loaded=? WHERE van=?",
                 (json.dumps(outcome, ensure_ascii=False, sort_keys=True), van))
    return outcome
