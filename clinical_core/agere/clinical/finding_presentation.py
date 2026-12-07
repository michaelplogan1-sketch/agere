"""Present checked source rows and original excerpts alongside the answer that requested them."""
from collections import Counter
import re

from sqlglot import exp
from ..tiered import governed

RANK_WORDS = dict(zip('one two three four five six seven eight nine ten'.split(), range(1,11)))


def ranked_rows(question, tables, reads):
    """Verify a ranked result against its full received cohort, including equal values at the boundary."""
    match=re.search(r'\b(\d+|'+ '|'.join(RANK_WORDS) +r')\s+(?:longest|shortest|highest|lowest|largest|smallest)\b|\b(?:top|bottom)\s+(\d+)\b',question,re.I)
    if not match or not re.search(r'\btie(?:s|d)?\b',question,re.I):
        return None
    number=(match[1] or match[2]).lower()
    n=int(number) if number.isdecimal() else RANK_WORDS[number]
    if n<1:return None
    for table in reversed(tables):
        columns=table.get('columns',[])
        rows=table.get('rows',[])
        chosen=next((r for r in reads if r['columns']==columns and r['rows']==rows),None)
        if not chosen or len(rows)<n:continue
        query=governed._sql_tree(chosen['sql'])
        if not isinstance(query, exp.Select) or not query.args.get('order'):continue
        order=query.args['order'].expressions[0]
        if not isinstance(order.this,exp.Column) or order.this.name not in columns:continue
        metric=order.this.name
        descending=bool(order.args.get('desc'))
        if descending!=bool(re.search(r'\b(?:top|longest|highest|largest)\b',match[0],re.I)):continue
        for base in reads:
            if len(base['rows'])<=len(rows) or not set(columns)<=set(base['columns']):continue
            universe=governed._sql_tree(base['sql'])
            if not isinstance(universe,exp.Select) or any(universe.args.get(k) for k in ('limit','offset','group','distinct')):continue
            left,right=query.args.get('from_'),universe.args.get('from_')
            if (not left or left!=right or query.args.get('joins')!=universe.args.get('joins') or
                    query.args.get('with_')!=universe.args.get('with_') or chosen.get('params')!=base.get('params')):continue
            predicate=universe.args.get('where')
            selection=query.args.get('where')
            if not predicate or not selection or predicate.this not in list(selection.this.walk()):continue
            indexes=[base['columns'].index(c) for c in columns]
            j=base['columns'].index(metric)
            if any(type(row[j]) not in (float,int) for row in base['rows']):continue
            boundary=sorted((row[j] for row in base['rows']),reverse=descending)[n-1]
            target=[tuple(row[i] for i in indexes) for row in base['rows']
                    if (row[j]>=boundary if descending else row[j]<=boundary)]
            if Counter(target)!=Counter(map(tuple,rows)):continue
            tied=sum(row[j]==boundary for row in base['rows'])
            metric_label=metric.replace('_',' ').replace('los ', 'length of stay in ')
            return table,(f'The requested ranking of {n} includes {len(rows)} records after ties. '
                          f'{tied} share the cutoff of {boundary:g} ({metric_label}). '
                          'The table gives each selected record and its source fields.')
    return None


def present(question, answer, review, context):
    """Only use tables already selected for this answer and observations in its original scope."""
    tables=list(answer.get('evidence_tables') or [])
    out=dict(answer)
    reads=[o['evidence'] for o in context.get('observations',[]) if o['kind']=='read_only_query'
           and o.get('cohort_digest') is None and o['evidence'].get('complete')]
    lead=(out.get('headline') or '').strip()
    additions=[]
    priority=[]
    inventory=next((o['evidence'] for o in context.get('observations',[]) if o['kind']=='subject_coded_inventory'
                    and o.get('cohort_digest') is None and o['evidence']['subject'].casefold() in question.casefold()),None)
    # An all-history register can support an open chart inventory. A limited
    # time window, negation or status requires the analyst's scoped query.
    scope = next((clause for clause in re.split(r'[?!.;]', question.lower())
                  if re.search(r'\bcodes?\b', clause) and re.search(r'\bdiagnos', clause)), '')
    eligible = re.search(r'\b(?:on (?:the|my|their) chart|ever recorded|on file|all recorded)\b', scope)
    limited = re.search(r'\b(?:since|during|between|excluding|except|only|without|last|active|inactive|before \d|after|prior to|as of|before [a-z]+ \d|by \d|20\d{2})\b', scope)
    inventory_presented = False
    if inventory and eligible and not limited:
        columns = inventory['columns']
        selected = []
        for row in inventory['rows']:
            words = [v for v in re.findall(r'[a-z]+', str(row[columns.index('concept')]).lower())
                     if v not in {'chronic', 'disorder', 'disease', 'unspecified', 'other', 'type'}]
            if words and re.search(r'\b'+r'\s+'.join(map(re.escape,words))+r'\b',scope):
                selected.append(row)
        if selected:
            table=dict(title='Chart codes and recorded dates for the named conditions',columns=columns,rows=selected)
            dates=list(dict.fromkeys((row[columns.index('icd10')],row[columns.index('label')],row[columns.index('diagnosis_date')]) for row in selected))
            if len(dates)<=24:
                additions.append('Chart codes and diagnosis dates\n'+'\n'.join(f'{code} — {label} ({day or "diagnosis date unavailable"})' for code,label,day in dates))
            inventory_presented = True
            tables.insert(0,table)
            priority.append(table)
    if not review.get('complete'):
        ranked=ranked_rows(question,tables,reads)
        if ranked:
            table, headline=ranked
            priority.append(table)
            if lead=='The source review did not finish.':lead=''
            additions.append(headline)
        for table in (tables if not inventory_presented else []):
            cols=table.get('columns',[])
            # Source code, label, and date are reported together so a dated clinical
            # entry cannot acquire the date of another row with the same code.
            code=next((c for c in cols if c in ('icd10','loinc','rxnorm','snomed','diagnosis_code')),None)
            label=next((c for c in ('label','display','name','normalized_label') if c in cols),None)
            if not code or not label or not re.search(r'\bcodes?\b',question,re.I):continue
            confirmed=next((r for r in reads if r['columns']==cols and r['rows']==table['rows']),None)
            if confirmed is None:continue
            date=next((c for c in ('diagnosis_date','event_date','service_date','recorded_date') if c in cols),None)
            summary=[]
            for row in table['rows']:
                c,v=row[cols.index(code)],row[cols.index(label)]
                if c is None or v is None:continue
                concept=row[cols.index('concept')] if 'concept' in cols else None
                names=[str(s).replace('_',' ').casefold() for s in (v,concept) if s]
                matches=any(re.search(r'\b'+re.escape(word)+r'\b',question,re.I) for name in names for word in name.split()
                            if len(word)>3 and word not in {'with','without','type','unspecified','disorder','other','disease','stage','primary','status'})
                if not matches and str(c).casefold() not in lead.casefold():continue
                day=row[cols.index(date)] if date else None
                fact=f'{c} — {v}'+(f' ({date.replace("_"," ")} {day})' if day else f' ({date.replace("_"," ")} unavailable)' if date else '')
                if fact not in summary:summary.append(fact)
            if 0<len(summary)<=12:
                additions.append('Coded entries in the selected records\n'+'\n'.join(summary))
                if table not in priority:priority.append(table)
        if re.search(r'\bquot(?:e|es|ation|ations)\b|\bverbatim\b|\bexact wording\b',question,re.I):
            quotes={}
            for item in review.get('findings',[]):
                for entry in item.get('quotes',[]):
                    if entry.get('quote') and entry.get('record_id'):quotes.setdefault(entry['quote'],entry['record_id'])
            if quotes:
                additions.append('\n'.join(f'“{words}” ({rid})' for words,rid in list(quotes.items())[:3]))
    if additions:
        out['headline']='\n\n'.join(v for v in [lead,*additions] if v)
    if priority:
        out['evidence_tables']=priority+[t for t in tables if t not in priority]
    if tables:
        out['show_evidence_with_answer']=True
    return out
