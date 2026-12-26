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
MONTH_DAY = re.compile(r"(?<!\d)(\d{1,2})月\s*(\d{1,2})日")
QUOTE = re.compile(r"原文|引用|なんて書い|何と書い|何と言|発言|verbatim|\bquote\b")
PLAN = re.compile(r"予定|つもり|計画|\bplan(?:ned)?\b")
HISTORY = re.compile(r"記録上|いつ|当時|以前|帰宅後|何回|履歴|過去|\bhistory\b|\bwhen\b")
CURRENT = re.compile(r"今|現行|現在|もう|手続き済み|\bcurrent\b|\bnow\b")
CHECK = re.compile(r"確認(?:された|できた|できている|した|済み|済)|検証(?:した|済み)|verification|verified|confirmed")
UNCHECKED = re.compile(r"未確認|確認でき(?:ていない|なかった|ず)|確認していない|未検証|\bnot (?:yet )?(?:confirmed|verified)\b|\bunconfirmed\b")
RESPONSE = re.compile(r"応答|返信|\brepl(?:y|ies)\b|\bresponse\b")
FIELDS = {
    "inference.model": re.compile(r"モデル|プロバイダ|\bmodel\b|\bprovider\b"),
    "inference.opinion": re.compile(r"感想|評価|\bopinion\b"),
    "education.leave": re.compile(r"休学|leave of absence"),
    "work.opinion": re.compile(r"評価|感想|どう思|レビュー|\breview\b|\bopinion\b"),
    "work.watched": re.compile(r"見た日|観た日|鑑賞|何回|\bwatched\b"),
}
MULTIPLE = {"work.opinion", "work.watched", "inference.opinion"}
MEDIA = {"movie": ("映画", "movie"), "manga": ("漫画", "マンガ", "manga")}
QUERY_WORDS = {
    "サーバー", "記録", "記録上", "応答", "確認", "確認済", "確認済み", "済み", "実際",
    "状況", "状態", "結果", "本人", "開始", "当初", "それぞれ", "版",
    "a", "an", "are", "did", "does", "for", "has", "i", "is", "it", "of", "on", "the", "to",
    "was", "were", "what", "whether", "with", "you", "check", "response",
}


def normalize(text):
    return unicodedata.normalize("NFKC", text).casefold().strip()


def collection_priority(path: str) -> int:
    if not isinstance(path, str) or not path:
        return 1
    while path.startswith("./"):
        path = path[2:]
    if "/" not in path and path in {"AGENTS.md", "MEMORY.md", "SOUL.md", "USER.md"}:
        return 0
    if path.startswith(("Profile/", "Projects/", "Automations/", "System/")):
        return 0
    if path.startswith(("Daily/", "Entertainment/")):
        return 2
    return 1


def item_collection_tier(item):
    evidence = item.get("evidence")
    if not evidence:
        return 1
    if "claim_id" in item:
        paths = [entry.get("path") for entry in evidence]
    else:
        paths = [evidence[0].get("path")]
    return min(collection_priority(path) for path in paths)


def notes_url(vault_name, path):
    return "obsidian://open?" + urlencode({"vault": vault_name, "file": path})


MODEL_GENERATED_PREFIXES = ("AI/Muse/memory/people/", "AI/Muse/memory/groups/")


def annotate_generated_memory(evidence):
    """Mark Muse people/groups citations so they are not read as owner statements."""
    path = evidence.get("path")
    if isinstance(path, str) and path.startswith(MODEL_GENERATED_PREFIXES):
        evidence["source_type"] = "model_generated"
        evidence["source_note"] = "モデル生成。本人の申告ではない。"


def archived_text(conn, lookup, vault_name, metadata_only, offset, max_chars):
    kind, key = lookup.split(":", 1)
    bounds = None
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
        if kind == "version" and ":" in key:
            try:
                version_id, start, end = key.split(":")
                bounds = int(start), int(end)
            except ValueError:
                raise VaultError("Use a version identifier followed by two integer byte offsets.") from None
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
    raw = version["body"]
    if bounds is not None:
        start, end = bounds
        if not 0 <= start < end <= len(raw):
            raise VaultError("Byte range is outside the archived note or empty.")
        try:
            raw[:start].decode("utf-8")
            raw[:end].decode("utf-8")
        except UnicodeDecodeError:
            raise VaultError("Byte offsets must be on UTF-8 character boundaries.") from None
        raw = raw[start:end]
    if not metadata_only:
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
    return set(re.findall(r"[a-z0-9]+(?:[_.-][a-z0-9]+)*|[一-龯々]{2,}|[ァ-ヶー]{2,}",
                          normalize(value))) - QUERY_WORDS


def contains(text, word):
    if word.isascii():
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", text))
    return word in text


def query_topics(query, aliases):
    remaining = DATE.sub(" ", query)
    for pattern in (MONTH_DAY, QUOTE, PLAN, HISTORY, CURRENT, CHECK, UNCHECKED):
        remaining = pattern.sub(" ", remaining)
    for field, pattern in FIELDS.items():
        # A field-specific term such as 休学 can be the topic itself.
        if field != "education.leave":
            remaining = pattern.sub(" ", remaining)
    for word in sorted(aliases | {value for words in MEDIA.values() for value in words},
                       key=len, reverse=True):
        if contains(remaining, word):
            remaining = remaining.replace(word, " ")
    return terms(remaining)


@lru_cache(maxsize=1)
def load_encoder(directory):
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(directory, device="cpu", local_files_only=True, trust_remote_code=False)


def semantic_candidates(directory, query, texts, paths=None):
    if not directory or not texts:
        return []
    try:
        model = load_encoder(directory)
        vectors = model.encode([query, *texts], normalize_embeddings=True)
        scores = vectors[1:] @ vectors[0]
        ranked = [
            int(index) for index in range(len(texts))
            if scores[index] >= 0.55
        ]
        if paths is None:
            paths = [None] * len(texts)
        ranked.sort(key=lambda index: (
            -round(float(scores[index]), 2),
            collection_priority(paths[index] if index < len(paths) else None),
        ))
        return ranked[:5]
    except (ImportError, OSError, ValueError, RuntimeError):
        LOGGER.warning("Local recall embedding model unavailable. Using lexical search.")
        return []


def structured_candidates(conn, claims, query, embedding_model):
    names = defaultdict(set)
    for item in conn.execute("SELECT subject_id, alias FROM aliases UNION SELECT subject_id, label FROM subjects"):
        names[item["subject_id"]].add(normalize(item["alias"]))
    matched_subjects = {subject for subject, aliases in names.items()
                        if any(alias and contains(query, alias) for alias in aliases)}
    aliases = {alias for subject in matched_subjects for alias in names[subject]
               if alias and contains(query, alias)}
    requested_media = {medium for medium, words in MEDIA.items()
                       if any(word in query for word in words)}
    fields = {field for field, pattern in FIELDS.items() if pattern.search(query)}
    if QUOTE.search(query) and "inference.opinion" in fields:
        fields.discard("inference.model")
    topics = query_topics(query, aliases)
    scoped = []
    matching_fields = set()
    for claim in claims:
        if matched_subjects and claim["subject_id"] not in matched_subjects:
            continue
        medium = claim["detail"].get("media")
        if claim["kind"] == "work" and requested_media and medium not in requested_media:
            continue
        if fields and claim["field"] not in fields:
            continue
        combined = normalize(" ".join([json.dumps(claim["detail"], ensure_ascii=False),
                                      *(item["quote"] for item in claim["evidence"])]))
        if RESPONSE.search(query) and not RESPONSE.search(combined):
            continue
        scoped.append(claim)
        if (topics and all(contains(combined, word) for word in topics)
                or not topics and matched_subjects and (
                    fields or QUOTE.search(query) or RESPONSE.search(query)
                    or PLAN.search(query) and claim["status"] == "planned"
                )):
            matching_fields.add((claim["subject_id"], claim["field"]))
    if (not matching_fields and len(matched_subjects) == 1
            and not any(word.isascii() or re.search(r"[ァ-ヶ]", word) for word in topics)):
        texts = [" ".join([claim["label"], claim["field"],
                           *(item["quote"] for item in claim["evidence"])]) for claim in scoped]
        paths = [
            min((entry.get("path") for entry in claim["evidence"]),
                key=collection_priority, default=None)
            for claim in scoped
        ]
        for index in semantic_candidates(embedding_model, query, texts, paths):
            claim = scoped[index]
            matching_fields.add((claim["subject_id"], claim["field"]))
    matches = [claim for claim in scoped if (claim["subject_id"], claim["field"]) in matching_fields]
    matches.sort(key=item_collection_tier)
    return matches, topics, aliases


def raw_matches(conn, query, topics, aliases, mode, as_of, known_on, period_from, period_to):
    if not topics:
        return []
    matches = []
    for row in conn.execute(f"""
        SELECT o.path, o.version_id, v.body FROM ({LATEST}) AS o
          JOIN source_versions AS v USING (version_id) ORDER BY o.path
    """):
        body = row["body"]
        content = body.decode("utf-8")
        path_scope = normalize(row["path"])
        headings = {}
        heading_date = None
        for line in content.splitlines():
            line_date = DATE.search(normalize(line))
            dated_heading = line_date and re.match(r"^(?:#+\s*|>\s*)?\d{4}", line.strip())
            heading = re.match(r"^\s*(#{1,6})\s+(.+)", line)
            if heading:
                heading_date = None
                level = len(heading[1])
                headings = {depth: text for depth, text in headings.items() if depth < level}
                headings[level] = normalize(heading[2])
            if dated_heading:
                try:
                    heading_date = date(*map(int, line_date.groups())).isoformat()
                except ValueError:
                    heading_date = None
            for part in re.findall(r"[^。！？!?]+[。！？!?]*", line):
                quote = part.strip()
                folded = normalize(quote)
                if aliases and not any(
                    contains(text, alias) for text in (folded, path_scope, *headings.values()) for alias in aliases
                ):
                    continue
                if not all(contains(folded, word) for word in topics):
                    continue
                if RESPONSE.search(query) and not RESPONSE.search(folded):
                    continue
                if PLAN.search(query) and not PLAN.search(folded):
                    continue
                if mode == "current" and CHECK.search(query) and not (UNCHECKED.search(folded) or CHECK.search(folded)):
                    continue
                status = ("unconfirmed" if UNCHECKED.search(folded) else
                          "confirmed" if CHECK.search(folded) else None)
                day = heading_date
                passage_date = DATE.search(folded)
                if passage_date:
                    try:
                        day = date(*map(int, passage_date.groups())).isoformat()
                    except ValueError:
                        continue
                if mode == "current" and (not status or not day):
                    continue
                if ((as_of and (not day or day > as_of))
                        or (known_on and (not day or day > known_on))
                        or (period_from and (not day or day < period_from))
                        or (period_to and (not day or day >= period_to))):
                    continue
                evidence = {
                    "version_id": row["version_id"], "path": row["path"], "quote": quote, "evidence_on": day,
                }
                excerpt = quote.encode("utf-8")
                start = body.find(excerpt)
                if start != -1:
                    evidence.update(start_byte=start, end_byte=start + len(excerpt))
                item = {"asserted_on": day, "evidence": [evidence]}
                if status:
                    item["recorded_status"] = status
                matches.append(item)
    matches.sort(key=item_collection_tier)
    return matches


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


def resolve_month_day(partial, claims, passages):
    month_day = f"{partial[0]:02d}-{partial[1]:02d}"

    def matching(items):
        by_date = defaultdict(list)
        for item in items:
            day = item.get("detail", {}).get("event_on") or item.get("asserted_on")
            if day and day.endswith(month_day):
                by_date[day].append(item)
        return by_date

    structured = matching(claims)
    raw = matching(passages)
    options = sorted(structured.keys() | raw.keys())
    candidates = [item for day in options for item in (structured.get(day) or raw[day])]
    return candidates, options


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
    resolved_date = None
    partial = None
    possible_dates = []
    try:
        for value in (as_of, known_on, period_from, period_to):
            calendar_date(value)
        date_mentions = list(DATE.finditer(query))
        short_dates = list(MONTH_DAY.finditer(DATE.sub(" ", query)))
        explicit_period = period_from is not None or period_to is not None
        if not explicit_period and not date_mentions and len(short_dates) == 1:
            partial = tuple(map(int, short_dates[0].groups()))
            date(2000, *partial)
        elif not explicit_period and short_dates:
            ambiguity = "Specify a period for multiple dates."
        if mode == "auto":
            if QUOTE.search(query):
                mode = "quote"
            elif HISTORY.search(query) or explicit_period or partial and not CURRENT.search(query):
                mode = "history"
            else:
                mode = "current"
            if date_mentions and not (explicit_period or as_of):
                if len(date_mentions) == 1:
                    year, month, day = map(int, date_mentions[0].groups())
                    mentioned = date(year, month, day)
                    resolved_date = mentioned.isoformat()
                    if mode == "current":
                        as_of = resolved_date
                    else:
                        period_from = mentioned.isoformat()
                        period_to = (mentioned + timedelta(days=1)).isoformat()
                else:
                    ambiguity = "Specify as_of or an explicit period for multiple dates."
            elif not any((as_of, known_on, period_from, period_to)) and re.search(
                r"\b(yesterday|last week)\b|昨日|先月|先週", query
            ):
                ambiguity = "Specify the calendar period for this time expression."
        if period_from and period_to and period_from >= period_to:
            raise ValueError("period_to must follow period_from.")
    except ValueError as error:
        raise VaultError(str(error)) from None

    if mode == "current" and as_of is None and not partial:
        as_of = datetime.now(TOKYO).date().isoformat()

    try:
        with database(path, read_only=True) as conn:
            # The date of a historical state has to be inferred before its validity interval is checked.
            selection_mode = "history" if partial and mode == "current" else mode
            claims = select_claims(conn, as_of, known_on, period_from, period_to, selection_mode)
            candidates, topics, aliases = structured_candidates(conn, claims, query, embedding_model)
            if mode in {"history", "quote"} and PLAN.search(query):
                candidates = [claim for claim in candidates if claim["status"] == "planned"]
            if mode == "quote":
                if "本人" in query or re.search(r"\bowner\b", query):
                    candidates = [claim for claim in candidates if claim["provenance"] == "owner_statement"]
                if FIELDS["work.opinion"].search(query):
                    candidates = [claim for claim in candidates if claim["status"] == "opinion"]
            relations = [dict(row) for row in conn.execute("SELECT * FROM claim_relations")]
            if mode == "current" and not partial:
                candidates = resolve_current(candidates, relations)
            raw = []
            if mode != "quote" and (not candidates or partial):
                raw = raw_matches(conn, query, topics, aliases, mode, as_of, known_on, period_from, period_to)
            if partial:
                candidates, possible_dates = resolve_month_day(partial, candidates, raw)
                if len(possible_dates) == 1:
                    resolved_date = possible_dates[0]
                    if mode == "current" and candidates and "claim_id" in candidates[0]:
                        candidates = resolve_current([
                            item for item in candidates
                            if (not item["effective_from"] or item["effective_from"] <= resolved_date)
                            and (not item["effective_to"] or resolved_date < item["effective_to"])
                        ], relations)
                elif possible_dates:
                    ambiguity = "Related records match this month and day in multiple years."
            elif not candidates:
                candidates = raw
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
        if len({item["recorded_status"] for item in candidates if "recorded_status" in item}) > 1:
            ambiguity = ambiguity or "Relevant dated passages disagree on the recorded status."
    if len({field for _, field in groups}) > 1 and not any(
        token in query for token in ("それぞれ", "すべて", "まとめ", "each", "all ")
    ):
        ambiguity = ambiguity or "Specify which topic or kind of record you mean."
    subjects = {claim["subject_id"]: claim["label"] for claim in candidates if "claim_id" in claim}
    if len(subjects) > 1 and not any(
        token in query for token in ("それぞれ", "すべて", "まとめ", "each", "all ")
    ):
        ambiguity = ambiguity or "Specify which subject you mean."

    candidates.sort(key=item_collection_tier)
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
            annotate_generated_memory(evidence)
    result = {"result": "ambiguous" if ambiguity else "ok" if items else "no_evidence",
              "mode_used": mode, "items": items, "truncated": truncated}
    if ambiguity:
        result["ambiguity"] = ambiguity
    if resolved_date:
        result["resolved_date"] = resolved_date
    if len(possible_dates) > 1:
        result["candidate_dates"] = possible_dates
    return result
