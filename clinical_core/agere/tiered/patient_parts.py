"""Keep each requested patient finding with its evidence throughout the answer."""
import re


def clauses(question):
    # Periods split prose only before a new question, preserving abbreviations in the request.
    pieces = re.split(r'(?<=[?!])\s+|(?<=\.)\s+(?=(?:what|when|which|who|why|how|did|do|does|is|are|was|were|can|please|I understand)\b)|;\s*|,?\s+(?:and|also)\s+(?=(?:how|what|when|which|who|why|did|do|does|was|were|can|is|are)\b)|,\s+(?=(?:did|does|how|what|which|were)\b)', question, flags=re.I)
    return [s.strip(' ,') for s in pieces if s.strip(' ,') and re.search(r'\w', s)]


def checklist(question):
    parts = clauses(question)
    return [{'id':i,'request':p} for i,p in enumerate(parts,1)] if len(parts)>1 else []


INSTRUCTIONS = """When requested_parts is present, retain the whole original question and give parts for EVERY numbered item.
Each item is {"id":1,"finding":"patient-facing conclusion for this part","evidence":[1],"status":"supported"}.
Use actual successful read IDs (or original record IDs on a complete-chart packet). An important negative needs a scoped read or a complete source.
Use status chart_unknown and describe the source limit for a fact the chart cannot establish. Use open for unfinished investigation.
A qualifier or statement of preference can share evidence with the request it modifies.
A chart naming a drug in an assessment does not establish causation. Distinguish self-report from label directions, what was ordered from dispensing,
and time-window associations from explicit source links. Include complete patient-facing dates or show the backing table.
Use the chart evidence already collected. Read only unresolved parts. A genuine ambiguity of intent may use the clarification format."""


def checked(question, result, valid_refs):
    """Return only part text with a valid reference, or identify exactly what remains open."""
    wanted = checklist(question)
    if not wanted:
        return result
    items = result.get('parts')
    indexed = {}
    duplicate = set()
    for item in items if isinstance(items,list) else []:
        if isinstance(item,dict) and type(item.get('id')) is int:
            idx = item['id']
            if idx in indexed:duplicate.add(idx)
            indexed[idx] = item
    facts, refs, missing = [], [], []
    for request in wanted:
        item = indexed.get(request['id'],{})
        ids = item.get('evidence')
        good = (request['id'] not in duplicate and item.get('status') in ('supported','chart_unknown') and
                isinstance(item.get('finding'),str) and item['finding'].strip() and
                isinstance(ids,list) and ids and all(type(v) in (int,str) and v in valid_refs for v in ids))
        if good:
            facts.append(item['finding'].strip())
            refs.extend(ids)
        else:
            missing.append(request['request'])
    if not facts:
        return None
    text='\n\n'.join(dict.fromkeys(facts))
    if missing:
        text+='\n\nStill open: '+' '.join(missing)
    return {**result,'answer':text,'evidence':list(dict.fromkeys(refs)),
            'display':[v for v in result.get('display',[]) if v in refs] if isinstance(result.get('display'),list) else [],
            'status':'partial' if missing else 'answered','missing':missing}
