from collections import Counter, defaultdict
from .contracts import Candidate, bm25, content, rank_fuse, reachable, text_counts
from ..flood_phrase.contracts import words
from ..flood_phrase.service import eligible_terms


def universe(view, request, groups):
    for entry in view.records:
        if entry['kind'] != 'pump' or not reachable(entry, request) or entry['id'] in view.masked:
            continue
        allowed = entry.get('groups', ())
        if allowed and not set(allowed).intersection(groups):
            continue
        yield entry


def query_terms(request):
    included, excluded = eligible_terms(request)
    include = set(text_counts(' '.join(included)))
    exclude = set(text_counts(' '.join(excluded)))
    return include - exclude, exclude


def postings(entries, banned):
    by_id = {}
    keyword_index = defaultdict(dict)
    lengths = {}
    for entry in entries:
        counts = text_counts(content(entry))
        if banned & counts.keys():
            continue
        identity = entry['id']
        by_id[identity] = entry
        lengths[identity] = sum(counts.values())
        for word, count in counts.items():
            keyword_index[word][identity] = count
    return by_id, keyword_index, lengths


def lexical(entries, query, banned):
    index, inverted, lengths = postings(entries, banned)
    if not query or not lengths:
        return []
    mean_length = sum(lengths.values()) / len(lengths)
    frequencies = {term: len(inverted.get(term, {})) for term in query}
    matches = defaultdict(set)
    for term in query:
        for identity in inverted.get(term, {}):
            matches[identity].add(term)
    result = []
    for identity, on in matches.items():
        bag = text_counts(content(index[identity]))
        score = bm25(sorted(on), bag, frequencies, len(lengths), mean_length)
        result.append(Candidate(index[identity], score, ('postings',), frozenset(on)))
    return sorted(result, key=lambda hit: (-hit.strength, hit.identity))


def fuse(lists):
    # Preserve rank rather than combining incompatible scores.
    details = {hit.identity: hit.row for hits in lists.values() for hit in hits}
    evidence = defaultdict(set)
    for hits in lists.values():
        for hit in hits:
            evidence[hit.identity].update(hit.terms)
    fused = rank_fuse({source: (hit.identity for hit in hits) for source, hits in lists.items()})
    return sorted((Candidate(details[identity], score, channels, frozenset(evidence[identity]))
                   for identity, (score, channels) in fused.items()), key=lambda x: (-x.strength, x.identity))


def aliases(view, request, included, groups):
    options = defaultdict(list)
    for entry in view.records:
        if entry['kind'] != 'alias' or not reachable(entry, request):
            continue
        if entry.get('groups') and not set(entry['groups']).intersection(groups):
            continue
        if entry.get('target') in view.masked:
            continue
        for surface in entry.get('terms', ()):
            signature = tuple(words(surface))
            if signature:
                options[signature].append(entry)
    spans = []
    expanded = set(included)
    terms = request.terms
    raw = tuple(term.value for term in terms)
    sources = set()
    lengths = sorted({len(name) for name in options}, reverse=True)
    cursor = 0
    while cursor < len(terms):
        for length in lengths:
            window = terms[cursor:cursor + length]
            rules = options.get(raw[cursor:cursor + length], ())
            if len(window) != length or not rules or any(term.excluded for term in window):
                continue
            scoped = [row for row in rules if row['scope'] == request.scope]
            winners = scoped or rules
            targets = {row['target'] for row in winners}
            if len(targets) != 1:
                spans.append({'start': window[0].start, 'end': window[-1].end, 'reason': 'ambiguous_alias'})
                break
            target = next(iter(targets))
            expanded.add(target.casefold())
            sources.add(target)
            spans.append({'start': window[0].start, 'end': window[-1].end, 'target': target})
            cursor += length - 1
            break
        cursor += 1
    return expanded, sources, spans


def retrieve(view, request, groups):
    query, banned = query_terms(request)
    _, local_pumps, aliases_used = aliases(view, request, query, groups)
    rows = sorted(universe(view, request, groups), key=lambda row: row['id'])
    exact = []
    for station in rows:
        marker = station.get('attributes', {}).get('marker')
        if banned.intersection(text_counts(content(station))):
            continue
        matches = set(words(marker)) & query if isinstance(marker, str) else set()
        if station['id'] in local_pumps:
            exact.append(Candidate(station, 2.0, ('subdistrict-name',), frozenset(matches)))
        elif matches:
            exact.append(Candidate(station, 1.0, ('asset-marker',), frozenset(matches)))
    if any(item.get('reason') == 'ambiguous_alias' for item in aliases_used) and not exact:
        return [], {'rewrites': aliases_used, 'location_conflict': True}
    locator_targets = sorted(hit.identity for hit in exact if 'subdistrict-name' in hit.channels)
    if len(locator_targets) > 1:
        return [], {'rewrites': aliases_used, 'location_conflict': True,
                    'locator_conflict': locator_targets, 'exact_locator': True}
    directory = lexical(rows, query, banned)
    combined = fuse({'catchment-lexicon': sorted(exact, key=lambda hit: -hit.strength), 'station-label': directory})
    return combined, {'rewrites': aliases_used, 'exact_locator': bool(exact)}


def recall_channel_receipt(candidates, view):
    sources = Counter()
    admission_pairs = set()
    for hit in candidates:
        for channel in hit.channels:
            channel_key = (hit.identity, channel)
            if channel_key in admission_pairs:
                continue
            admission_pairs.add(channel_key)
            sources[channel] += 1
    facets = {}
    for hit in candidates:
        attributes = hit.row.get('attributes', {})
        access_point = attributes.get('entry_gate')
        if isinstance(access_point, str):
            facets.setdefault('entry_gate', set()).add(access_point)
        map_marker = attributes.get('marker')
        if isinstance(map_marker, str):
            facets.setdefault('marker', set()).add(map_marker)
    return {'view_generation':view.generation, 'source_counts':dict(sorted(sources.items())),
            'facet_cardinality':{key:len(values) for key,values in sorted(facets.items())}}
