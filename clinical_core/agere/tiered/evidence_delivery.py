"""Track requested outputs and render them only from evidence produced inside this question."""
import json
import re

from sqlglot import exp
from . import governed, narrative, store


def cited_observations(text, results, visible):
    """A reference to a numbered result must point to a table the reader can actually open."""
    indices = dict.fromkeys(int(n) for n in re.findall(r'\b(?:in|from|see|per|shown in)\s+table\s+#?(\d{1,3})\b',text,re.I))
    attachments=[]
    missing=[]
    for number in indices:
        if not 1 <= number <= len(results):
            missing.append(number)
            continue
        result=results[number-1]
        columns=result.get('columns')
        rows=result.get('rows')
        if not result.get('sql') or not columns or not isinstance(rows,(list,tuple)):
            missing.append(number)
            continue
        # Give an existing public table its cited name so the reader can find it.
        title='Table '+str(number)
        existing=next((t for t in visible if t.get('columns')==columns and t.get('rows')==rows),None)
        if existing is not None:
            if not str(existing.get('title','')).startswith(title+' · '):
                existing['title']=title+' · '+str(existing.get('title') or 'Query result')
            continue
        shown=[];size=0
        for row in rows[:500]:
            n=len(json.dumps(row,ensure_ascii=False,default=str))
            if size+n>64000:
                break
            size+=n;shown.append(row)
        if len(shown)<len(rows) or len(rows)>=500:
            title+=' · bounded display, '+str(len(shown))+' rows shown'
        attachments.append({'title':title,'columns':columns,'rows':shown})
    return attachments,missing


INSTRUCTIONS = """
Choose tools by the requested evidence. For a compound request you may add "requirements" to a useful action.
Each item has "request" (an exact phrase copied from the original question) and "tool" (sql, notes, or availability).
Cover all material outputs including denominators, exact source wording and limits on inference. Group related SQL
outputs that can share a table. SQL owns cohorts, counts, timing, linkage, arithmetic, and amounts. Preserve the
unit of the denominator before joining events. Match patient, effective period and identifiers at the requested
grain. A payer on a claim does not by itself prove enrollment. Only a request for a contractual determination
requires a contract rule. For observed payer attribution, ask_member_period is one row per patient, attribution_payer_id
and attribution_month. ask_member_medical_claim and ask_member_pharmacy_claim join every original claim version to
that same patient's same-payer service/fill month. ask_member_dispensing joins received fills to member months regardless of who paid for the fill.
ask_member_visit attaches the source encounter month. ask_member_started_visit_group attaches each grouped
ED, observation or inpatient episode to its start month; ask_member_discharged_stay includes only known inpatient
discharges in the discharge month. Filter attribution_payer_id and the requested period. Current/final/payment/version
filters still belong to the question. ask_claim_predecessor resolves the declared predecessor by original ID, patient,
and payer. Its recorded_reverse_id is independent evidence. Only require that reverse ID when the user explicitly
requests reciprocal confirmation. A prior row may carry its superseded status without naming the replacement.
For a PCP panel use patient.pcp_practice_id. For a note use SQL to select document IDs and then read or interpret them.
For a requested fact that is unobservable, inspect the relevant source and say what record, timestamp and
link would establish it. Ask a clarifying question when user intent changes the result.

Run independent queries together using {"queries":[{"sql":"SELECT ..."},{"sql":"SELECT ..."}]}. For a bounded
selection of document IDs include "read_for":"exact words from the question" alongside that SQL to have System One
read the returned notes immediately. Use interpret_notes for a whole population. Each query returns a
numbered table through the same scoped executor. Do dependent work after seeing the results. Finish normally
with {"answer":"...","table":null,"caveats":[]} whenever the evidence answers the question. Never take a turn
just to label evidence. To deliver source tables directly, use a 1-based requirement number. Add "covers":[1,...] to a SQL query only when its ENTIRE result directly answers
those structured requirements and should be shown to the user (never for exploratory SQL or a document selection).
You can also finish using {"report":[{"item":1,"table":2},{"item":2,"record_id":"...","quote":"exact source words"},
{"item":3,"checked":["actual inspected table"],"limitation":"specific limit and evidence needed"}]}.
You may cite several tables or passages for the same item. Code shows the complete selected rows or dated excerpts.
Use the actual tool that found the evidence even if your original plan suggested another. Respect the user's source, timeframe and units in column aliases. If all requirements
are complete, deliver immediately. Keep useful completed items when one item remains open.
"""


# The reviewer can confirm the quantitative work and identify a question about
# what those events prove. The evidence limit itself is rendered by code.
INFERENCE_LIMITS = {
    'causation': 'The observed events and their timing alone cannot establish causation or the reason a clinician acted.',
    'actual_use': 'A recorded dispensing alone cannot establish whether or how the patient took the medication.',
    'ordering': 'An absent result alone cannot establish whether the test was ordered, declined, or completed elsewhere.',
    'liability': 'The difference between allowed and paid amounts alone cannot establish member responsibility.',
}

def tool_instructions(membership, note_work):
    """Expose the tools and definitions needed on this turn, leaving the catalog discoverable."""
    policy = (
        'Batch independent SQL with {"queries":[{"sql":"SELECT ..."}]}. A complete query may set deliver_rows:true. '
        'Keep the requested patient, grain, dates and source. Give every requested finding or its evidence limit. '
        'Optional requirements use verbatim request phrases and a tool (sql, notes, availability). '
        'A query may specify covers:[1,...] only for requirements its complete result answers. '
        'Return the actual user-facing findings in the answer string as soon as the observations suffice. '
        'Use a new operation only to resolve a material gap.'
    )
    if not note_work and not membership:
        policy += (' If independent SQL tables fulfill the whole question, use finish_if_complete:true with queries, '
                   'each carrying covers:[requirement numbers]. List ALL original request clauses verbatim in requirements. '
                   'Use descriptive returned columns for every requested output including ranks. Code can present complete rows immediately. '
                   'Omit the flag for exploratory reads, clinical interpretation, unknown information or prose deliverables.')
    if membership:
        policy += (' ask_member_period has distinct people by payer and month. ask_member_medical_claim joins '
                   'the same person, payer and service month. ask_member_dispensing uses the member month '
                   'and keeps fills across payers. Preserve version, status, and time filters. '
                   'A second event may fall outside the attribution month.')
    if note_work:
        policy += (' Add read_for with an exact request phrase when a query selects records for interpretation. '
                   'Use interpret_notes for a population. User-visible reports may select a numbered table, '
                   'a record ID with an exact quote, or a supported limitation.')
    return policy


def interpretation_limit(question, request):
    if not isinstance(request, dict):
        return None
    clause = request.get('clause')
    if not isinstance(clause, str) or len(clause.split()) < 4 or clause.casefold() not in question.casefold():
        return None
    # Requests to inspect the actual underlying explanation still need their
    # own source. A limitation on the rows cannot replace that lookup.
    if re.search(r'\b(?:notes?|narrative|free.text|document(?:ation|ed|s)?|chart review|chart says|order records?)\b', question, re.I):
        return None
    if not re.search(r'\b(?:alone|prove\w*|establish\w*|infer\w*|confirm\w*|mean\w*|demonstrate\w*|evidence of|(?:this|that|it) shows? that|can .{0,55}(?:show|tell|say|explain|determine|know))\b', clause, re.I):
        return None
    kind = request.get('kind')
    triggers = {
        'causation': r'\b(?:cause[ds]?|causal|because|why|reason|explain|attributable|responsible for|led to|due to|indication|intent)\b',
        'actual_use': r'\b(?:took|taken|taking|used|using|adher\w*|ingest\w*)\b',
        'ordering': r'\b(?:order\w*|declin\w*|refus\w*)\b',
        'liability': r'\b(?:responsibil\w*|liabil\w*|owe\w*|out.of.pocket)\b',
    }
    if isinstance(kind, str) and kind in triggers and re.search(triggers[kind], clause, re.I):
        return INFERENCE_LIMITS[kind]
    return None


def source_names(sql):
    tree = governed._sql_tree(sql)
    if tree is None:
        return set()
    aliases = {cte.alias.casefold() for cte in tree.find_all(exp.CTE)}
    return {table.name.casefold() for table in tree.find_all(exp.Table)} - aliases


def missing_source_read(question, answer, results, schema):
    """Catch an explicitly requested source that the final writer admits it never queried."""
    definitions = {
        'prescription': r'prescription|prescriber order',
        'measurement': r'lab(?:oratory)?|measurements?',
        'appointment': r'appointment',
        'fill': r'dispens(?:ing|ed)|pharmacy fill',
    }
    used = set().union(*(source_names(item.get('sql','')) for item in results))
    for table, wording in definitions.items():
        if table not in schema or table in used or not re.search(wording, question, re.I):
            continue
        for sentence in re.split(r'(?<=[.!?])\s+|\n', answer):
            if re.search(wording,sentence,re.I) and re.search(
                    r'no .{0,50}quer(?:y|ies).{0,12}(?:run|made|performed)|'
                    r'(?:not|never|could not|did not|unable to) (?:been )?(?:quer(?:y|ied)|inspect|search|retriev|report)',sentence,re.I):
                return table
    return None


def bind_result_tables(sql, results, readings):
    """Bind an earlier executed table or document reading as data for a new SQL join."""
    if not re.search(r'\bask_(?:result|reading)_\d+\b',sql,re.I):
        return sql, {}
    tree=governed._sql_tree(sql)
    if tree is None or not isinstance(tree,exp.Query):
        raise store.RecipeError('Use one SELECT to query the recorded observations.')
    defined={cte.alias.casefold() for cte in tree.find_all(exp.CTE)}
    refs=sorted({t.name.casefold() for t in tree.find_all(exp.Table)
                 if not t.db and not t.catalog and re.fullmatch(r'ask_(?:result|reading)_\d+',t.name,re.I)})
    if defined.intersection(refs):
        raise store.RecipeError('A query may not redefine a recorded result.')
    params, declarations = {}, []
    for ref in refs:
        _,kind,num=ref.split('_')
        index=int(num)
        record=results[index-1] if kind=='result' and 1<=index<=len(results) else readings.get(index) if kind=='reading' else None
        if record is None:
            raise store.RecipeError('The requested observation is not available in this question: '+ref)
        columns,rows=record['columns'],record['rows']
        if not columns or len(set(str(c).casefold() for c in columns))!=len(columns):
            raise store.RecipeError('Use distinct column aliases before reusing this result.')
        try:
            data=json.dumps(rows,ensure_ascii=False,separators=(',',':'),allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise store.RecipeError('This result contains a non-scalar value that cannot be bound to SQL.') from exc
        if len(data.encode())+sum(len(v.encode()) for v in params.values())>2_000_000:
            raise store.RecipeError('This observation exceeds the join buffer. Narrow or group it with SQL first.')
        parameter='agere_rows_'+ref
        if ':'+parameter in sql:
            raise store.RecipeError('A stored observation parameter cannot be supplied by the planner.')
        params[parameter]=data
        expressions=[f"json_extract(value,'$[{n}]') AS "+'"'+c.replace('"','""')+'"' for n,c in enumerate(columns)]
        declarations.append(ref+' AS (SELECT '+','.join(expressions)+' FROM json_each(:'+parameter+'))')
    return ('WITH '+', '.join(declarations)+' SELECT * FROM ('+sql+')',params) if declarations else (sql,{})


def complete_groups(question, table, db, max_rows=500):
    """Expand an exploratory outer LIMIT when the person requested every group."""
    if not re.search(r'\b(?:each|every|all)\b', question, re.I):
        return None
    if re.search(r'\b(?:top|bottom|sample|examples?|at most|up to|limit(?:ed)? to|on page)\b|\b(?:first|last|largest|smallest|highest|lowest|next)\s+(?:\d+|one|two|three|four|five|ten)\b', question,re.I):
        return None
    tree = governed._sql_tree(table.get('sql',''))
    if not isinstance(tree, exp.Select) or tree.args.get('group') is None:
        return None
    limit = tree.args.get('limit')
    count = limit.expression if limit else None
    if not isinstance(count, exp.Literal) or not count.is_int or not 0 < int(count.this) < max_rows:
        return None
    if len(table['rows']) < int(count.this) and not tree.args.get('offset'):
        return None
    tree.set('offset', None)
    sql = tree.limit(max_rows).sql(dialect='sqlite')
    columns, rows = store.run(sql, table.get('params'), db)
    return {**table,'sql':sql,'columns':columns,'rows':rows}


def observational(sql):
    tree = governed._sql_tree(sql)
    return bool(tree is not None and source_names(sql) and
                all(field.find(exp.Column, exp.AggFunc, exp.Star) is not None
                    for field in getattr(tree,'selects',())))


class EvidenceDelivery:
    def __init__(self, question, cohort=None):
        self.question = question
        self.cohort = cohort
        self.requirements = []
        self.bindings = {}
        self.checked = set()

    def _publish(self):
        from ..clinical import ask_context
        items=[{'id':i,'request':req['request'],'kind':req['tool'],
                'status':'observed' if i in self.bindings else 'open',
                'evidence':self.bindings.get(i,[])}
               for i,req in enumerate(self.requirements,1)]
        if items:
            ask_context.evidence_checklist('requested_findings',{},items,cohort=self.cohort)

    def plan(self, items):
        if self.requirements or not isinstance(items,list):
            return
        original = ' '.join(self.question.casefold().split())
        for item in items:
            if not isinstance(item,dict) or item.get('tool') not in ('sql','notes','availability'):
                return
            phrase = item.get('request')
            if not isinstance(phrase,str) or not phrase.strip() or ' '.join(phrase.casefold().split()) not in original:
                return
        self.requirements = [{'request':i['request'].strip(),'tool':i['tool']} for i in items]
        self._publish()

    def bind(self, entries, results, passages, readings=None):
        if not isinstance(entries,list):
            return
        for entry in entries:
            if not isinstance(entry,dict):
                continue
            index = entry.get('item')
            if type(index) is not int or not 1 <= index <= len(self.requirements):
                continue
            table = entry.get('table')
            if type(table) is int and 1 <= table <= len(results):
                record = results[table-1]
                if (not observational(record['sql']) or len(record['rows']) > 500
                        or governed.check(self.question,record['sql'],record.get('params') or {})):
                    continue
                if self.requirements[index-1]['tool']=='notes':
                    # Metadata can identify which documents to read. A nonempty listing or an
                    # extracted change alone cannot establish what their authors wrote.
                    dependencies=source_names(record['sql'])
                    complete_read=any('ask_reading_'+str(i) in dependencies and not reading.get('unresolved')
                                      and reading.get('decision_coverage',{}).get('complete') is True
                                      for i,reading in (readings or {}).items())
                    empty_selection=record.get('document_selection') and not record['rows'] and record.get('bound')
                    if not (complete_read or empty_selection):
                        continue
                valid = {'table':table}
            elif type(entry.get('reading')) is int:
                target=entry['reading']
                if not readings or target not in readings:
                    continue
                result=readings[target]
                if result['unresolved_checks'] or result['row_count']!=len(result['rows']):
                    continue
                valid={'reading':target}
            elif isinstance(entry.get('record_id'),str):
                rid = entry['record_id']
                observed = passages.get(rid)
                quote = entry.get('quote')
                if not observed or not isinstance(quote,str) or not quote.strip() or not any(quote in span for span in observed['spans']):
                    continue
                valid = {'record_id':rid,'date':observed['date'],'quote':quote}
            elif isinstance(entry.get('limitation'),str) and entry['limitation'].strip():
                checked = entry.get('checked')
                if not isinstance(checked,list) or not checked or not all(isinstance(x,str) and x.casefold() in self.checked for x in checked):
                    continue
                valid = {'checked':list(checked),'limitation':entry['limitation'].strip()}
            else:
                continue
            bound = self.bindings.setdefault(index,[])
            if valid not in bound:
                bound.append(valid)
        self._publish()

    def complete_sql_batch(self, results, first, actions):
        """Deliver only admitted result tables covering the entire structured request."""
        from . import recipes
        if (not self.requirements or self.open_items() or not 1<=len(actions)<=6
                or len(results)-first!=len(actions) or any(r['tool']!='sql' for r in self.requirements)):
            return False
        # A literal requirement cannot silently discard a modifier or trailing clause.
        text=' '.join(self.question.casefold().split())
        for phrase in sorted({r['request'].casefold() for r in self.requirements},key=len,reverse=True):
            text=text.replace(' '.join(phrase.split()),' ')
        if re.sub(r'\b(?:and|then|also|please)\b|[\W_]+','',text):
            return False
        claimed={b.get('table') for group in self.bindings.values() for b in group}
        if claimed!=set(range(first+1,len(results)+1)):
            return False
        for offset,(action,observed) in enumerate(zip(actions,results[first:]),1):
            needed=[r['request'] for i,r in enumerate(self.requirements,1)
                    if {'table':first+offset} in self.bindings.get(i,[])]
            if not needed or not action.get('covers') or not 1<=len(observed['rows'])<=8:
                return False
            if (not observational(observed['sql']) or any(cell is None for row in observed['rows'] for cell in row)
                    or not recipes.validate(' '.join(needed),observed['sql'],observed.get('params') or {},
                                            observed['columns'],observed['rows'])['ok']):
                return False
        return True

    def open_items(self):
        return [r['request'] for i,r in enumerate(self.requirements,1) if i not in self.bindings]

    def render(self, results, readings=None):
        tables, sentences, emitted = [], [], set()
        for index, need in enumerate(self.requirements,1):
            for binding in self.bindings.get(index,[]):
                if 'table' in binding or 'reading' in binding:
                    source = 'table' if 'table' in binding else 'reading'
                    num = binding[source]
                    if (source,num) in emitted:
                        continue
                    emitted.add((source,num))
                    record = results[num-1] if source=='table' else readings[num]
                    columns,rows = record['columns'],record['rows']
                    tables.append({'title':need['request'],'columns':columns,'rows':rows})
                    if not rows:
                        sentences.append('No matching rows for “'+need['request']+'”.')
                    elif len(rows)<=8:
                        sentences.extend(narrative.by_code(columns,[row]) for row in rows)
                    else:
                        sentences.append(f'The table shows {len(rows)} rows for “{need["request"]}”.')
                elif 'quote' in binding:
                    sentences.append(f'{need["request"]} — {binding["date"]} ({binding["record_id"]}): “{binding["quote"]}”')
                else:
                    sentences.append(binding['limitation'])
        return ' '.join(sentences),tables


def requested_interval_orders(question, summary, db):
    """Materialize order records inside the exact patient intervals shown in a returned visit table."""
    if not (re.search(r'\bbetween\b',question,re.I) and re.search(r'\b(?:visits?|appointments?)\b',question,re.I)
            and re.search(r'\b(?:any|all) (?:new )?prescriptions?(?: ordered| written)?[.?!,;]?(?:$|\s+(?:Please|Show|Tell))',question,re.I)):
        return None
    if re.search(r'\b(?:on or after|on or before|inclusive|including (?:either|both) dates)\b',question,re.I):
        return None
    if re.search(r'\b(?:only (?:a |the )?count|just (?:a |the )?count)\b',question,re.I):
        return None
    columns=summary.get('columns',[])
    patient=next((s for s in ('patient_id','patient_identifier') if s in columns),None)
    starts=[s for s in columns if re.search(r'previous|prior|earlier',s,re.I) and 'date' in s]
    ends=[s for s in columns if 'date' in s and s not in starts and not re.search(r'admit|discharge|order|fill|event|end_date',s)]
    if not patient or len(starts)!=1 or len(ends)!=1:
        return None
    windows=[]
    for row in summary.get('rows',[]):
        pid,begin,end=(row[columns.index(s)] for s in (patient,starts[0],ends[0]))
        if not pid or not re.fullmatch(r'\d{4}-\d\d-\d\d',str(end)):
            return None
        if begin is None:
            continue
        if not re.fullmatch(r'\d{4}-\d\d-\d\d',str(begin)) or begin>=end:
            return None
        windows.append([pid,begin,end])
    if not windows or len(set(tuple(w) for w in windows))!=len(windows):
        return None
    # Never exceed the displayed scope, even when other patients have events on these dates.
    sql="""WITH windows AS (SELECT json_extract(value,'$[0]') patient_id,json_extract(value,'$[1]') start_date,
        json_extract(value,'$[2]') end_date FROM json_each(:windows))
        SELECT w.patient_id,w.start_date,w.end_date,p.record_id,p.ordered_date,p.drug_name
        FROM windows w JOIN prescription p ON p.patient_id=w.patient_id
        AND p.ordered_date>w.start_date AND p.ordered_date<w.end_date
        ORDER BY w.patient_id,p.ordered_date,p.record_id"""
    fields={r[1] for r in db.execute('PRAGMA table_info(prescription)')}
    if not {'patient_id','record_id','ordered_date','drug_name'}<=fields:
        return None
    cursor=db.execute(sql,{'windows':json.dumps(windows)})
    rows=cursor.fetchmany(501)
    if len(rows)>500:
        return None
    return {'title':'Prescription records strictly between the two displayed visits. Each row is a source order record. Multiple transactions may describe the same therapy.',
            'columns':[f[0] for f in cursor.description],'rows':[list(row) for row in rows]}
