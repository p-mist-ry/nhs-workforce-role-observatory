"""Build the small JSON file the public dashboard reads.

GitHub Pages can only serve files inside /docs, so the output is written
twice: data/dashboard/summary.json (the record) and docs/data/summary.json
(the copy the website loads).

These files are PUBLIC. Unless config/pipeline.yaml publish.evidence_snippets
is true, no sentence quoted from an advert is written: only labels, counts,
dates, the matched lexicon term and the link to the advert on its source site.
"""
from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict

import common


def load(path):
    return list(common.read_jsonl(path)) if path.exists() else []


def last_rows(csv_path, key):
    """Latest feed-collection row per source (other steps also log a source_id)."""
    latest = {}
    if not csv_path.exists():
        return latest
    with open(csv_path, encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            if row.get(key) and row.get("script") == f"collect_{row[key]}":
                latest[row[key]] = row
    return latest


def public_emergence(e):
    """Keep the matched term and the advert link; drop the quoted sentence."""
    return {k: v for k, v in e.items() if k != "sentence"}


def public_pair(p, keep_text=False):
    """Add counts of AI sentences; drop the quoted sentences unless allowed."""
    drop = () if keep_text else ("ai_sentences_added", "ai_sentences_removed")
    out = {k: v for k, v in p.items() if k not in drop}
    out["n_ai_sentences_added"] = len(p.get("ai_sentences_added") or [])
    out["n_ai_sentences_removed"] = len(p.get("ai_sentences_removed") or [])
    return out


def mentions_keyword(rec, keyword):
    """Does the exact term appear in this advert's title or full work text?"""
    obs = rec["observed"]
    text = " ".join((obs.get(f) or {}).get("value") or "" for f in ("title", "description"))
    flags = 0 if keyword.isupper() else re.I      # "AI" must match capitals
    return bool(re.search(r"\b" + r"[\s-]+".join(map(re.escape, keyword.split())) + r"(s|es)?\b", text, flags))


def feed_search_summary(normalized):
    """Latest day's NHS Jobs search matches per term, checked where full text is held."""
    probes = [p for f in common.iter_files(common.PROBES, "*.jsonl") for p in common.read_jsonl(f)
              if p.get("schema") == "feed_search_probe/1"]
    if not probes:
        return None
    latest = max(p["observed_date"] for p in probes)
    today = [p for p in probes if p["observed_date"] == latest]
    source = today[0]["source_id"]
    live = {r.get("source_record_id") for r in normalized
            if r.get("source_id") == source and latest in (r.get("observed_dates") or [])}
    live.discard(None)
    full = {r["source_record_id"]: r for r in normalized
            if r.get("source_id") == source and r.get("text_coverage") == "full"}
    any_term = set()
    terms = []
    for p in sorted(today, key=lambda p: -p["n_matches"]):
        ids = set(p.get("source_record_ids") or [])
        any_term |= ids
        checked = [full[i] for i in ids if i in full]
        terms.append({"probe_id": p["probe_id"], "keyword": p["keyword"],
                      "n_matches": len(ids), "n_matches_live": len(ids & live) if live else None,
                      "n_checked": len(checked),
                      "n_confirmed": sum(mentions_keyword(r, p["keyword"]) for r in checked),
                      "complete": p.get("complete"), "error": p.get("error")})
    return {"date": latest, "source_id": source, "live_adverts": len(live) or None,
            "any_term": len(any_term), "terms": terms,
            "verification": "UNVERIFIED_SEARCH_MATCH"}


def main():
    run_id = common.make_run_id("build_dashboard_data")
    started = common.utc_now_iso()
    d = common.DERIVED
    clusters = load(d / "dedup" / "vacancy_clusters.jsonl")
    rules = load(d / "classified" / "rules_classification.jsonl")
    indicators = load(d / "changes" / "indicators.jsonl")
    signals = load(d / "changes" / "change_signals.jsonl")
    emergence = load(d / "changes" / "term_emergence.jsonl")
    pairs = load(d / "changes" / "role_change_candidates.jsonl")
    genai = [r for f in common.iter_files(d / "genai_runs", "*.jsonl") for r in common.read_jsonl(f)]
    normalized = [r for f in common.iter_files(d / "normalized", "*.jsonl") for r in common.read_jsonl(f)]
    n_obs = sum(len(r.get("observed_dates") or [1]) for r in normalized)
    pcfg = common.load_yaml(common.CONFIG / "pipeline.yaml")
    min_n = int(pcfg["change_detection"]["min_adverts_per_cell"])
    snippets = bool((pcfg.get("publish") or {}).get("evidence_snippets"))

    src_cfg = common.load_yaml(common.CONFIG / "sources.yaml")["sources"]
    runs_by_source = last_rows(common.LOGS / "runs.csv", "source_id")
    sources = []
    for s in src_cfg:
        last = runs_by_source.get(s["source_id"], {})
        sources.append({
            "source_id": s["source_id"], "name": s["name"], "role": s["role"],
            "nation_scope": s.get("nation_scope"), "enabled": bool(s.get("enabled")),
            "endpoint_configured": bool(s.get("endpoint")),
            "last_status": last.get("status") or None, "last_run_utc": last.get("finished_at_utc") or None,
            "last_message": last.get("message") or None,
        })

    by_nation = Counter(c["canonical"]["inferred"]["nation"]["value"] for c in clusters)
    full = [r for r in rules if r.get("text_coverage") == "full"]
    fam = Counter(r["role_family"]["value"] for r in full)
    rel = Counter(x for r in full for x in r["ai"]["relationship_candidates"])
    ai_series = defaultdict(list)
    for i in indicators:
        if i["role_family"] == "ALL":
            ai_series[i["nation"]].append({k: i[k] for k in [
                "month", "n_vacancy_clusters", "share_ai_role_content", "ci95_low", "ci95_high",
                "suppressed_small_n"]})
    ai_by_nation = {}
    for nation in common.NATIONS + [common.UNKNOWN]:
        sub = [r for r in full if r["nation"] == nation]
        k = sum(r["ai"]["headline_ai_role_content"] for r in sub)
        small = len(sub) < min_n
        ai_by_nation[nation] = {"n": len(sub), "n_ai": None if small else k,
                                "share": None if small or not sub else round(k / len(sub), 4),
                                "suppressed_small_n": small}
    pairs = [public_pair(p, keep_text=snippets) for p in pairs]
    if not snippets:
        emergence = [public_emergence(e) for e in emergence]
    interesting = [p for p in pairs if p["n_ai_sentences_added"] or p["n_ai_sentences_removed"]
                   or p["task_categories_added"] or p["task_categories_removed"]]
    interesting.sort(key=lambda p: p["first_seen_b"], reverse=True)

    qa_rows = []
    qa_path = common.LOGS / "qa_log.csv"
    if qa_path.exists():
        with open(qa_path, encoding="utf-8", newline="") as fh:
            qa_rows = list(csv.DictReader(fh))
    last_qa_run = qa_rows[-1]["run_id"] if qa_rows else None
    last_qa = [r for r in qa_rows if r["run_id"] == last_qa_run]
    n_rules = len(full) or 1
    summary = {
        "generated_at_utc": started,
        "versions": common.version_stamp(),
        "caveat": ("Counts are deduplicated job adverts (advertised demand). They are not "
                   "workforce numbers, not posts filled, and not vacancy rates. AI and role measures "
                   "use only adverts whose full text has been read."),
        "sources": sources,
        "totals": {
            "observations": n_obs,
            "vacancy_clusters": len(clusters),
            "vacancies_read_in_full": len(full),
            "vacancies_page_too_brief": sum(1 for r in rules if r.get("text_coverage") == "partial"),
            "cross_posted_clusters": sum(1 for c in clusters if c["n_sources"] > 1),
            "clusters_by_nation": dict(by_nation),
        },
        "role_families": dict(fam.most_common()),
        "ai": {
            "min_cell_size": min_n,
            "by_nation_all_time": ai_by_nation,
            "monthly_series": ai_series,
            "relationship_candidates_rules": dict(rel.most_common()),
            "change_signals": signals,
            "term_emergence": emergence[:100],
            "role_change_examples": interesting[:50],
            "evidence_snippets_published": snippets,
            "feed_search": feed_search_summary(normalized),
        },
        "genai": {"records": len(genai), "by_status": dict(Counter(r.get("status") for r in genai))},
        "quality": {
            "share_nation_unknown": round(by_nation.get(common.UNKNOWN, 0) / (len(clusters) or 1), 4),
            "share_role_family_unknown_or_ambiguous":
                round((fam.get(common.UNKNOWN, 0) + fam.get("AMBIGUOUS", 0)) / n_rules, 4),
            "title_only_refusals": sum(1 for r in full
                                       if r["role_family"]["reason"] == "TITLE_ONLY_EVIDENCE_INSUFFICIENT"),
            "last_qa_run_id": last_qa_run,
            "last_qa_failures": [r for r in last_qa if r["status"] == "FAIL"],
            "last_qa_checks": len(last_qa),
        },
    }
    common.write_json(common.DASHBOARD / "summary.json", summary)
    common.write_json(common.DOCS_DATA / "summary.json", summary)
    common.log_run(run_id, "build_dashboard_data", started, "OK", "", len(rules), 1,
                   "wrote data/dashboard/summary.json and docs/data/summary.json")
    print("dashboard data written")


if __name__ == "__main__":
    main()
