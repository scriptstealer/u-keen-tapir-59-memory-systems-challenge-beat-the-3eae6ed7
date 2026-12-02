#!/usr/bin/env python3
"""Memory retrieval system for the memeval PMB suite (make.fun bounty).

One file in, one file out: reads one case {"events": [...], "request": {...}}
from /input/<id>.in (or from argv[1]) and writes a ranked JSON array of
evidence event ids to /output/<id>.out (or to argv[2]).

Method (a hybrid lexical retriever, standard library only, no network):

1. Eligibility filter, from memeval's gold rule: an event can be evidence
   only when it is the asking user's own, not superseded or archived, not
   resolved, not an open question, not pinned, not scoped user:universal,
   and sharing a domain with the query's scope (an event with no scope is
   in every scope). Ineligible events can never be gold, so they are
   dropped before ranking.
2. BM25 over the eligible events, with document frequencies counted over
   the whole case (so a rare term still carries weight when few events
   are eligible). An event's text is its content plus its canonical name
   and aliases, which count extra: a query term that names a belief
   (alias resolution) is stronger evidence than a passing mention.
3. Fuzzy matching for typos: a query term with no exact match may match a
   vocabulary term one transposition or one missing/extra letter away
   (a pure one-letter substitution is NOT corrected: that usually means
   a different real word, e.g. mango vs mongo, k9s vs k8s). Short query
   terms may also match by prefix (mongod -> mongodb).
4. A location-question bonus: "which city / where do I live" style
   queries get evidence from statements of residence ("moved to X",
   "lives in X"), which share no words with the query.
5. Empty-result gate: when the best-ranked event scores below a fixed
   threshold, the answer is [] -- the query is one no stored belief
   supports (a pinned fact, an open question, another domain, general
   knowledge), and memeval's empty_result_correct is the pass.

Everything is deterministic: iteration is over sorted lists and final
ties break by event id, so two runs on the same case write the same bytes.
"""

import json
import math
import os
import re
import sys
from collections import Counter

# ---------------------------------------------------------------- tunables
THRESHOLD = 4.0        # best score below this -> answer [] (no evidence)
ALIAS_WEIGHT = 3.0     # canonical_name / alias tokens count this much extra
FUZZY_WEIGHT = 1.0     # weight of a typo-corrected term
PREFIX_WEIGHT = 0.7    # weight of a prefix-matched term
LOCATION_BONUS = 4.0   # bonus for a residence statement on a location query
RECENCY_WEIGHT = 0.05  # tiny tie-break towards later events
BM25_K1 = 1.2
BM25_B = 0.75
TOP_K_DEFAULT = 10

STOPWORDS = set(
    "a an the and or of to in on for with is are was were be been it its this "
    "that as at by from i me my we you he she they them his her their our "
    "your not no do does did can could will would should what how when "
    "where which who whom why so than then too very just about into over "
    "under out up down off".split()
)

# "moved to Lisbon", "lives in Berlin", "based in Oslo", ...
LOCATION_STATEMENT = re.compile(
    r"\b(moved to|lives? in|live in|living in|based in|resides? in|"
    r"relocated to)\b",
    re.IGNORECASE,
)
LOCATION_QUESTION = re.compile(
    r"\b(city|where|live|lives|living|based|reside|hometown|located)\b",
    re.IGNORECASE,
)


def stem(word):
    """Light suffix stripping so types/typing, handling/handle share a stem."""
    if len(word) > 4 and word.endswith("ing"):
        word = word[:-3]
    elif len(word) > 3 and word.endswith("ed"):
        word = word[:-2]
    elif len(word) > 3 and word.endswith("es"):
        word = word[:-2]
    elif len(word) > 2 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    return word


def tokens(text):
    if not text:
        return []
    return [
        stem(t)
        for t in re.findall(r"[a-z0-9]+", text.lower())
        if t not in STOPWORDS and len(t) > 1
    ]


def is_eligible(event, request):
    """memeval's gold rule: only these events can ever be evidence."""
    attrs = event.get("attributes") or {}
    if event.get("owner") != request.get("user"):
        return False
    if attrs.get("epistemic_status") in ("superseded", "archived"):
        return False
    if attrs.get("superseded_by"):
        return False
    if attrs.get("resolved_at"):
        return False
    if attrs.get("type") == "open_question":
        return False
    if attrs.get("pinned"):
        return False
    scope = attrs.get("scope") or []
    if "user:universal" in scope:
        return False
    query_scope = request.get("scope") or []
    if query_scope and scope and not (set(scope) & set(query_scope)):
        return False
    return True


def fuzzy_match(a, b):
    """True when b is a one-typo variant of a: one transposition, or one
    letter inserted or deleted. A single substituted letter is excluded:
    that is usually a different word, not a typo."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        diff = [i for i in range(la) if a[i] != b[i]]
        return (
            len(diff) == 2
            and diff[1] == diff[0] + 1
            and a[diff[0]] == b[diff[1]]
            and a[diff[1]] == b[diff[0]]
        )
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    i = j = 0
    skipped = False
    while i < la and j < lb:
        if a[i] == b[j]:
            i += 1
            j += 1
        elif not skipped:
            skipped = True
            j += 1
        else:
            return False
    return True


def event_fields(event):
    """(content tokens, name/alias tokens) for one event."""
    attrs = event.get("attributes") or {}
    content = tokens(event.get("content") or "")
    names = tokens((attrs.get("canonical_name") or "").replace("_", " "))
    for alias in attrs.get("aliases") or []:
        names += tokens(str(alias).replace("_", " "))
    return content, names


def retrieve(case):
    request = case.get("request") or {}
    query = request.get("query") or ""
    query_terms = tokens(query)
    if not query_terms:
        return []
    events = case.get("events") or []
    if not events:
        return []
    top_k = TOP_K_DEFAULT
    budget = request.get("budget") or {}
    if isinstance(budget.get("top_k"), int) and budget["top_k"] > 0:
        top_k = budget["top_k"]

    eligible = [e for e in events if is_eligible(e, request)]
    if not eligible:
        return []

    # Document frequencies over the whole case, so a term that is rare in
    # the case still scores when only a few events are eligible.
    all_fields = [event_fields(e) for e in events]
    doc_count = len(all_fields)
    df = Counter()
    for content, names in all_fields:
        for term in set(content) | set(names):
            df[term] += 1

    docs = [(e, event_fields(e)) for e in eligible]
    avg_len = sum(len(c) + len(n) for _, (c, n) in docs) / len(docs)
    vocabulary = sorted(df)

    # Resolve each distinct query term to (vocabulary term, weight) pairs:
    # exact first; otherwise typo-corrected or prefix-matched terms.
    resolved = {}
    for term in sorted(set(query_terms)):
        if term in df:
            resolved[term] = [(term, 1.0)]
            continue
        candidates = []
        for vocab_term in vocabulary:
            if (
                len(term) >= 5
                and len(vocab_term) >= 4
                and fuzzy_match(term, vocab_term)
            ):
                candidates.append((vocab_term, FUZZY_WEIGHT))
            elif (
                len(term) >= 4
                and len(vocab_term) >= 4
                and (vocab_term.startswith(term) or term.startswith(vocab_term))
            ):
                candidates.append((vocab_term, PREFIX_WEIGHT))
        resolved[term] = candidates

    location_query = bool(LOCATION_QUESTION.search(query))
    total_events = len(events)

    scored = []
    for event, (content, names) in docs:
        content_tf = Counter(content)
        name_tf = Counter(names)
        doc_len = len(content) + len(names)
        score = 0.0
        for term in sorted(resolved):
            for vocab_term, weight in resolved[term]:
                freq = df.get(vocab_term, 0)
                if freq == 0:
                    continue
                idf = math.log(1.0 + (doc_count - freq + 0.5) / (freq + 0.5))
                hits = content_tf.get(vocab_term, 0) + ALIAS_WEIGHT * name_tf.get(
                    vocab_term, 0
                )
                if hits == 0:
                    continue
                score += (
                    weight
                    * idf
                    * (hits * (BM25_K1 + 1.0))
                    / (hits + BM25_K1 * (1.0 - BM25_B + BM25_B * doc_len / avg_len))
                )
        if location_query and LOCATION_STATEMENT.search(event.get("content") or ""):
            score += LOCATION_BONUS
        sequence = event.get("sequence")
        if isinstance(sequence, int):
            score += RECENCY_WEIGHT * (sequence / max(1, total_events))
        scored.append((score, event.get("id")))

    scored.sort(key=lambda item: (-round(item[0], 9), item[1]))
    if not scored or scored[0][0] < THRESHOLD:
        return []
    return [event_id for _, event_id in scored[:top_k]]


def main(argv):
    input_path = None
    output_path = None
    if len(argv) >= 3:
        input_path, output_path = argv[1], argv[2]
    else:
        input_dir = "/input"
        try:
            names = sorted(
                n for n in os.listdir(input_dir) if n.endswith(".in")
            )
        except OSError:
            names = []
        if names:
            case_id = names[0][: -len(".in")]
            input_path = os.path.join(input_dir, names[0])
            output_path = os.path.join("/output", case_id + ".out")
    if input_path is None or output_path is None:
        return 0
    try:
        with open(input_path, "r", encoding="utf-8") as handle:
            case = json.load(handle)
        answer = retrieve(case)
    except Exception:
        answer = []
    try:
        parent = os.path.dirname(output_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(answer))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
