"""Source-bound follow-up instructions for known Agere discharge episodes."""

from collections import Counter, defaultdict
from itertools import chain
from datetime import date
import os
import re

from . import care_actions as CA, discharge_followup_model as local_model

DISCHARGE_NOTES = ('discharge_summary', 'inpatient_discharge_summary', 'hospital_illness_discharge_summary')
FOLLOWUP_NOTES = ('post_acute_followup', 'post_inpatient_followup', 'post_hospital_illness_followup')
OUTPATIENT_VISITS = ('primary_care_visit', 'specialist_visit', 'telehealth_contact')
ADMIT = re.compile(r'\b(?:admission date|admit date|admit)\s*:\s*(\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4})', re.I)
DISCHARGE = re.compile(r'\b(?:discharge date|discharge)\s*:\s*(\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4})', re.I)
ANCHOR = re.compile(r'received (?:the )?discharge summary (?:was )?reviewed|since (?:returning|getting) home|'
                    r'since (?:the |their )?(?:hospital )?discharge|post[- ]discharge|recent hospital (?:stay|admission)', re.I)
UNIT_DEPARTURE = re.compile(r'\b(?:since|after) leaving (?:the |our )?(?:(?:hospital|inpatient|medical|surgical|observation) )?unit\b', re.I)
ISO = re.compile(r'\b(?:19|20)\d\d-\d\d-\d\d\b')
TIME = re.compile(
    r'\b(?:(?:within|in|after|by|around|on|for)\s+)?(?:'
    r'\d{1,3}(?:\s*(?:[-–—]|to)\s*\d{1,3})?\s+(?:(?:calendar|business|working)\s+)?(?:days?|weeks?|months?)'
    r'|DATE_\d+|(?:19|20)\d\d-\d\d-\d\d|next (?:morning|week|month|business day)|'
    r'tomorrow|today|at the next visit)\b', re.I,
)
EVENT_RELATIVE_TIME = re.compile(r"\bbefore\s+[a-z][a-z-]*ing(?:\s+[a-z][a-z'-]*){0,5}(?=$|[,;.!?])", re.I)
ROLES = {
    'primary care': r'PCP|primary care(?: (?:provider|doctor|clinician|team|clinic|practice))?|primary(?=\s+follow[- ]?up)',
    'usual practice': r'usual[- ]practice|usual (?:outpatient|care) team',
    'surgery': r'surgeon|surgery team',
    'cardiology': r'cardiolog(?:y|ist)',
    'orthopedics': r'orthop(?:a?edic\w*|edist)',
    'hepatology': r'hepatolog(?:y|ist)',
    'nephrology': r'nephrolog(?:y|ist)',
    'pulmonology': r'pulmonolog(?:y|ist)',
    'neurology': r'neurolog(?:y|ist)',
    'gastroenterology': r'gastroenterolog(?:y|ist)',
    'endocrinology': r'endocrinolog(?:y|ist)',
    'transitional care': r'transitional[- ]care(?: team)?',
    'home health': r'home health(?: agency| team)?',
    'specialist': r'specialist',
}
ROLE = re.compile('|'.join(rf'(?P<r{i}>\b(?:{pattern})\b)' for i, pattern in enumerate(ROLES.values())), re.I)
ROLE_NAMES = {f'r{i}': label for i, label in enumerate(ROLES)}
PERSON = re.compile(r'\bDr\.?\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?\b')
CONDITION = re.compile(r'\b(?:if|unless|once)\s+[^.;!?]{1,84}|\bas needed\b', re.I)
OWNER = re.compile(
    r'\b(?:the\s+)?(?P<owner>patient|family|caregiver|office|clinic|practice|care coordinator|'
    r'(?:transitional[- ]care|discharge|care) team|nurse|staff|pcp)\s+(?:will|should|must|to|agreed to|was asked to)\s+'
    r'(?:call|contact|arrange|schedule|book|return|attend|follow[- ]?up|reassess)\b', re.I,
)
CUE = re.compile(r'\bfollow[- ]?up\b|\b(?:review|reassessment|reassess|visit|appointment|outreach|'
                 r'arrive|attend|check[- ]in|arrange|refer|schedule|call)\b', re.I)
RULE_CUE = re.compile(
    r'\bfollow[- ]?up\s*:|\bfollow[- ]?up (?:with|in|within)\b|'
    r'\b(?:recommend\w*|schedule\w*|arrange\w*)\b[^.\n]{0,65}\b(?:follow[- ]?up|appointment|review)\b', re.I,
)
INTENT = re.compile(
    r'\bfollow[- ]?up\s*:|\b(?:recommend\w*|request\w*|arrange\w*|schedul\w*|'
    r'advise\w*|plan(?:ned)?|needs?|please|should|to be|if symptoms persist)\b', re.I,
)
DISCOUNT = re.compile(
    r'\b(?:seek urgent|return (?:immediately |promptly )?for (?:inability|worsening|severe)|'
    r'no (?:further |routine )?follow[- ]?up|follow[- ]?up (?:cancelled|canceled))\b|^\s*(?:prior|previous)\b', re.I,
)
OUTREACH = re.compile(
    r'\btransitional[- ]care(?: team)? outreach\s+(?:(?:was|is)\s+)?(?:requested|recommended|planned|arranged)\b', re.I,
)
VISIT_CONTINUATION = re.compile(r'\b(?:a |the )?(?:follow[- ]?up )?(?:visit|appointment)\s+(?:is |was )?'
                                r'(?:requested|recommended|planned|arranged)\b', re.I)

# A versioned extraction recipe. It binds slots in newly received notes and
# uses the same episode and original-record checks as the other readers.
BOTTLE_VERSION = 'documented-discharge-followup/3'
_VISIT = r'(?:review|reassessment|follow[- ]?up|visit|appointment)'
_INTENT = r'(?:(?:is|was) )?(?P<status>recommended|requested|planned|arranged|scheduled|advised)'
_WHEN = rf'(?P<when>{TIME.pattern})'
_IF = r'(?P<condition>(?:if|unless|once) [^.;!?]{1,84})'
_UNCONFIRMED = r'(?:; (?:attendance|completion) (?:is|was) not confirmed)?'
_SURGERY_FOLLOWUP = re.compile(r'\b(?<=follow-up with )surgery\b|\b(?<=follow up with )surgery\b', re.I)
_BOTTLE_SHAPES = tuple(re.compile(pattern, re.I) for pattern in (
    rf'(?:aftercare: |follow[- ]?up: )?__destination__ {_VISIT} {_INTENT}(?: {_WHEN})?{_UNCONFIRMED}\.?$',
    rf'__destination__ {_VISIT} {_IF}; (?:a|an|the) {_VISIT} {_INTENT} {_WHEN}\.?$',
    rf'(?:a|an|the) (?:outpatient )?{_VISIT} with __destination__ {_INTENT} {_WHEN}{_UNCONFIRMED}\.?$',
    rf'(?P<status>recommend) follow[- ]?up with __destination__ {_WHEN}\.?$',
    rf'(?:visit|outpatient) disposition: (?:back|return) to __destination__ for (?:reassessment|review) {_IF}\.?$',
))


def bottle_identity():
    return BOTTLE_VERSION if os.environ.get('AGERE_DISCHARGE_FOLLOWUP_BOTTLE') == 'on' else None


def _query(db, sql, parameters):
    cur = db.execute(sql, parameters)
    columns = [col[0] for col in cur.description]
    return [dict(zip(columns, row)) for row in cur]


def _date(value):
    try:
        if '/' in value:
            month, day, year = map(int, value.split('/'))
            return date(year, month, day).isoformat()
        return date.fromisoformat(value[:10]).isoformat()
    except (ValueError, TypeError, AttributeError):
        return None


def _index_in_text(text, episode):
    a, d = ADMIT.search(text), DISCHARGE.search(text)
    return bool(a and d and _date(a[1]) == episode['admit_date'] and _date(d[1]) == episode['discharge_date'])


def _documents(db, tables, episode, stays, as_of):
    pid, dis = episode['patient_id'], episode['discharge_date']
    end = min(CA.add_days(dis, 7), as_of)
    peers = [s for s in stays if s != episode and s['admit_date'] == episode['admit_date'] and s['discharge_date'] == dis]
    result = []
    if tables >= {'record', 'clinical_note', 'visit'}:
        docs = _query(db, """SELECT n.record_id,n.note_type kind,substr(n.event_date,1,10) day,
            substr(n.available_date,1,10) available,v.type_concept visit_type,substr(v.event_date,1,10) admitted,
            v.organization_id, json_extract(r.payload,'$.text') text FROM clinical_note n
            JOIN record r ON r.record_id=n.record_id AND r.patient_id=n.patient_id
            LEFT JOIN visit v ON v.encounter_id=n.encounter_id AND v.patient_id=n.patient_id
            WHERE n.patient_id=? AND substr(n.event_date,1,10) BETWEEN ? AND ?
              AND (n.available_date IS NULL OR substr(n.available_date,1,10)<=?)
              AND (r.available_date IS NULL OR substr(r.available_date,1,10)<=?)
            ORDER BY n.event_date,n.record_id""", (pid, dis, end, as_of, as_of))
        expected = 'inpatient_admission' if episode['type'] == 'inpatient' else 'observation_stay'
        for d in docs:
            if not d['text']:
                continue
            if d['kind'] in DISCHARGE_NOTES and d['day'] == dis and d['visit_type'] == expected:
                linked = d['admitted'] == episode['admit_date'] or _index_in_text(d['text'], episode)
                same_org = d['organization_id'] == episode['organization'] or (not peers and not d['organization_id'])
                if linked and same_org:
                    result.append({**d, 'source': 'emr_note', 'scope': 'index_discharge'})
            elif d['kind'] in FOLLOWUP_NOTES and d['day'] > dis:
                competing = any(s != episode and s['discharge_date'] <= d['day'] <= CA.add_days(s['discharge_date'], 7)
                                for s in stays)
                index_match = _index_in_text(d['text'], episode)
                if competing and not (index_match and (not peers or d['organization_id'] == episode['organization'])):
                    continue
                narrative_link = ANCHOR.search(d['text']) or (UNIT_DEPARTURE.search(d['text']) and d['organization_id']
                                 and d['organization_id'] == episode['organization'])
                # The EHR's typed follow-up visit can establish linkage when the note omits a discharge phrase.
                if narrative_link or (
                    d['visit_type'] in OUTPATIENT_VISITS and d['admitted'] == d['day']
                    and (index_match or not (ADMIT.search(d['text']) or DISCHARGE.search(d['text'])))
                    and not any(s != episode and s['admit_date'] and s['admit_date'] <= d['day'] < s['discharge_date']
                                for s in stays)
                ):
                    result.append({**d, 'source': 'emr_note', 'scope': 'postdischarge_update'})
    sources = []
    if tables >= {'record', 'hie_document'}:
        sources.extend(_query(db, """SELECT h.record_id,h.document_type kind,substr(h.event_date,1,10) day,
            substr(h.available_date,1,10) available,h.author_organization_id organization_id,
            json_extract(r.payload,'$.text') text,'outside_hie' source FROM hie_document h
            JOIN record r ON r.record_id=h.record_id AND r.patient_id=h.patient_id
            WHERE h.patient_id=? AND h.event_date >= ? AND substr(h.event_date,1,10) <= ?
              AND (h.available_date IS NULL OR substr(h.available_date,1,10)<=?)
              AND (r.available_date IS NULL OR substr(r.available_date,1,10)<=?)
            ORDER BY h.event_date,h.record_id""", (pid, dis, min(CA.add_days(dis, 14), as_of), as_of, as_of)))
    if tables >= {'scanned_document', 'scanned_document_text'}:
        sources.extend(_query(db, """SELECT d.record_id,d.document_type kind,substr(d.event_date,1,10) day,
            substr(d.available_date,1,10) available,NULL organization_id,t.text,'outside_scan' source
            FROM scanned_document d JOIN scanned_document_text t
            ON t.record_id=d.record_id AND t.patient_id=d.patient_id WHERE d.patient_id=?
              AND ((d.event_date>=? AND substr(d.event_date,1,10)<=?) OR substr(d.pdf_date_of_service,1,10)=?)
              AND (d.available_date IS NULL OR substr(d.available_date,1,10)<=?)
            ORDER BY d.event_date,d.record_id""", (pid, dis, min(CA.add_days(dis, 21), as_of), dis, as_of)))
    result.extend({**d, 'scope': 'index_discharge'} for d in sources
                  if d['text'] and _index_in_text(d['text'], episode)
                  and (not peers or d['organization_id'] == episode['organization']))
    return {d['record_id']: d for d in result}.values()


def _rebind(text, fragment):
    words = fragment.split()
    if words and (m := re.search(r'\s+'.join(re.escape(word) for word in words), text, re.I)):
        return m


def _segments(text):
    seen = set()
    # Keep semicolon clauses together so a conditional or second destination
    # can be attributed to the right statement.
    sentences = (re.split(r'(?<=[.!?])\s+(?=[A-Z0-9])', line) for line in text.splitlines())
    for sentence in chain.from_iterable(sentences):
        value = ' '.join(sentence.split())
        if 12 <= len(value) <= 680 and CUE.search(value) and not DISCOUNT.search(value) and value not in seen:
            seen.add(value)
            yield value


def _mask_dates(text):
    dates = []
    def mask(m):
        if m[0] not in dates:
            dates.append(m[0])
        return f'DATE_{dates.index(m[0]) + 1}'
    return ISO.sub(mask, text), dates


def _restore(text, dates):
    return re.sub(r'\bDATE_(\d+)\b', lambda m: dates[int(m[1]) - 1] if 1 <= int(m[1]) <= len(dates) else m[0], text)


def _destinations(text):
    return [(ROLE_NAMES[m.lastgroup], m) for m in ROLE.finditer(text)] + [(m[0], m) for m in PERSON.finditer(text)]


def _clause(text, match):
    left = max(text.rfind(mark, 0, match.start()) for mark in ';.!?') + 1
    endings = [text.find(mark, match.end()) for mark in ';.!?']
    right = min((i for i in endings if i >= 0), default=len(text))
    return text[left:right].strip()


def _timing(wording, anchor):
    if not wording:
        return None
    if exact := ISO.search(wording):
        kind = 'approximate_date' if 'around' in wording.lower() else 'date'
        return {'kind': kind, 'date': exact[0], 'wording': wording} if _date(exact[0]) else {'kind':'verbatim','wording':wording}
    if 'business' not in wording.lower() and 'working' not in wording.lower():
        if span := re.search(r'(\d+)\s*(?:[-–—]|to)\s*(\d+)\s+days?', wording, re.I):
            lo, hi = int(span[1]), int(span[2])
            if lo <= hi:
                return {'kind': 'window', 'start': CA.add_days(anchor, lo), 'end': CA.add_days(anchor, hi),
                        'anchor': anchor, 'wording': wording}
        elif offset := re.search(r'\b(\d+)\s*(?:calendar\s+)?(days?|weeks?)\b', wording, re.I):
            number = int(offset[1]) * (7 if offset[2].lower().startswith('week') else 1)
            kind = 'by' if wording.lower().startswith(('within', 'by')) else 'target_date'
            return {'kind': kind, 'date': CA.add_days(anchor, number), 'anchor': anchor, 'wording': wording}
    return {'kind': 'verbatim', 'wording': wording}


def _instruction(text, target, match, *, timing, quote, reader):
    clause = _clause(text, match)
    condition = CONDITION.search(clause)
    owner = OWNER.search(clause)
    status = next((label for label in ('arranged', 'scheduled', 'requested', 'planned', 'recommended')
                   if re.search(rf'\b{label}\b', clause, re.I)), 'documented_plan')
    return {'destination': target, 'activity': 'outreach' if target == 'transitional care' and 'outreach' in clause.lower() else 'follow_up',
            'when': timing, 'condition': condition[0] if condition else None, 'status': status,
            'responsible_party': owner['owner'] if owner else None, 'quote': quote, 'reader': reader}


def _linked_timing(text, destinations, target, match, clause):
    timing = TIME.search(clause) or EVENT_RELATIVE_TIME.search(clause)
    if timing or len(destinations) != 1 or target == 'transitional care':
        return timing
    remaining = re.split(r'[.!?]', text[match.end():], maxsplit=1)[0]
    _, _, following = remaining.partition(';')
    next_clause = following.split(';', 1)[0].strip()
    if continuation := VISIT_CONTINUATION.match(next_clause):
        return TIME.search(next_clause, continuation.end())
    return None


def _rules(text, destinations):
    plans = []
    if RULE_CUE.search(text) or OUTREACH.search(text):
        for target, match in destinations:
            clause = _clause(text, match)
            timing = _linked_timing(text, destinations, target, match, clause)
            if DISCOUNT.search(clause):
                continue
            allowed = OUTREACH.search(clause) or (RULE_CUE.search(text) and
                      (timing or re.search(r'\bfollow[- ]?up\b|\breassess\w*\b', clause, re.I)))
            if allowed:
                plans.append(_instruction(text, target, match, timing=timing[0] if timing else None, quote=text, reader='rules'))
    return plans


def _model_instruction(text, destinations, proposal):
    citation = _rebind(text, proposal['quote'])
    if citation is None:
        return None
    proposed = proposal['with_whom'].strip()
    proposed_roles = {label.casefold() for label, _ in _destinations(proposed)}
    quoted = [(target, match) for target, match in destinations
              if citation.start() <= match.start() < match.end() <= citation.end()]
    if not proposed and len(quoted) != 1:
        return None
    for target, match in quoted:
        # Provider abbreviations and role labels can normalize to the same destination.
        # A proposed name still has to appear inside the cited source words.
        if proposed and target.casefold() not in proposed_roles and not proposed.casefold().startswith(match[0].casefold()):
            continue
        clause = _clause(text, match)
        if DISCOUNT.search(clause) or not CUE.search(clause):
            continue
        if not INTENT.search(text) and not re.search(r'\bfollow[- ]?up\b|^\s*cardiology review\b', clause, re.I):
            continue
        timing = _linked_timing(text, destinations, target, match, clause)
        if timing:
            proposed_time = ' '.join(proposal['when'].casefold().split())
            verified = ' '.join(timing[0].casefold().split())
            same = verified == proposed_time
            date_only = re.fullmatch(r'date_\d+', proposed_time) and proposed_time in verified
            if not (same or date_only):
                timing = None
        quote = text if timing and not _rebind(citation[0], timing[0]) else citation[0]
        return _instruction(text, target, match, timing=timing[0] if timing else None, quote=quote, reader='medgemma2')
    return None


def _bottled(text, destinations):
    if not destinations and (surgery := _SURGERY_FOLLOWUP.search(text)):
        destinations = [('surgery', surgery)]
    if len(destinations) != 1:
        return None
    (target, role), = destinations
    slot = text[:role.start()] + '__destination__' + text[role.end():]
    for shape in _BOTTLE_SHAPES:
        match = shape.fullmatch(slot)
        if not match:
            continue
        fields = match.groupdict()
        plan = _instruction(text, target, role, timing=fields.get('when'), quote=text, reader='discharge_bottle')
        if status := fields.get('status'):
            status = status.lower()
            plan['status'] = 'recommended' if status in ('recommend','advised') else status
        if condition := fields.get('condition'):
            plan['condition'] = condition
        return plan
    return None


def _proposals(text, identity, readings, *, bottle=False):
    destinations = _destinations(text)
    if bottle and (plan := _bottled(text, destinations)) is not None:
        return [plan]
    rules = _rules(text, destinations)
    if not identity or not destinations:
        return rules
    covered = {r['destination'] for r in rules}
    extra_time = len(destinations) == 1 and bool(TIME.search(text)) and not any(r['when'] for r in rules)
    if covered == {target for target, _ in destinations} and not extra_time:
        return rules
    if text not in readings:
        outputs, status = local_model.read(identity, text)
        readings[text] = (
            [p for candidate in outputs if (p := _model_instruction(text, destinations, candidate))], status)
    found, _ = readings[text]
    existing = {(p['destination'], p['activity'], p['when'], p['condition'], p['responsible_party']) for p in rules}
    return rules + [p for p in found if (p['destination'], p['activity'], p['when'], p['condition'], p['responsible_party']) not in existing]


def _source_plan(episode, doc, part, dates):
    quote = _restore(part['quote'], dates)
    exact = _rebind(doc['text'], quote)
    if not exact:
        return None
    anchor = episode['discharge_date'] if doc['scope'] == 'index_discharge' else doc['day']
    when = _timing(_restore(part['when'], dates) if part['when'] else None, anchor)
    condition = _restore(part['condition'], dates) if part['condition'] else None
    evidence = {'record_id': doc['record_id'], 'source': doc['source'], 'source_date': doc['day'],
                'available_date': doc['available'], 'scope': doc['scope'], 'quote': exact[0],
                'start': exact.start(), 'end': exact.end()}
    return {**part, 'quote': exact[0], 'when': when, 'condition': condition, 'evidence': evidence}


def attach(db, rows, as_of):
    """Enrich only the plan workflow. Existing observations and proposed work are independent."""
    tables = CA.tables(db)
    stays = defaultdict(list)
    for pid, admit, discharge, kind, org in db.execute(
        """SELECT patient_id,substr(admit_date,1,10),substr(discharge_date,1,10),type,organization_id
        FROM stay WHERE discharge_known=1 AND discharge_date IS NOT NULL AND substr(discharge_date,1,10)<=?""", (as_of,)):
        stays[pid].append({'patient_id': pid, 'admit_date': admit, 'discharge_date': discharge, 'type': kind,
                          'organization': org or 'unknown'})
    identity = local_model.configured()
    bottle = bottle_identity()
    reused = set()
    readings = {}
    totals = Counter(dict.fromkeys(('discharges_with_documented_plans', 'discharges_with_outreach',
                                   'destinations', 'discharges_with_model_evidence'), 0))
    for row in rows:
        episode = {k: row[k] for k in ('patient_id','admit_date','discharge_date','type','organization')}
        docs = _documents(db, tables, episode, stays[episode['patient_id']], as_of)
        variants = {}
        for d in docs:
            for line in _segments(d['text']):
                normalized, dates = _mask_dates(line)
                for part in _proposals(normalized, identity, readings, bottle=bool(bottle)):
                    if (plan := _source_plan(episode, d, part, dates)) is None:
                        continue
                    if part['reader'] == 'discharge_bottle':
                        reused.add(d['record_id'])
                    when = plan['when'] or {}
                    key = (plan['destination'], plan['activity'], when.get('kind'), when.get('date'), when.get('start'),
                           when.get('end'), when.get('wording') if when.get('kind') == 'verbatim' else None,
                           plan['condition'], plan['responsible_party'])
                    group = variants.setdefault(key, {**plan, 'evidence': [], 'readers': [], 'documented_statuses': []})
                    if plan['evidence'] not in group['evidence']:
                        group['evidence'].append(plan['evidence'])
                    if plan['reader'] not in group['readers']:
                        group['readers'].append(plan['reader'])
                    if plan['status'] not in group['documented_statuses']:
                        group['documented_statuses'].append(plan['status'])
        plans = list(variants.values())
        for plan in plans:
            del plan['reader'], plan['quote'], plan['status']
        row['documented_followup_plans'] = plans
        row['documented_followup_status'] = 'documented' if plans else 'unknown'
        row['followup_plan_summary'] = '; '.join(dict.fromkeys(
            f"{p['destination']} — {p['when']['wording'] if p['when'] else 'timing unstated'}"
            + (f" ({p['condition']})" if p['condition'] else '') for p in plans)) or 'Unknown'
        totals['discharges_with_documented_plans'] += bool(plans)
        totals['discharges_with_outreach'] += any(p['activity'] == 'outreach' for p in plans)
        totals['destinations'] += len({p['destination'] for p in plans})
        totals['discharges_with_model_evidence'] += any('medgemma2' in p['readers'] for p in plans)
    model_reads = Counter(status for _, status in readings.values())
    return {**totals, 'discharges_without_documented_plan': len(rows) - totals['discharges_with_documented_plans'],
            **({'bottle': {'version': bottle, 'original_records_reused': len(reused)}} if bottle else {}),
            'model': {'enabled': bool(identity), 'unique_candidate_passages': len(readings),
                      'completed': model_reads['completed'], 'failed': model_reads['failed'],
                      'deferred': model_reads['deferred'], 'new_paid_api_calls': 0}}
