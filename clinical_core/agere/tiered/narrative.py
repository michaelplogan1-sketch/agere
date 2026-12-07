"""Render computed results without a second interpretation of the table."""
import re
from decimal import Decimal, ROUND_HALF_UP


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _show(v):
    if isinstance(v, int): return f'{v:,}'
    if isinstance(v, float): return f'{v:,.4f}'.rstrip('0').rstrip('.')
    return str(v)


def by_code(columns, rows, read=None, statement=None, *, reconciled_total=None):
    """Summarize actual cells. Sum across rows only when the recipe reconciles that exact column."""
    if read and read.get('group'):
        if not rows: return 'No represented groups in the selected documents.'
        unit = read['group']['unit']
        prefix = 'Highest count' if read['group'].get('rank') == 'highest' else 'Counts by ' + columns[0].replace('_',' ')
        detail = ', '.join(f'{group if group is not None else "Unrecorded group"} ({count} {unit})' for group,count in rows[:8])
        return f'{prefix}: {detail}.' + (' See the table for all groups.' if len(rows)>8 else '')
    if read and read.get('mode') == 'count' and len(rows) == 1:
        n, yes, no, open_ = rows[0][:4]
        patients = dict(zip(columns, rows[0])).get('patients_stating')   # read.py adds it when the plan selects patient_id
        return (f'{_show(yes)} of the {_show(n)} documents read state it' + (f', for {_show(patients)} patients' if patients is not None else '')
                + (f' ({_show(open_)} could not be decided)' if open_ else '') + (f': "{statement}"' if statement else '.'))
    if read and read.get('mode') == 'extract':
        counts = {}
        for r in rows: counts[r[-1]] = counts.get(r[-1], 0) + 1
        top = sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0])))[:6]
        return f'{_show(len(rows))} documents give the value: ' + '; '.join(f'{v} ({_show(n)})' for v, n in top) + ('; and others.' if len(counts) > 6 else '.')
    if len(rows) == 1:
        return '; '.join(f"{c.replace('_', ' ')}: {_show(v)}" for c, v in zip(columns, rows[0])) + '.'
    parts = [f'{_show(len(rows))} rows.']
    if rows and reconciled_total in columns:
        index = columns.index(reconciled_total)
        values = [row[index] for row in rows]
        if all(_num(v) for v in values):
            parts.append(f'Total {reconciled_total.replace("_", " ")}: {_show(sum(values))}.')
    if len(columns) == 2 and rows and all(isinstance(row[0], str) and _num(row[1]) for row in rows):
        high = max(row[1] for row in rows)
        labels = [row[0] for row in rows if row[1] == high]
        label = f' ({labels[0]})' if len(labels) == 1 else ''
        parts.append(f'Highest {columns[1].replace("_", " ")}: {_show(high)}{label}.')
    return ' '.join(parts)


def _numbers(text):
    # A FHIR instant and its human-readable UTC clock carry the same hour.
    # Keep digits embedded in arbitrary record identifiers excluded.
    text = re.sub(r'(?<!\w)(\d{4}-\d{2}-\d{2})T(?=(?:[01]\d|2[0-3]):[0-5]\d)', r'\1 ', str(text))
    return {t.replace(',', '').rstrip('.') for t in re.findall(r'(?<![\w.])\d[\d,]*(?:\.\d+)?', text)}


ISO_DAY = re.compile(r'(?<!\d)(?:19|20)\d{2}-\d{2}-\d{2}(?!\d)')
ISO_MONTH = re.compile(r'(?<!\d)(?:19|20)\d{2}-(?:0[1-9]|1[0-2])(?![\d-])')


def observed_dates(text):
    """Retain whole calendar dates. Accept slash dates only if their ordering is unambiguous."""
    from datetime import date

    evidence = str(text)
    dates = set(ISO_DAY.findall(evidence))
    for a,b,year in re.findall(r'(?<![\d/])(\d{1,2})/(\d{1,2})/((?:19|20)\d{2})(?![\d/])',evidence):
        a,b=int(a),int(b)
        if a<=12 and b<=12 and a!=b:
            continue
        month,day = (b,a) if a>12 else (a,b)
        try:
            dates.add(date(int(year),month,day).isoformat())
        except ValueError:
            continue
    return dates


def query_boundary_dates(result):
    """Dates from calendar comparisons in the executed result's reachable SQL."""
    from datetime import date
    from sqlglot import exp
    from sqlglot.errors import OptimizeError
    from sqlglot.optimizer.eliminate_ctes import eliminate_ctes
    from . import governed

    sql = result.get('sql')
    if not sql:
        return set()
    tree = governed._sql_tree(sql)
    if not isinstance(tree, exp.Query):
        return set()
    try:
        tree = eliminate_ctes(tree)
    except OptimizeError:
        return set()
    params = result.get('params') or {}
    found = set()
    def add(column, value):
        if isinstance(column, exp.Date):
            column = column.this
        if not isinstance(column, exp.Column) or not re.search(
                r'(?:^|_)(?:date|day|month|time|timestamp|from|through|start|end)$', column.name, re.I):
            return
        if isinstance(value, exp.Placeholder):
            day = params.get(value.name)
        elif isinstance(value, exp.Literal) and value.is_string:
            day = value.this
        else:
            return
        if isinstance(day,str) and ISO_MONTH.fullmatch(day):
            found.add(day)
        elif isinstance(day,str) and ISO_DAY.fullmatch(day):
            try:
                found.add(date.fromisoformat(day).isoformat())
            except ValueError:
                pass
    for predicate in tree.find_all(exp.Between, exp.EQ, exp.LT, exp.LTE, exp.GT, exp.GTE):
        if not predicate.find_ancestor(exp.Where, exp.Join, exp.Having, exp.Case, exp.If):
            continue
        if isinstance(predicate, exp.Between):
            add(predicate.this,predicate.args['low'])
            add(predicate.this,predicate.args['high'])
        else:
            add(predicate.this,predicate.expression)
            add(predicate.expression,predicate.this)
    return found


def unsupported_dates(written, observed, results):
    """Check calendar dates as whole values, separately from counts in the prose."""
    missing = set(ISO_DAY.findall(written)) | set(ISO_MONTH.findall(written))
    def accept(periods):
        missing.difference_update(periods)
        missing.difference_update(day[:7] for day in periods if len(day) == 10)
    for evidence in observed:
        accept(observed_dates(evidence) | set(ISO_MONTH.findall(str(evidence))))
    for result in results:
        if not missing:
            break
        accept(query_boundary_dates(result))
    return sorted(missing)


def finding_numbers(text):
    """Ignore contiguous numbered headings while retaining every numeric finding in their text."""
    heading = r'(?:^|(?<=[.!?\n]))\s*(\d{1,2})[.)]\s+(?=[A-Za-z][^\d.!?:\n]{0,90}:)'
    # ICD edition labels identify a terminology; a separate numeral in the same
    # sentence can still be an unsupported patient count.
    text = re.sub(r'\bICD[- ]?(?:9|10|11)(?:-CM|-PCS)?\b', 'ICD', text, flags=re.I)
    markers = list(re.finditer(heading,text))
    groups=[]
    for marker in markers:
        number=int(marker[1])
        if number==1:
            groups.append([marker])
        elif groups and number==len(groups[-1])+1:
            groups[-1].append(marker)
    for marker in reversed([match for group in groups if len(group)>1 for match in group]):
        text=text[:marker.start(1)]+text[marker.end(1):]
    return _numbers(text)


def row_shares(columns, rows):
    """Percentage of an explicitly named total in the same aggregate row and unit."""
    totals = {}
    for index, name in enumerate(columns):
        match = re.fullmatch(r'(?:(?:eligible|full|total)_)?(claims|patients|stays|visits|paid_dollars|paid_cents)', name)
        if match:
            totals.setdefault(match[1], []).append(index)
    shares = []
    for index, name in enumerate(columns):
        for unit, denominator in totals.items():
            if len(denominator) != 1 or not name.endswith('_' + unit) or index == denominator[0]:
                continue
            numbers = []
            for row in rows:
                n, d = row[index], row[denominator[0]]
                if _num(n) and _num(d) and d > 0 and 0 <= n <= d:
                    ratio = Decimal(str(n))*100/Decimal(str(d))
                    numbers.append(str(ratio.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)))
                else:
                    numbers.append(None)
            if any(x is not None for x in numbers):
                shares.append({'numerator':name, 'denominator':columns[denominator[0]], 'percent_by_row':numbers})
    return shares


def presented_shares(question, written, results):
    """Expose calculated percentages for the grouped figures actually cited in the answer."""
    if not re.search(r'\b(?:percent\w*|share|proportion)',question,re.I):
        return []
    shown = {Decimal(s) for s in _numbers(written) if re.fullmatch(r'\d+(?:\.\d+)?',s)}
    tables = []
    for result in reversed(results):
        columns, rows = result['columns'], result['rows']
        if not 2 <= len(rows) <= 48:
            continue
        groups = [i for i,col in enumerate(columns) if col in ('month','service_month','year','category','age_group','practice','period')]
        if not groups or not all(str(row[i]).lower() in written.lower() for i in groups for row in rows):
            continue
        for measure in row_shares(columns,rows):
            num, denom = [columns.index(measure[key]) for key in ('numerator','denominator')]
            if not all(_num(row[i]) and Decimal(str(row[i])) in shown for row in rows for i in (num,denom)):
                continue
            table = {'title':'Calculated share of '+columns[denom].replace('_',' '),
                     'columns':[columns[i] for i in groups]+[columns[num],columns[denom],'percent_rounded_to_one_decimal'],
                     'rows':[[row[i] for i in groups]+[row[num],row[denom],pct] for row,pct in zip(rows,measure['percent_by_row'])]}
            if table not in tables and any(pct is not None for pct in measure['percent_by_row']):
                tables.append(table)
    return tables


def presented_interval_gap(question, written, db, cohort):
    """Compute the difference between cited appointment lead times on the selected chart."""
    text=question.casefold()
    if not (cohort and len(cohort)==1 and 'appoint' in text and re.search(r'lead time|in advance',text)
            and re.search(r'\bgap\b|\bdifference\b',text)):
        return None
    ids=list(dict.fromkeys(re.findall(r'\b[\w]+-APPT-[\w-]+\b',written,re.I)))
    if not 2<=len(ids)<=10:
        return None
    from . import store
    params={'person':cohort[0], **{f'id{i}':rid for i,rid in enumerate(ids)}}
    sql="""SELECT appointment_id,booked_date,scheduled_date,final_status,kept,
           CAST(julianday(scheduled_date)-julianday(booked_date) AS INTEGER) AS lead_days
           FROM appointment WHERE patient_id=:person AND booked_date IS NOT NULL AND scheduled_date IS NOT NULL
           AND appointment_id IN ("""+','.join(f':id{i}' for i in range(len(ids)))+')'
    try:
        cols,rows=store.run(sql,params,db)
    except store.RecipeError:
        return None
    if len(rows)!=len(ids) or any(row[-1] is None for row in rows):
        return None
    if len(rows)>2:
        if not re.search(r'furthest|farthest|longest|maximum',text) or not ('kept' in text and re.search(r'no[- ]show',text)):
            return None
        ordered=sorted(rows,key=lambda row:(-row[-1],row[0]))
        pairs=[next((row for row in ordered if row[4]==1),None),
               next((row for row in ordered if row[3]=='no_show'),None)]
        if not all(pairs):
            return None
        rows=pairs
    rows=sorted(rows,key=lambda row:(row[-1],row[0]))
    diff=rows[1][-1]-rows[0][-1]
    return (f'The difference in lead time between {rows[0][0]} ({rows[0][-1]} days) and {rows[1][0]} '
            f'({rows[1][-1]} days) is {diff} calendar days.',
            {'title':'Lead-time comparison for the cited appointments','columns':cols,'rows':rows})
