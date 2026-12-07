"""Pre-send checks shared by chart, warehouse, workspace and continuation answers."""
import json
import re

from ...contracts import digest

VERSION = 1
GROUPS = {
    'patient': ('patient_id', 'person_id', 'patient', 'person', 'patient_name'),
    'hospital': ('organization_id', 'facility_id', 'hospital_id', 'hospital', 'org', 'facility', 'hospital_name'),
    'clinic': ('clinic_id', 'practice_id', 'clinic', 'practice', 'organization_id'),
    'visit': ('visit_group_id', 'visit_id', 'index_id', 'encounter_id', 'appointment_id'),
}
ENTITY = re.compile(r'\b(?:SYN-[A-Z0-9]+-[A-Z0-9]+|WHP-[A-Z0-9]+|P-(?:HF)?[0-9]+|VG-[A-Z0-9]+)\b', re.I)


def requested_groups(question):
    """The output grain is different from a filter such as 'all hospitals'."""
    found = []
    for name in GROUPS:
        noun = {'patient':'(?:patient|person|member)', 'hospital':'(?:hospital|facility)',
                'clinic':'(?:clinic|practice)','visit':'(?:visit|stay|discharge|encounter)'}[name]
        if re.search(r'\b(?:for each(?: (?:eligible|scheduled|qualifying|individual))?|by|per|which|each(?: (?:eligible|scheduled|qualifying|individual))?)\s+'
                     + noun + r'(?:s|ies)?\b|\b'+noun+r'-by-'+noun+r'\b',question,re.I):
            found.append(name)
    return found


def group_columns(columns, group):
    return [c for c in columns if str(c).lower() in GROUPS[group]]


def linked_table_ids(question, item, results):
    """Deliver the complete source table behind an explicit promise of individual rows."""
    text = item.get('text','')
    if not re.search(r'\b(?:each row|list(?:ed)? separately|rows? (?:shown|below|above|give)|'
                     r'by hospital|per.patient|for each|table\s+#?\d+|patient.by.patient)\b',text,re.I):
        return []
    refs = item.get('tables') or []
    explicit = {int(n) for n in re.findall(r'\btable\s+#?(\d+)\b',text,re.I)}
    out = []
    for group in requested_groups(question):
        candidates = []
        for i in refs:
            if type(i) is not int or not 1 <= i <= len(results):continue
            row = results[i-1]
            columns, values = row.get('columns') or [], row.get('rows') or []
            if (not row.get('sql') or not group_columns(columns,group) or
                    not 1 < len(values) <= 500 or row.get('complete') is False or
                    row.get('row_count',len(values)) != len(values) or row.get('document_selection') or
                    any(str(c).lower() in ('payload','text','note_text') for c in columns)):
                continue
            if any(not isinstance(v,(tuple,list)) or len(v)!=len(columns) for v in values):continue
            if len(json.dumps(values, default=str))>64000:continue
            candidates.append(i)
        if explicit.intersection(candidates):
            out.extend(i for i in candidates if i in explicit)
        elif len(candidates)==1:
            out.extend(candidates)
        elif candidates:
            # Complementary projections may share an exact roster. Require one
            # row per key in every table and the identical set in every projection.
            rosters=[]
            for i in candidates:
                table=results[i-1]
                key=group_columns(table['columns'],group)[0]
                members=[r[table['columns'].index(key)] for r in table['rows']]
                if None in members or len(set(members)) != len(members):
                    break
                rosters.append(set(members))
            if len(rosters)==len(candidates) and all(r==rosters[0] for r in rosters):
                out.extend(candidates)
    return list(dict.fromkeys(out))


def verify_cells(item, results):
    """Keys select one source row. Every claimed field must match that same row."""
    refs=item.get('cells',[])
    if not isinstance(refs,list):
        return 'Supply cell bindings as a list.'
    for ref in refs:
        if not isinstance(ref,dict):return 'Identify the source table, row keys and values.'
        table,keys,values=ref.get('table'),ref.get('keys'),ref.get('values')
        if (type(table) is not int or table not in (item.get('tables') or []) or
                not 1<=table<=len(results) or not isinstance(keys,dict) or not isinstance(values,dict) or not values):
            return 'Bind the claim to its cited table, field and identifying row keys.'
        rec=results[table-1];cols=rec['columns']
        if not (keys.keys() | values.keys()) <= set(cols):
            return 'Use the actual result column names for each key and value.'
        if not keys and len(rec['rows'])!=1:
            return 'Select one row with its patient, encounter, class, group or date keys.'
        matches=[r for r in rec['rows'] if all(r[cols.index(k)]==v for k,v in keys.items())]
        if len(matches)!=1:
            return 'The supplied keys do not select exactly one row. Check the subject, date and group.'
        if any(matches[0][cols.index(k)]!=v for k,v in values.items()):
            return 'A value does not match its field on the selected row. Repair it from that row.'
    return None


def attributed_issue(item, results):
    """Detect positive wrong-subject evidence without treating an implicit ID as an error."""
    ids=set(ENTITY.findall(item.get('text','').upper()))
    if len(ids)!=1:return None
    ident=ids.pop()
    keys=('visit_group_id','index_id','return_id','encounter_id') if ident.startswith('VG-') else ('patient_id','person_id')
    observed=set()
    for i in item.get('tables') or []:
        if type(i) is not int or not 1<=i<=len(results):continue
        row=results[i-1]
        # Aggregates without entity columns or an incomplete read can also support a claim.
        if not row or row.get('complete') is False:return None
        present=[row['columns'].index(c) for c in keys if c in row['columns']]
        if not present:return None
        for r in row['rows']:
            observed.update(str(r[j]).upper() for j in present if r[j] is not None)
    if observed and ident not in observed:
        return 'The cited rows identify a different subject. Retrieve the row for '+ident+' or correct the stated identity.'
    return None


# Reject a concrete contradiction only when the matching source field is present.
# A value that is absent everywhere may be an intentional calculation.
MEASURES = (
    (r'(?:systolic(?: blood pressure)?|sbp)', ('systolic','sbp','systolic_bp')),
    (r'(?:diastolic(?: blood pressure)?|dbp)', ('diastolic','dbp','diastolic_bp')),
    (r'(?:a1c|hba1c)', ('a1c','hba1c','a1c_percent')),
    (r'(?:ejection fraction|lvef)', ('ef','lvef','ejection_fraction')),
)


def wrong_row(item, results):
    for sentence in re.split(r'(?<=[.!?])\s+|[;\n]', item['text']):
        subjects = set(ENTITY.findall(sentence.upper()))
        if len(subjects) != 1 or re.search(r'\b(?:target|goal|threshold|mean|average|change|increase|decrease)\b', sentence, re.I):
            continue
        subject = next(iter(subjects))
        dates = set(re.findall(r'\b20\d\d-\d\d-\d\d\b', sentence))
        if len(dates) > 1:
            continue
        for name, fields in MEASURES:
            match = re.search(r'\b' + name + r'\s*(?:was|of|is|=|:)??\s*(\d+(?:\.\d+)?)', sentence, re.I)
            if not match:
                continue
            claimed = float(match[1])
            belongs = elsewhere = False
            for number in item.get('tables', []):
                table = results[number-1]
                cols = table['columns']
                keys = [cols.index(c) for c in group_columns(cols, 'patient')]
                values = [cols.index(c) for c in cols if c.lower() in fields]
                datecols = [cols.index(c) for c in cols if c.lower() in ('date','event_date','measurement_date','observed_date')]
                if not keys or not values or dates and len(datecols) != 1:
                    continue
                for row in table['rows']:
                    if not any(str(row[i]).replace('.', '', 1).isdigit() and float(row[i]) == claimed for i in values):
                        continue
                    if (any(str(row[i]).upper() == subject for i in keys)
                            and (not dates or str(row[datecols[0]])[:10] in dates)):
                        belongs = True
                    else:
                        elsewhere = True
            if elsewhere and not belongs:
                return 'The stated measurement belongs to a different patient or date in the cited rows.'
    return None


def prepare_finding(question,item,results):
    if not isinstance(item,dict) or not isinstance(item.get('text'),str):return None
    problem=verify_cells(item,results) or attributed_issue(item,results) or wrong_row(item,results)
    if problem:return problem
    linked=linked_table_ids(question,item,results)
    shown=item.get('display',[])
    if linked and isinstance(shown,list): item['display']=list(dict.fromkeys([*shown,*linked]))
    return None


def recorded_tables(receipt, context):
    """Resolve ordinal citations through their exact SQL and unique scoped read."""
    queries = (receipt.get('takeover') or {}).get('queries') or []
    if not queries or (receipt.get('takeover') or {}).get('inherited_tables') or not all(isinstance(q,str) for q in queries):
        return []
    reads = {}
    key = lambda sql: sql.strip().rstrip(';')
    for o in context.get('observations', []):
        row = o.get('evidence') or {}
        if o.get('kind')=='read_only_query' and o.get('cohort_digest') is None and row.get('complete'):
            reads.setdefault(key(row['sql']),[]).append(row)
    # Never guess a table number from observation order. No inheritance can be
    # assumed if execution and the captured query ledger disagree.
    if any(len(reads.get(key(q),[]))!=1 for q in queries):
        return []
    return [reads[key(q)][0] for q in queries]


def materialize(question, result, review, context):
    from copy import deepcopy
    receipt=result.get('planner_receipt') or {}
    rows=recorded_tables(receipt,context)
    if not rows or receipt.get('handoff_policy')!='scoped_read_only_analyst':
        return result
    calls=[n for call in review.get('tools',[]) if call.get('tool')=='query'
           for n in call.get('observations',[]) if type(n) is int]
    # The analyst's own observed highest table number must agree with the ledger.
    if not calls or max(calls)!=len(rows):
        return result
    visible=list(result['answer'].get('evidence_tables') or [])
    additions=[]
    for item in review.get('findings',[]):
        for i in linked_table_ids(question,item,rows):
            row=rows[i-1]
            if not any(t.get('columns')==row['columns'] and t.get('rows')==row['rows'] for t in visible):
                table={'columns':row['columns'],'rows':row['rows'],'title':'Source rows for '+', '.join(row['columns'][:4])}
                visible.append(deepcopy(table))
                additions.append(i)
    if not additions:return result
    return {**result,'answer':{**result['answer'],'evidence_tables':visible,'show_evidence_with_answer':True}}


def quote_mismatches(text, records):
    """Check verbatim spans against individual original field values, including nested FHIR."""
    import unicodedata
    def normalize(words):
        return ' '.join(unicodedata.normalize('NFKC',words).replace('’',"'").replace('“','"').replace('”','"').casefold().split())
    def strings(value):
        if isinstance(value,str):
            yield normalize(value)
        elif isinstance(value,dict):
            for child in value.values():
                yield from strings(child)
        elif isinstance(value,list):
            for child in value:
                yield from strings(child)
    spans = list(strings(records))
    return [quote for quote in re.findall(r'[“"]([^“”"\n]{8,})[”"]',text)
            if '…' not in quote and '...' not in quote and not any(normalize(quote) in span for span in spans)]


def checked_public(question,result,context=None,*,cached=False):
    """Run on the user-visible envelope, including cached answers and nonanalytic routes."""
    context=context or {}
    raw=result.get('answer')
    nested=isinstance(raw,dict)
    answer=dict(raw) if nested else {'status':result.get('status') or result.get('decision'),
        'headline':raw if isinstance(raw,str) else result.get('headline'), 'table':result.get('rows') or [],
        'evidence_tables':result.get('evidence_tables') or []}
    prior=dict(result.get('release_decision') or {})
    original = context.get('original_question') or question or result.get('question') or ''
    old = prior.get('shared_check') or {}
    scope = context.get('source')
    if scope is None and result.get('source_sha256'):
        scope = {'chart_sha256': result['source_sha256']}
    source_hash = digest(scope) if scope is not None else old.get('scope')

    def fingerprint():
        return digest({'answer': answer, 'headline': result.get('headline'), 'caveats': result.get('caveats'),
                       'patient': result.get('patient'), 'clarification': result.get('clarification')})

    status = answer.get('status') or result.get('status')
    subjects = {o['evidence'].get('patient_id') for o in context.get('observations', [])
                if o.get('kind') == 'selected_patient_chart'}
    mismatch = (prior.get('decision') == 'source_binding_unresolved' or
                scope is not None and old.get('scope') and old['scope'] != source_hash or
                subjects and result.get('patient') and result['patient'] not in subjects or
                result.get('source_sha256') and isinstance(scope, dict) and scope.get('chart_sha256') != result['source_sha256'])
    if old and old.get('question') != digest(original) and scope is not None:
        mismatch = True
    view = fingerprint()
    if cached and old.get('view') and view != old['view']:
        mismatch = True
    if not mismatch and old.get('version') == VERSION and old.get('view') == view and old.get('question') == digest(original):
        return result

    text = answer.get('headline') or result.get('headline') or ''
    tables = answer.get('evidence_tables') or result.get('evidence_tables') or []
    columns = [str(c) for t in tables if isinstance(t,dict) for c in t.get('columns',())]
    columns.extend(c for row in answer.get('table') or [] if isinstance(row,dict) for c in row)
    groups = {g:bool(group_columns(columns,g)) for g in requested_groups(original)}
    missing_rows = (not tables and not answer.get('table') and not answer.get('patient_ids') and
                    groups and re.search(r'\b(?:listed separately|rows? (?:below|above|shown)|see (?:the )?(?:attached )?table|in the attached table)\b', text, re.I))
    out = dict(result)
    if mismatch or missing_rows:
        reason = ('The source or patient associated with this answer could not be verified.' if mismatch else
                  'The requested grouped rows were referenced but were not delivered.')
        if mismatch:
            answer = {'status':'partial','headline':reason,'table':[],'evidence_tables':[],'missing':[reason]}
        else:
            answer = {**answer,'status':'partial','missing':list(dict.fromkeys([*(answer.get('missing') or []),reason]))}
        if nested:
            out['answer'] = answer
        else:
            out.update(status='partial',answer=answer['headline'],rows=answer['table'],evidence_tables=answer['evidence_tables'],
                       caveats=list(dict.fromkeys([*([] if mismatch else out.get('caveats') or []),reason])))
        if mismatch:
            for key in ('headline','patient_ids','count','value','rows','evidence_tables','plan','action_context','order_context'):
                if key in out:
                    out.pop(key)
            out.update(status='partial', clinical_execution_authorized=False)
        state = 'source_mismatch' if mismatch else 'open_findings'
    elif result.get('clarification') or result.get('clarification_checkpoint') or status == 'clarify':
        state = 'needs_clarification'
    elif result.get('release_interrupted') or status in ('unfinished','failed','error'):
        state = 'unfinished'
    elif answer.get('missing') or status in ('partial','unanswered','not_answered','no_answer'):
        state = 'open_findings'
    elif 'retrieval' in result and not raw:
        state = 'retrieval_only'
    elif text or tables or answer.get('table') or any(answer.get(k) is not None for k in ('value','count','patient_ids')):
        state = 'delivered'
    else:
        state = 'no_answer'
    reviews = [o['evidence'] for o in context.get('observations',[]) if o.get('kind')=='analyst_finding_review']
    cells = sum(len(x.get('cells') or []) for r in reviews[-1:] for x in r.get('findings',[]))
    receipt = dict(version=VERSION, question=digest(original), scope=source_hash, state=state,
                   matched_cell_claims=cells if reviews else old.get('matched_cell_claims',0), requested_groups=groups,
                   view=fingerprint(), scope_of_check='Displayed output and available source bindings. Free prose may contain unverified claims.')
    out['release_decision'] = {**prior,'shared_check':receipt}
    return out
