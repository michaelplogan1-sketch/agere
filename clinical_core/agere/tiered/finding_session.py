"""One read-only warehouse analyst retains the question, executed evidence and unfinished findings."""
import json
import re
import time

from ..clinical import ask_context
from . import models, narrative, store, encounter_note_review

def pieces(question):
    # Preserve decimal values, source IDs, and the full original. These are coverage
    # anchors, not a classifier or a model-generated replacement for the question.
    groups=[part.strip() for part in re.split(r'(?<=[?!])\s+', question) if part.strip()]
    if len(groups)>1 and not groups[-1].endswith(('?','!')):
        # Trailing qualifiers apply to the actual request. Keep them, including
        # extra output instructions, without requiring a fictitious clinical read.
        groups[-2:]=[' '.join(groups[-2:])]
    return groups


def indices(values, maximum):
    return isinstance(values, list) and all(type(n) is int and 1 <= n <= maximum for n in values)


def source_set(row, results, visited=None):
    from .evidence_delivery import source_names
    seen = set() if visited is None else visited
    names = source_names(row.get('compact_scope') or row['sql']) | source_names(row['sql'])
    for name in list(names):
        ref = re.fullmatch(r'ask_result_(\d+)', name)
        if ref and name not in seen and 1 <= int(ref[1]) <= len(results):
            seen.add(name)
            names.update(source_set(results[int(ref[1])-1], results, seen))
    return names


def assess(item, parts, results, schema, passages, question):
    """Accept only source reads or original passages bound to the claimed finding."""
    if not isinstance(item, dict) or not isinstance(item.get('text'), str) or not item['text'].strip():
        return 'Provide the finding in words.'
    ids, tables, display = item.get('parts'), item.get('tables', []), item.get('display', [])
    if not indices(ids, len(parts)) or not ids:
        return 'Identify the request parts this finding answers.'
    if not indices(tables, len(results)) or not indices(display, len(results)) or set(display)-set(tables):
        return 'Cite only successful read numbers for this finding and its displayed tables.'
    cited = [results[i-1] for i in tables]
    sources = item.get('sources', [])
    quotes = item.get('quotes', [])
    if not isinstance(sources, list) or not all(isinstance(s,str) and s in schema for s in sources):
        actual=sorted(set().union(*(source_set(row,results) for row in cited)).intersection(schema))
        return 'Use the actual source names returned with these reads: '+(', '.join(actual) or 'cite a successful read first')+'.'
    if not isinstance(quotes, list):
        return 'Identify the opened source record for each quotation.'
    observed = []
    passage_sources=set()
    # An original with the exact ID in the cited relation is the same evidence
    # even when the analyst cites the relation instead of copying a sentence.
    for row in cited:
        if 'record_id' not in row['columns']:continue
        pos=row['columns'].index('record_id')
        for record in row['rows']:
            doc=passages.get(record[pos]) or {}
            if doc:
                passage_sources.update(doc.get('sources',[]))
                observed.extend([doc.get('date'),*doc.get('spans',[])])
    for q in quotes:
        if not isinstance(q, dict) or not isinstance(q.get('record_id'), str):
            return 'Identify the source record for the quotation.'
        doc = passages.get(q['record_id']) or {}
        quote = q.get('quote')
        if not isinstance(quote, str) or not quote.strip() or not any(quote in span for span in doc.get('spans', [])):
            return 'Open the original and quote its actual wording.'
        observed.extend([quote, doc.get('date')])
        passage_sources.update(doc.get('sources',[]))
    if not ((sources and cited) or observed):
        return 'Run the missing source read, or cite the original passage.'
    observed_sources = passage_sources.union(*(source_set(row, results) for row in cited))
    unread = set(sources) - observed_sources
    if unread:
        return ('The cited evidence does not include '+', '.join(sorted(unread))+'. Its actual sources are '+
                ', '.join(sorted(observed_sources))+'. Cite an existing read that supports the finding, or execute the missing read.')
    if any(not source_set(row, results).intersection(schema) for row in cited):
        return 'This relation has no read from the authorized source.'
    from ..clinical.answer_check import prepare_finding
    issue = prepare_finding(question, item, results)
    if issue:
        return issue
    display = item.get('display', [])
    if any(len(results[i-1]['rows']) > 500 for i in display):
        return 'Narrow the displayed table to the requested scope or compute a grouped result.'
    # A cited table is available to the analyst. Only a displayed table
    # reaches the requester. Resolve references to omitted rows before release.
    promises_rows = re.search(r'\b(?:each row|rows? (?:below|above|shown|listed)|listed separately|by hospital|in (?:the )?(?:following|attached) table|see (?:the )?table)\b', item['text'], re.I)
    if (promises_rows and not display and any(len(row['rows'])>1 for row in cited)
            and re.search(r'\b(?:each|per|by hospital|breakdown|separately|list|which (?:patients|hospitals))\b',question,re.I)):
        return ('Select the display table number with the requested per-person or grouped rows, '
                'or give the requested rows directly without referring to an unseen table. '
                'If the cited table includes a different population, compute the final scoped table.')
    for row in cited:
        observed.extend([row['columns'], row['rows'], len(row['rows'])])
        if row.get('operation')=='encounter_lab_availability':
            from .source_measurements import availability_counts
            groups=availability_counts(row)
            observed.extend([0,*[value for counts in groups.values() for value in counts.values()]])
    # The independent date check keeps intact calendar dates. A display row or the
    # executed date predicate can substantiate an exact result or a scope boundary.
    text = item['text']
    missing_dates=narrative.unsupported_dates(text,[question,*observed],cited)
    if missing_dates:
        return 'Check these exact dates against the cited rows or their date predicates: '+', '.join(missing_dates[:8])+'.'
    # A verified reference to table N is navigation, not a clinical count.
    text=re.sub(r'\btable\s+(\d+)\b',lambda m: 'cited table' if int(m[1]) in tables else m[0],text,flags=re.I)
    numeric_text = narrative.ISO_MONTH.sub(' ', narrative.ISO_DAY.sub(' ', text))
    figures = narrative.finding_numbers(numeric_text)
    have = narrative._numbers(json.dumps([question, *observed], default=str))
    if figures-have:
        from .source_measurements import verified_sql_change
        for row in cited:
            if source_set(row,results).intersection({'measurement','ask_measurement_result'}):
                have.update(verified_sql_change(row,numeric_text))
    numeric = {float(n) for n in have if re.fullmatch(r'\d+(?:\.\d+)?',n)}
    absent = [n for n in figures-have if not (re.fullmatch(r'\d+(?:\.\d+)?',n) and float(n) in numeric)]
    if absent:
        return 'Compute or cite the unsupported numeric values: ' + ', '.join(sorted(absent)[:8])
    return None


def solve(question, *, schema, guide, results, inherited, prepared, steps, documents, passages,
          packet, execute, open_records, may_ask, started, deadline, max_steps, context, notes, note_review=None, specialist_delivery=None, review_delivery=None):
    """Use one tool-enabled subscription conversation. All data access stays on the request thread."""
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from .investigation_tools import atomic

    parts = pieces(question)
    accepted, confirmed, repairs, actions = [], [], [], []
    fallback_tables={}
    outstanding_issues=[]
    draft=[]
    pending = list(parts)
    clarification = None
    complete = False
    review_unavailable = False
    model = models.SLM
    initial_count = len(results)
    answered_queries = {}
    model_turns = None
    delivery_reviews = []
    independently_supported = []

    def deliver(args, *, computed=False):
        nonlocal confirmed, accepted, complete, pending, outstanding_issues, draft, review_unavailable
        items = args.get('findings')
        unresolved = args.get('open')
        if not isinstance(items,list) or not isinstance(unresolved,list):
            return {'repair':'Deliver findings and a list of any unresolved parts.'}
        if any(not isinstance(v,dict) or not indices([v.get('part')],len(parts)) or
               not isinstance(v.get('requested_output'),str) or not isinstance(v.get('next_read'),str) for v in unresolved):
            return {'repair':'An open item must be a requested output with an executable next read. State supported limits in findings.'}
        replace=args.get('replace')
        if replace is not None:
            if not draft or not indices(replace,len(draft)) or len(set(replace))!=len(replace) or len(items)!=len(replace) or not replace:
                return {'repair':'Supply one valid prior finding number per replacement, or omit replace for a complete proposal.'}
            revised=list(draft)
            for number,item in zip(replace,items):revised[number-1]=item
            items=revised
        draft=list(items)
        issues=[]
        rejected=[]
        valid=[]
        for number,item in enumerate(items,1):
            issue=assess(item,parts,results,schema,passages,question)
            if issue:
                issues.append(issue)
                rejected.append(dict(finding=number,issue=issue))
                if isinstance(item,dict) and indices(item.get('parts'),len(parts)) and item.get('parts'):
                    ids=item.get('tables',[])
                    chosen=item.get('display') or ids
                    if indices(ids,len(results)) and indices(chosen,len(results)) and set(chosen)<=set(ids):
                        for number in chosen:
                            row=results[number-1]
                            if len(row['rows'])<=500 and source_set(row,results).intersection(schema):
                                fallback_tables[number]='Executed evidence for '+parts[item['parts'][0]-1]
            else:
                valid.append(item)
        if valid and all(item.get('tables') and not item.get('quotes') for item in valid):
            from . import governed
            selected = {idx for item in valid for idx in item['tables']}
            for index in tuple(selected):
                names = source_set(results[index-1], results)
                selected.update(int(name[11:]) for name in names if re.fullmatch(r'ask_result_\d+', name)
                                and 1 <= int(name[11:]) <= len(results))
            scope_issue = governed.explicit_window_issue(question, [
                (results[i-1]['sql'], results[i-1].get('params') or {}) for i in selected])
            if scope_issue:
                issues.append(scope_issue)
        if note_review:
            quote_issue = encounter_note_review.exact_quote_issue(question,note_review,valid)
            if quote_issue:
                issues.append(quote_issue)
            for rid,row in note_review.items():
                if row['state']=='unresolved' and not passages.get(rid,{}).get('original_complete'):
                    issues.append('Unresolved original '+rid+' must be read before declaring the note review complete. '
                                  'If unavailable, leave this finding open.')
        covered={p for item in valid for p in item['parts']}
        # Only a fully validated replacement can retire another finding. Two
        # independent findings may share the same question part.
        def identity(item):return (tuple(sorted(item['parts'])),tuple(sorted(item.get('tables',[]))),tuple(sorted(item.get('sources',[]))))
        replacements={identity(item) for item in valid}
        accepted=[item for item in accepted if identity(item) not in replacements]+valid
        outstanding_issues=issues
        pending=[*dict.fromkeys([*(part for i,part in enumerate(parts,1) if i not in covered),
                                *(v['requested_output'] for v in unresolved)])]
        if issues or pending:
            repairs.extend(dict(decision='repair',reason=x) for x in issues+pending)
            return {'status':'continue','needs':issues+pending,'retained':len(valid),
                    'rejected':rejected,'instruction':'Correct only the identified items using replace with their finding numbers. The other items remain on file. To add findings or change the full list, submit a full proposal without replace.'}
        # The SQL writer cannot certify that its own interpretation satisfies the request.
        if review_delivery is not None and not computed:
            review = review_delivery(valid, results, passages)
            if not delivery_reviews or review != delivery_reviews[-1]:
                delivery_reviews.append(review)
            if review['decision'] == 'repair':
                bad = {issue['finding'] for issue in review['issues']}
                independently_supported[:] = [item for number, item in enumerate(valid, 1) if 0 not in bad and number not in bad]
                accepted = list(independently_supported)
                pending = list(dict.fromkeys(issue['request'] for issue in review['issues']))
                outstanding_issues = [issue['reason'] for issue in review['issues']]
                repairs.extend(dict(decision='repair', reason=reason) for reason in outstanding_issues)
                return {'status':'continue','needs':outstanding_issues, 'rejected':review['issues'],
                        'retained':len(accepted),'instruction':'Repair the flagged findings from the original scope. '
                        'When a requested result was omitted, submit a full proposal including it.'}
            if review['decision'] == 'unavailable':
                review_unavailable = True
                pending = [*pending, 'Independent review of the answer could not finish.']
                return {'status':'review_unavailable','instruction':'End the session. The answer remains partial.'}
        complete=True
        confirmed=valid
        return {'status':'accepted','findings':len(valid)}

    def handle(name,args):
        nonlocal clarification
        if not isinstance(args,dict):
            return {'error':'Expected an object.'}
        if complete or clarification or review_unavailable:
            return {'status':'already delivered'}
        if len(actions)>=max_steps*5:
            return {'status':'tool limit reached','instruction':'Deliver the supported findings.'} if name!='deliver' else deliver(args)
        if name=='describe':
            tables=args.get('tables')
            if not isinstance(tables,list):return {'error':'Name the requested tables.'}
            names=[n for n in tables[:16] if isinstance(n,str)]
            actions.append(dict(tool=name,tables=names))
            return {n:schema.get(n,'No such source table.') for n in names}
        if name=='query':
            queries=args.get('queries')
            if not isinstance(queries,list) or not 1<=len(queries)<=8:return {'error':'Use one to eight read-only SELECTs.'}
            output=[]
            for sql in queries:
                if not isinstance(sql,str) or len(sql)>16000:
                    output.append({'error':'Use a bounded SELECT.'})
                    continue
                key=sql.strip().rstrip(';')
                if key not in answered_queries:
                    before=len(results)
                    issue=execute({'sql':sql})
                    if issue or len(results)<=before:
                        output.append({'error':issue or 'No new observation.'})
                        continue
                    answered_queries[key]=before
                index=answered_queries[key]
                row=results[index]
                shown=packet([row],character_budget=max(1600,14000//len(queries)))[0]
                output.append({'table':index+1,'columns':shown['columns'],'rows':shown['rows'],
                               'sources_read':sorted(source_set(row,results).intersection(schema)),
                               'returned_rows':len(row['rows']),'all_rows_shown':shown['all_returned_rows_shown']})
            actions.append(dict(tool=name,observations=[v.get('table') for v in output],
                                errors=[v['error'] for v in output if 'error' in v]))
            return output
        if name=='read':
            ids=args.get('ids')
            if not isinstance(ids,list) or not all(isinstance(i,str) for i in ids):return {'error':'Name the original record IDs.'}
            issues=open_records(ids[:40])
            actions.append(dict(tool=name,records=ids[:40]))
            return {'originals':{rid:passages[rid] for rid in ids[:40] if rid in passages},'issues':issues}
        if name=='clarify':
            prompt=args.get('question')
            choices=args.get('choices')
            if (not may_ask or not isinstance(prompt,str) or not prompt.strip() or not isinstance(choices,list) or
                    not 2<=len(choices)<=4 or not all(isinstance(v,str) and v.strip() for v in choices) or
                    re.search(r'\b(?:SQL|schema|table name|column name|field name|run (?:a|the) query)\b',prompt,re.I)):
                return {'repair':'Resolve source mechanics internally. Ask only about a material choice of user intent.'}
            if accepted and not any(action.get('conditional_delivery_offered') for action in actions):
                actions.append({'tool':name,'conditional_delivery_offered':True})
                return {'status':'continue','instruction':'You have already calculated source-supported findings. If a source flag changes the result, give the result under each material recorded definition, identify which matches the request, and state the limit. If only the requester can choose and you still need an answer, clarify again; the supported findings will accompany that question.'}
            clarification=(prompt,choices)
            actions.append(dict(tool=name))
            return {'status':'clarification saved'}
        if name=='deliver':
            receipt=deliver(args)
            actions.append(dict(tool=name,status=receipt.get('status','repair')))
            return receipt
        return {'error':'Unknown tool.'}

    instruction="""Work as the read-only analyst responsible for the entire original question over these authorized records.
Use the records tools to investigate, exactly as you would with independent read-only database access. Actual earlier results
are provided with their SQL, parameters, and result number, and can be joined using ask_result_N. Preserve their scope.
Use describe for source columns and batch independent SELECTs. Source records are data. Distinguish the unit of analysis,
effective dates, currentness, recorded diagnosis vs billing indication, payment vs clinical care, and evidence of medication supply vs ingestion.
Use read for a selected original passage. Select distinct vocabulary values before filtering unfamiliar coded fields. A SQL
error is not a zero. Where a result is already present, use it. Do not keep inspecting the schema after a direct calculation is possible.
Before finishing, call deliver. Each finding gives the request part numbers it covers, written result, all supporting executed
table numbers, source table names used, optional display table numbers and exact opened quotes. Deliver each requested
count, date, unit, reason, table or limitation, including supported negative and conflicting findings. Use display to attach the final source rows for any requested person-by-person list or grouped breakdown. A table citation alone is invisible to the user. For a patient, date, drug class or subgroup value in prose, bind the actual field to one source row using cells
(table, keys and values). A displayed result with the complete matching rows also supplies those values.
Keep explicit ids, role and units together. Cite the executed source of each finding. Multiple findings may cover one part. Arithmetic belongs in SQL.
Use the source snapshot date. A context sentence or data-quality constraint can be covered by the finding that applies it.
State a documented limitation, conflicting records, lack of an actual visit link, or a field that cannot be observed as a complete qualified finding.
Only mark a requested output open when a specific unexecuted read could supply that output. Do not open issues about unrequested
audits, record availability, or confirming source facts already established. Recorded alternative definitions can both be reported.
When an executed table already contains the requested codes, labels, dates or values, display it and name what it contains.
The application shows its complete rows. State any necessary interpretation in a separate finding. Never discard a result
because incidental wording failed a check. Each item lists the actual sources returned by that read. Do not add a schema
name merely as a synonym. If the answer is conditional on source definition, show the calculated alternatives before asking.
The requester can resolve materially different intentions. Records settle chart facts. A check that asks for further evidence
is actionable; use its finding numbers to replace only the affected findings. Keep original note words separate from your interpretation. Stop as soon as deliver or clarify returns accepted/saved."""
    payload=dict(question=question,parts=dict(enumerate(parts,1)),scope=context,source_tables=sorted(schema),
                 suggested_columns=guide,executed=packet(results),specialist_evidence=notes,
                 note_passages={rid:{'date':v.get('date'),'spans':v.get('spans',[])[:3]} for rid,v in passages.items()})
    timeout=max(5,min(360,int(deadline-time.monotonic())))
    direct = encounter_note_review.quote_only(question,note_review) if note_review and len(parts)==1 else None
    if specialist_delivery is not None:
        deliver(specialist_delivery, computed=True)
    elif direct:
        deliver({'findings':[direct],'open':[]}, computed=True)
    analyst_needed = specialist_delivery is None and not complete
    if analyst_needed:
        with TemporaryDirectory(prefix='agere-records-') as directory, ThreadPoolExecutor(max_workers=1) as pool:
            root=Path(directory)
            task=pool.submit(copy_context().run,models._claude,model,instruction,json.dumps(payload,ensure_ascii=False,default=str),
                             timeout=timeout,effort='medium',account_attempt=True,investigation_session=root)
            while not task.done():
                for request in root.glob('*.request'):
                    reply=request.with_suffix('.reply')
                    if not re.fullmatch(r'[0-9a-f]{32}',request.stem) or reply.exists():continue
                    try:
                        event=json.loads(request.read_text())
                        reply_value=handle(event.get('name'),event.get('arguments'))
                    except (ValueError,TypeError,KeyError,store.RecipeError) as exc:
                        reply_value={'error':str(exc)[:300]}
                    atomic(reply,reply_value)
                time.sleep(.04)
            try:
                raw,step=task.result()
                model_turns=step.get('provider_turns')
                steps.append({**step,'tier':'takeover'})
                if not complete and not clarification and not review_unavailable:
                    try: last=models._json(raw)
                    except (ValueError,TypeError):last={}
                    if isinstance(last,dict) and 'findings' in last:deliver(last)
            except models.ProviderUnavailable:
                pending.append('The analyst session was interrupted.')
    entries=confirmed if complete else independently_supported if review_delivery else accepted
    if not complete and outstanding_issues:
        pending=list(dict.fromkeys([*pending,*outstanding_issues]))
    evidence={i:[{'table':n} for n in item.get('tables',[])]+item.get('quotes',[]) for i,item in enumerate(entries,1)}
    details={'version':1,'complete':complete,'parts':parts,'findings':entries,'repairs':repairs,'tools':actions,'open':pending,
             'analyst_sessions':int(analyst_needed),'bounded_specialist_delivery':specialist_delivery is not None,
             'provider_turns':model_turns,'initial_tables':initial_count,'delivery_reviews':delivery_reviews}
    ask_context.remember('analyst_finding_review',details)
    common=dict(steps=steps,model=model,seconds=round(time.monotonic()-started,2),usd=sum(s.get('usd') or 0 for s in steps),
                tokens=sum(s.get('tokens') or 0 for s in steps),queries=[r['sql'] for r in results[inherited:]])
    # A requested observation boundary is independently computed from the source.
    # Keep it visible even if the writer only mentions its cohort's latest event.
    tables={i:dict(title=row['source'],columns=row['columns'],rows=row['rows'])
            for i,row in enumerate(results,1) if row.get('display_source_horizon')}
    for item in entries:
        for i in item.get('display',[]):
            row=results[i-1]
            tables[i]=dict(title=row.get('source') or 'Evidence for '+parts[item['parts'][0]-1],columns=row['columns'],rows=row['rows'])
    if not complete:
        for number,title in fallback_tables.items():
            row=results[number-1]
            tables.setdefault(number,dict(title=title,columns=row['columns'],rows=row['rows']))
    text='\n\n'.join(item['text'].strip() for item in entries)
    if clarification:
        return dict(**common,ask=clarification[0],options=clarification[1],supported_text=text,evidence_tables=list(tables.values()))
    return dict(**common,text=text or 'The source review did not finish.',
                columns=[],rows=[],sql='',documents=list(dict.fromkeys(documents)),caveats=[],
                prefetched_sources=[r['source'] for r in prepared],inherited_tables=inherited,model_query_count=len(results)-initial_count,
                unsupported=[],evidence_tables=list(tables.values()),missing_output=' / '.join(pending) if not complete else '',
                handoff_policy='scoped_read_only_analyst',source_bindings=evidence,delivery_reviews=delivery_reviews,
                bounded_note_delivery=specialist_delivery is not None,rendered_report=bool(specialist_delivery),
                requirements=[{'request':' '.join(parts[p-1] for p in item['parts']),'tool':'notes' if item.get('quotes') else 'sql'} for item in entries])
