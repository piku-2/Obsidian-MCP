"""Read-only recall over verified claims and archived Markdown."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
import json
import logging
import re
import sqlite3
import unicodedata
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from recall_store import LATEST, calendar_date, database
from vault import VaultError

LOGGER = logging.getLogger(__name__)
TOKYO = ZoneInfo("Asia/Tokyo")
DATE = re.compile(r"(?<!\d)(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?")
QUOTE = re.compile(r"原文|引用|なんて書い|何と書い|何と言|発言|verbatim|\bquote\b")
PLAN = re.compile(r"予定|つもり|計画|\bplan(?:ned)?\b")
HISTORY = re.compile(r"記録上|いつ|当時|以前|帰宅後|何回|履歴|過去|\bhistory\b|\bwhen\b")
CURRENT = re.compile(r"今|現行|現在|もう|手続き済み|\bcurrent\b|\bnow\b")
FIELDS = {
    "inference.model": re.compile(r"モデル|プロバイダ|\bmodel\b|\bprovider\b"),
    "inference.opinion": re.compile(r"応答|感想|評価|\bopinion\b"),
    "education.leave": re.compile(r"休学|leave of absence"),
    "work.opinion": re.compile(r"評価|感想|どう思|レビュー|\breview\b|\bopinion\b"),
    "work.watched": re.compile(r"見た日|観た日|鑑賞|何回|\bwatched\b"),
}
MULTIPLE = {"work.opinion", "work.watched", "inference.opinion"}
MEDIA = {"movie": ("映画", "movie"), "manga": ("漫画", "マンガ", "manga")}


def normalize(text):
    return unicodedata.normalize("NFKC", text).casefold().strip()


def notes_url(vault_name, path):
    return "obsidian://open?" + urlencode({"vault": vault_name, "file": path})


def archived_text(conn, lookup, vault_name, metadata_only, offset, max_chars):
    kind, key = lookup.split(":", 1)
    if kind == "evidence":
        item = conn.execute("""
            SELECT version_id, start_byte, end_byte FROM evidence WHERE evidence_id = ?
        """, (key,)).fetchone()
        if not item:
            raise VaultError("Evidence not found.")
        version_id = item["version_id"]
    else:
        item = None
        version_id = key
    version = conn.execute("""
        SELECT v.*, (SELECT path FROM source_observations AS o WHERE o.version_id = v.version_id
                      ORDER BY observed_at, rowid LIMIT 1) AS path
          FROM source_versions AS v WHERE version_id = ?
    """, (version_id,)).fetchone()
    if not version:
        raise VaultError("Source version not found.")
    result = {
        "id": lookup, "version_id": version_id, "path": version["path"],
        "revision": version["sha256"], "recorded_at": version["recorded_at"],
    }
    if version["path"]:
        result["url"] = notes_url(vault_name, version["path"])
    if item:
        result.update(dict(item), evidence_id=key)
    if not metadata_only:
        raw = version["body"]
        if item:
            raw = raw[item["start_byte"]:item["end_byte"]]
        content = raw.decode("utf-8")
        if offset is None and max_chars is None:
            result["text"] = content
        else:
            start = offset or 0
            end = start + (max_chars or 4000)
            result.update(text=content[start:end], next_offset=end if end < len(content) else None)
    return result


def select_claims(conn, as_of, known_on, period_from, period_to, mode):
    evidence = defaultdict(list)
    for item in conn.execute("""
        SELECT ce.claim_id, e.*, substr(v.body, e.start_byte + 1, e.end_byte - e.start_byte) AS quote,
               (SELECT path FROM source_observations AS o WHERE o.version_id = v.version_id
                 ORDER BY observed_at, rowid LIMIT 1) AS path
          FROM claim_evidence AS ce JOIN evidence AS e USING (evidence_id)
          JOIN source_versions AS v USING (version_id)
         WHERE ? IS NULL OR evidence_on <= ?
         ORDER BY ce.claim_id, v.recorded_at, e.start_byte, e.evidence_id
    """, (known_on, known_on)):
        value = dict(item)
        value.pop("claim_id")
        value["quote"] = value["quote"].decode("utf-8")
        evidence[item["claim_id"]].append(value)

    claims = []
    for item in conn.execute("""
        SELECT c.*, s.kind, s.label
          FROM claims AS c JOIN subjects AS s USING (subject_id)
         WHERE (SELECT decision FROM claim_reviews AS r WHERE r.claim_id = c.claim_id
                  ORDER BY recorded_at DESC, rowid DESC LIMIT 1) = 'accepted'
         ORDER BY c.asserted_on, c.claim_id
    """):
        if not evidence[item["claim_id"]]:
            continue
        claim = dict(item)
        claim["detail"] = json.loads(claim["detail"])
        asserted = claim["asserted_on"]
        event = claim["detail"].get("event_on")
        if as_of and (asserted or event) and (asserted or event) > as_of:
            continue
        if mode == "current":
            start = claim["effective_from"]
            end = claim["effective_to"]
            if (start and start > as_of) or (end and end <= as_of):
                continue
        record_date = event or asserted
        if ((period_from and (not record_date or record_date < period_from))
                or (period_to and (not record_date or record_date >= period_to))):
            continue
        claim["evidence"] = evidence[claim["claim_id"]]
        claims.append(claim)
    return claims


def terms(value):
    return re.findall(r"[a-z0-9][a-z0-9_.-]*|[一-龯々ァ-ヶー]{2,}", normalize(value))


def keywords(query, options):
    return sum(1 for word in set(terms(query)) if len(word) >= 2 and word in options)


@lru_cache(maxsize=1)
def load_encoder(directory):
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(directory, device="cpu", local_files_only=True, trust_remote_code=False)


def semantic_candidates(directory, query, texts):
    if not directory or not texts:
        return []
    try:
        model = load_encoder(directory)
        vectors = model.encode([query, *texts], normalize_embeddings=True)
        scores = vectors[1:] @ vectors[0]
        return [int(index) for index in scores.argsort()[::-1] if scores[index] >= 0.55][:5]
    except (ImportError, OSError, ValueError, RuntimeError):
        LOGGER.warning("Local recall embedding model unavailable. Using lexical search.")
        return []


def structured_candidates(conn, claims, query, embedding_model):
    names = defaultdict(list)
    for alias in conn.execute("SELECT subject_id, alias FROM aliases"):
        names[alias["subject_id"]].append(normalize(alias["alias"]))
    for claim in claims:
        names[claim["subject_id"]].append(normalize(claim["label"]))
    matched_subjects = {subject for subject, aliases in names.items()
                        if any(alias and alias in query for alias in aliases)}
    requested_media = {medium for medium, words in MEDIA.items()
                       if any(word in query for word in words)}
    fields = {field for field, pattern in FIELDS.items() if pattern.search(query)}
    if QUOTE.search(query) and "inference.model" in fields:
        fields.add("inference.opinion")
        fields.discard("inference.model")
    scoped = []
    matching_fields = set()
    for claim in claims:
        if matched_subjects and claim["subject_id"] not in matched_subjects:
            continue
        medium = claim["detail"].get("media")
        if medium and requested_media and medium not in requested_media:
            continue
        if fields and claim["field"] not in fields:
            continue
        scoped.append(claim)
        combined = normalize(" ".join([claim["field"], claim["label"], *names[claim["subject_id"]],
                                      json.dumps(claim["detail"], ensure_ascii=False),
                                      *(item["quote"] for item in claim["evidence"])]))
        if keywords(query, combined) or matched_subjects or fields:
            matching_fields.add((claim["subject_id"], claim["field"]))
    if not matching_fields:
        texts = [" ".join([claim["label"], claim["field"],
                           *(item["quote"] for item in claim["evidence"])]) for claim in scoped]
        for index in semantic_candidates(embedding_model, query, texts):
            claim = scoped[index]
            matching_fields.add((claim["subject_id"], claim["field"]))
    return [claim for claim in scoped if (claim["subject_id"], claim["field"]) in matching_fields]


def raw_matches(conn, query):
    matches = []
    words = sorted(set(terms(query)), key=lambda word: (-len(word), word))
    if not words:
        return []
    for row in conn.execute(f"""
        SELECT o.path, o.version_id, v.body FROM ({LATEST}) AS o
          JOIN source_versions AS v USING (version_id) ORDER BY o.path
    """):
        content = row["body"].decode("utf-8")
        folded = normalize(content)
        path = normalize(row["path"])
        word = next((part for part in [query, *words] if part in folded or part in path), None)
        if word is None:
            continue
        # Match original lines to keep the excerpt byte-for-byte identical to the stored text.
        quote = next((line for line in content.splitlines() if word in normalize(line)), "")
        matches.append((-(len(word) + (10 if word == query else 0)), {
            "evidence": [{"version_id": row["version_id"], "path": row["path"],
                          "quote": quote, "evidence_on": None}],
        }))
    return [match for _, match in sorted(matches, key=lambda value: value[0])]


def resolve_current(claims, relations):
    by_id = {claim["claim_id"]: claim for claim in claims}
    excluded = set()
    for link in relations:
        later = by_id.get(link["claim_id"])
        earlier = by_id.get(link["prior_claim_id"])
        if not later or not earlier:
            continue
        if link["relation"] == "corrects" or (
            later["field"] not in MULTIPLE
            and (later["status"] != "planned" or earlier["status"] == "planned")
        ):
            excluded.add(earlier["claim_id"])
    return [claim for claim in claims if claim["claim_id"] not in excluded]


def recall(path, vault_name, query, mode="auto", as_of=None, known_on=None, period_from=None,
           period_to=None, max_items=5, max_excerpt_chars=1200, *, embedding_model=None):
    query = normalize(query)
    if not query or len(query) > 1024:
        raise VaultError("Provide a query of 1–1024 characters.")
    if mode not in {"auto", "current", "history", "quote"}:
        raise VaultError("Unsupported recall mode.")
    if not 1 <= max_items <= 50 or not 0 <= max_excerpt_chars <= 12000:
        raise VaultError("Use 1–50 items and 0–12000 excerpt characters.")
    ambiguity = None
    try:
        for value in (as_of, known_on, period_from, period_to):
            calendar_date(value)
        date_mentions = list(DATE.finditer(query))
        if mode == "auto":
            if QUOTE.search(query):
                mode = "quote"
            elif HISTORY.search(query) or period_from or period_to:
                mode = "history"
            else:
                mode = "current"
            if date_mentions and not any((as_of, known_on, period_from, period_to)):
                if len(date_mentions) == 1:
                    year, month, day = map(int, date_mentions[0].groups())
                    mentioned = date(year, month, day)
                    if mode == "current":
                        as_of = mentioned.isoformat()
                    else:
                        period_from = mentioned.isoformat()
                        period_to = (mentioned + timedelta(days=1)).isoformat()
                else:
                    ambiguity = "Specify as_of or an explicit period for multiple dates."
            elif not any((as_of, known_on, period_from, period_to)) and re.search(
                r"\d{1,2}月\d{1,2}日|\b(yesterday|last week)\b|昨日|先月|先週", query
            ):
                ambiguity = "Specify the calendar period for this time expression."
        if period_from and period_to and period_from >= period_to:
            raise ValueError("period_to must follow period_from.")
    except ValueError as error:
        raise VaultError(str(error)) from None

    explicit_time = any((as_of, known_on, period_from, period_to)) or bool(date_mentions)
    if mode == "current" and as_of is None:
        as_of = datetime.now(TOKYO).date().isoformat()

    try:
        with database(path, read_only=True) as conn:
            claims = select_claims(conn, as_of, known_on, period_from, period_to, mode)
            candidates = structured_candidates(conn, claims, query, embedding_model)
            if mode == "history" and PLAN.search(query):
                candidates = [claim for claim in candidates if claim["status"] == "planned"]
            if mode == "quote":
                if "本人" in query or re.search(r"\bowner\b", query):
                    candidates = [claim for claim in candidates if claim["provenance"] == "owner_statement"]
                if any(claim["status"] == "opinion" for claim in candidates) and not PLAN.search(query):
                    candidates = [claim for claim in candidates if claim["status"] == "opinion"]
            relations = [dict(row) for row in conn.execute("SELECT * FROM claim_relations")]
            if mode == "current":
                candidates = resolve_current(candidates, relations)
            if not candidates and not explicit_time and not CURRENT.search(query) and mode != "quote":
                candidates = raw_matches(conn, query)
    except (sqlite3.Error, ValueError) as error:
        raise VaultError("Recall database is unavailable.") from error

    groups = defaultdict(list)
    for claim in candidates:
        if "claim_id" in claim:
            claim["relations"] = [link for link in relations if link["claim_id"] == claim["claim_id"]]
            groups[claim["subject_id"], claim["field"]].append(claim)
    if mode == "current":
        conflicting = any(len({json.dumps(c["detail"], sort_keys=True) for c in group}) > 1
                          for (_, field), group in groups.items() if field not in MULTIPLE)
        if conflicting:
            ambiguity = "Conflicting accepted records have no applicable update or correction."
    if len({field for _, field in groups}) > 1 and not any(
        token in query for token in ("それぞれ", "すべて", "まとめ", "each", "all ")
    ):
        ambiguity = ambiguity or "Specify which topic or kind of record you mean."
    subjects = {claim["subject_id"]: claim["label"] for claim in candidates if "claim_id" in claim}
    if mode == "current" and len(set(subjects.values())) > 1 and not any(
        token in query for token in ("それぞれ", "すべて", "まとめ", "each", "all ")
    ):
        ambiguity = ambiguity or "Specify which subject you mean."

    truncated = len(candidates) > max_items
    items = candidates[:max_items]
    for item in items:
        for evidence in item["evidence"]:
            quote = evidence["quote"]
            evidence["quote"] = quote[:max_excerpt_chars]
            max_excerpt_chars -= len(evidence["quote"])
            truncated |= len(quote) != len(evidence["quote"])
            if evidence["path"]:
                evidence["url"] = notes_url(vault_name, evidence["path"])
    result = {"result": "ambiguous" if ambiguity else "ok" if items else "no_evidence",
              "mode_used": mode, "items": items, "truncated": truncated}
    if ambiguity:
        result["ambiguity"] = ambiguity
    return result
