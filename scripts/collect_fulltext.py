"""Read the full text of each live NHS Jobs advert into the PRIVATE vault.

The feed gives only a short extract. This step opens each advert's own public
page once per advert version and stores the parts that describe the work.

Basis: copies are made only for computational analysis in non-commercial
research (Copyright, Designs and Patents Act 1988, s.29A). They carry an
acknowledgement, are stored only in the private vault, and are never published.

What is stored: job summary, main duties, job responsibilities, person
specification, 'About us' (kept apart as employer text) and key facts (salary,
band, contract, working pattern). The contact section is never stored; e-mail
addresses and phone numbers elsewhere are redacted. Attached documents are not
read.

Politeness and safety
  * one request at a time, with the pause set in config/sources.yaml;
  * a time budget per run; adverts closing soonest are read first and the rest
    carry over to the next day;
  * stops after repeated failures, or if pages can no longer be understood.

Settings: config/pipeline.yaml -> fulltext
Output (append-only): fulltext/<source_id>/<date>/<run_id>_<batch>.jsonl.gz
"""
from __future__ import annotations

import os
import re
import time
import urllib.error
import urllib.parse
from collections import Counter
from html.parser import HTMLParser

import collect_core as cc
import common

SECTION_IDS = {"job_overview": "job_summary", "job_description": "main_duties",
               "job_description_large": "job_responsibilities", "about_organisation": "about_us"}
FACT_HEADINGS = {"date posted", "pay scheme", "band", "grade", "salary", "contract",
                 "duration", "working pattern", "reference number"}
CRITERION_ID = re.compile(r"^([a-z]+)_skill_(\d+)_criteria_(\d+)$")
CATEGORY_ID = re.compile(r"^skill_category_(\d+)$")
VOID = {"br", "img", "input", "hr", "meta", "link", "source", "wbr"}
BLOCK = {"p", "li", "ul", "ol", "br", "div", "h1", "h2", "h3", "h4", "tr"}
ACKNOWLEDGEMENT = "Source: NHS Jobs (NHS Business Services Authority) and the advertising employer"
MAX_ATTEMPTS = 3                 # for pages that open but cannot be understood
MAX_CONSECUTIVE_FAILURES = 5


SOFT = "\x1f"      # a line break inside the page's text, meaning not yet known


def tidy(parts):
    """Join text. Pasted text often wraps mid-sentence, so a line break inside
    the text counts only when it is a blank line, or a sentence or bullet follows."""
    text = "".join(parts)
    text = re.sub(rf"{SOFT}[ \t]*{SOFT}[\s{SOFT}]*", "\n", text)
    text = re.sub(rf"(?<=[.:;!?])[ \t]*{SOFT}[ \t]*(?=[A-Z0-9])", "\n", text)
    text = re.sub(rf"{SOFT}[ \t]*(?=[\u2022\u00b7\u25aa\u25cf*\u2013-][ \t])", "\n", text)
    text = text.replace(SOFT, " ")
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln) or None


class AdvertPage(HTMLParser):
    """Collects only named sections. Anything else, including contacts, is ignored."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sections, self.facts, self.headings = {}, {}, []
        self.criteria, self.categories = {}, {}
        self._name = self._buf = self._tag = None
        self._kind, self._depth = None, 0
        self._pending_fact = None

    # -- capture control
    def _begin(self, kind, name, tag):
        self._kind, self._name, self._tag, self._depth, self._buf = kind, name, tag, 1, []

    def _finish(self):
        text = tidy(self._buf)
        kind, name = self._kind, self._name
        self._kind = self._name = self._tag = self._buf = None
        self._depth = 0
        if not text:
            return
        store = {"section": self.sections, "fact": self.facts,
                 "criterion": self.criteria, "category": self.categories}.get(kind)
        if store is not None:
            store.setdefault(name, text)          # page repeats blocks for mobile: keep the first
        elif kind == "heading":
            if name in ("h1", "h2"):
                if text not in self.headings:
                    self.headings.append(text)
            key = text.casefold()
            self._pending_fact = key if name == "h3" and key in FACT_HEADINGS else None

    def handle_starttag(self, tag, attrs):
        eid = dict(attrs).get("id") or ""
        if self._kind == "section" and (eid or tag in ("h2", "details")):
            self._finish()                        # next part of the page has begun
        if self._kind:
            if tag == self._tag and tag not in VOID:
                self._depth += 1
            if tag in BLOCK:
                self._buf.append("\n")
            return
        if eid in SECTION_IDS:
            self._begin("section", SECTION_IDS[eid], tag)
        elif CRITERION_ID.match(eid):
            kind, cat, n = CRITERION_ID.match(eid).groups()
            self._begin("criterion", (int(cat), kind, int(n)), tag)
        elif CATEGORY_ID.match(eid):
            self._begin("category", int(CATEGORY_ID.match(eid).group(1)), tag)
        elif tag in ("h1", "h2", "h3"):
            self._begin("heading", tag, tag)
        elif tag == "p" and self._pending_fact:
            self._begin("fact", self._pending_fact, tag)
            self._pending_fact = None

    def handle_endtag(self, tag):
        if not self._kind:
            return
        if tag in BLOCK:
            self._buf.append("\n")
        if tag == self._tag:
            self._depth -= 1
            if self._depth <= 0:
                self._finish()
        elif self._kind == "section" and tag == "div" and self._tag != "div":
            self._finish()                        # the container closed: section is over

    def handle_data(self, data):
        if self._kind:
            data = data.replace("\r\n", "\n").replace("\r", "\n")
            self._buf.append(re.sub(r"[^\S\n]+", " ", data).replace("\n", SOFT))

    def close(self):
        super().close()
        if self._kind:
            self._finish()


def parse_page(html):
    p = AdvertPage()
    p.feed(html)
    p.close()
    sections = dict(p.sections)
    lines = []
    for cat in sorted({k[0] for k in p.criteria}):
        name = p.categories.get(cat, f"Category {cat}")
        for kind in sorted({k[1] for k in p.criteria if k[0] == cat}, key=lambda x: (x != "essential", x)):
            lines.append(f"{name} ({kind}):")
            lines += [p.criteria[k] for k in sorted(p.criteria) if k[0] == cat and k[1] == kind]
    if lines:
        sections["person_specification"] = "\n".join(lines)
    return {"sections": sections, "facts": p.facts, "page_headings": p.headings}


def page_problem(parsed, advert):
    """None if the page shows the advert we asked for and describes the work, else why not.

    Adverts sent to NHS Jobs from a trust's own recruitment system show the
    trust's reference on the page, not the one in the web address. So the page
    is recognised by either reference, or by the advert's title.
    """
    ref = common.norm_key(parsed["facts"].get("reference number"))
    known = {common.norm_key(url_reference(advert["url"])), common.norm_key(advert.get("reference"))} - {""}
    title = common.norm_key(advert.get("title"))
    same_title = bool(title) and title in {common.norm_key(h) for h in parsed["page_headings"]}
    if not (ref in known or same_title):
        return "not recognised as this advert"
    if not (parsed["sections"].get("main_duties") or parsed["sections"].get("job_responsibilities")):
        return "no duties found"
    return None


def url_reference(url):
    return urllib.parse.unquote(urllib.parse.urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])


# ------------------------------------------------------------------ what to read
def live_adverts(source_id):
    """Adverts in the most recent feed collection: list of raw_observation records."""
    by_id, latest = {}, []
    for f in sorted((common.OBSERVATIONS / source_id).glob("*/*.jsonl")):
        latest = []
        for r in common.read_jsonl(f):
            if r.get("schema") == "raw_observation/1":
                by_id[r["observation_id"]] = {
                    "id": r.get("source_record_id"), "url": r.get("record_url"),
                    "title": (r.get("mapped") or {}).get("title"),
                    "reference": cc.get_path(r.get("raw") or {}, "reference"),
                    "sha": r["content_sha256_original"], "observation_id": r["observation_id"],
                    "closing": (r.get("mapped") or {}).get("closing_date_text") or "9999"}
                latest.append(r["observation_id"])
            elif r.get("schema") == "raw_sighting_batch/1":
                latest += r.get("items") or []
            elif r.get("schema") == "raw_sighting/1":
                latest.append(r.get("same_content_as"))
    return [by_id[i] for i in dict.fromkeys(latest) if i in by_id and by_id[i]["id"] and by_id[i]["url"]]


def already_read(source_id):
    """({(advert id, version)} settled, {advert ids with text}, {(id, version): failed attempts})."""
    settled, have_text, attempts = set(), set(), {}
    for r in common.iter_advert_pages(source_id):
        key = (r["source_record_id"], r["content_sha256_original"])
        if r["page_status"] == "PARSED":
            settled.add(key)
            have_text.add(r["source_record_id"])
        elif r["page_status"] == "GONE":
            settled.add(key)
        else:
            attempts[key] = attempts.get(key, 0) + 1
            if attempts[key] >= MAX_ATTEMPTS:
                settled.add(key)
    return settled, have_text


def reading_list(source_id, hosts):
    settled, have_text = already_read(source_id)
    todo, off_site = [], 0
    for a in live_adverts(source_id):
        if (a["id"], a["sha"]) in settled:
            continue
        parts = urllib.parse.urlsplit(a["url"])
        if parts.scheme != "https" or parts.hostname not in hosts:
            off_site += 1
            continue
        todo.append(a)
    # never read before first, then changed adverts; soonest closing first
    todo.sort(key=lambda a: (a["id"] in have_text, a["closing"], a["id"]))
    return todo, off_site


# ------------------------------------------------------------------ main
def run(source_id, settings, defaults, run_id, started):
    todo, off_site = reading_list(source_id, set(settings.get("allowed_hosts") or []))
    minutes = float(os.environ.get("FULLTEXT_MAX_MINUTES") or settings.get("max_minutes", 60))
    deadline = time.monotonic() + minutes * 60
    cap = int(settings.get("max_pages", 4000))
    batch_size = int(settings.get("batch_size", 250))
    delay = float(defaults.get("min_seconds_between_requests", 3))
    day = started[:10]
    batch, n_batch = [], 0
    counts = {"PARSED": 0, "UNPARSED": 0, "GONE": 0}
    failures = consecutive = 0
    problems = Counter()
    stop = None

    def flush():
        nonlocal batch, n_batch
        if batch:
            n_batch += 1
            common.write_jsonl(common.FULLTEXT / source_id / day / f"{run_id}_{n_batch:03d}.jsonl.gz",
                               batch, exclusive=True)
            batch = []

    try:
        for i, a in enumerate(todo[:cap]):
            if time.monotonic() >= deadline:
                break
            if defaults.get("respect_robots_txt", True) and not cc.robots_allows(a["url"], defaults["user_agent"]):
                stop = "robots.txt does not allow advert pages"
                break
            if i:
                time.sleep(delay)
            parsed, page_sha, status = {"sections": {}, "facts": {}, "page_headings": []}, None, None
            problem = None
            try:
                status, body = cc.fetch(a["url"], defaults)
                consecutive = 0
                html = body.decode("utf-8", errors="replace")
                page_sha = common.sha256_text(html)
                parsed = parse_page(html)
                problem = page_problem(parsed, a)
                page_status = "UNPARSED" if problem else "PARSED"
                if problem:
                    problems[problem] += 1
            except urllib.error.HTTPError as exc:
                if exc.code not in (404, 410):
                    failures, consecutive = failures + 1, consecutive + 1
                    if exc.code in (401, 403, 429) or consecutive >= MAX_CONSECUTIVE_FAILURES:
                        stop = f"the site refused or failed (HTTP {exc.code})"
                        break
                    continue
                status, page_status, consecutive = exc.code, "GONE", 0
            except (urllib.error.URLError, OSError) as exc:
                failures, consecutive = failures + 1, consecutive + 1
                if consecutive >= MAX_CONSECUTIVE_FAILURES:
                    stop = f"{consecutive} failures in a row: {type(exc).__name__}"
                    break
                continue
            if page_status != "PARSED":           # keep no text from a page we do not understand
                parsed = {"sections": {}, "facts": {}, "page_headings": parsed["page_headings"]}
            clean, n_red = common.redact_structure(parsed)
            counts[page_status] += 1
            batch.append({
                "schema": "advert_page/1",
                "observation_id": common.sha256_text(f"{source_id}|page|{a['id']}|{run_id}")[:24],
                "run_id": run_id, "source_id": source_id, "observed_date": day,
                "retrieved_at_utc": common.utc_now_iso(), "request_url": a["url"], "http_status": status,
                "source_record_id": a["id"], "feed_observation_id": a["observation_id"],
                "content_sha256_original": a["sha"], "page_sha256": page_sha,
                "page_status": page_status, "problem": problem, "redactions": n_red,
                "acknowledgement": ACKNOWLEDGEMENT, "versions": common.version_stamp(), **clean})
            if len(batch) >= batch_size:
                flush()
                print(f"{sum(counts.values())} of {len(todo)} pages read")
            read = counts["PARSED"] + counts["UNPARSED"]
            if read >= 20 and counts["PARSED"] < read / 2:
                stop = "most pages could not be understood; the page layout may have changed"
                break
    finally:
        flush()
    done = sum(counts.values())
    msg = (f"{counts['PARSED']} adverts read in full, {counts['GONE']} no longer available, "
           f"{counts['UNPARSED']} not understood, {failures} failed; "
           f"{max(0, len(todo) - done)} still to read")
    if problems:
        msg += "; reasons not understood: " + ", ".join(f"{k} ({v})" for k, v in problems.most_common())
    if off_site:
        msg += f"; {off_site} on other sites skipped"
    if stop:
        msg += f"; STOPPED EARLY: {stop}"
    return ("PARTIAL" if stop else "OK"), len(todo), done, msg


def main():
    run_id = common.make_run_id("collect_fulltext")
    started = common.utc_now_iso()
    settings = (common.load_yaml(common.CONFIG / "pipeline.yaml") or {}).get("fulltext") or {}
    source_id = settings.get("source_id", "nhsjobs")
    try:
        if settings.get("enabled") is not True:
            raise cc.Blocked("fulltext.enabled is not true")
        if not settings.get("legal_basis_confirmed_on"):
            raise cc.Blocked("fulltext.legal_basis_confirmed_on is not filled in")
        src, defaults = cc.load_source(source_id)
        problems = cc.preflight(src, defaults)
        if problems:
            raise cc.Blocked("source not configured: " + "; ".join(problems))
        if common.storage_problem():
            raise cc.Blocked(common.storage_problem())
        status, n_in, n_out, msg = run(source_id, settings, defaults, run_id, started)
    except cc.Blocked as exc:
        status, n_in, n_out, msg = "BLOCKED", 0, 0, str(exc)
    common.log_run(run_id, "collect_fulltext", started, status, source_id, n_in, n_out, msg)
    print(f"{status}: {msg}")


if __name__ == "__main__":
    main()
