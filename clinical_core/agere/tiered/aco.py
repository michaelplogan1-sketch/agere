"""The ACO job's governed tables: CMS-HCC risk scores and contract terms, readable by SQL like any semantic-layer table.

  risk_score    one row per patient and diagnosis (collection) year for members with a Medicare or dual member month that
                year: V28 and V24 raw scores, the payment-year risk score, the demographic-only score, the count of V28
                payment HCCs and the segment used. Computed by the CMS-HCC engine (clinical/risk_adjustment.py, public CMS
                model tables listed in config/agere/risk_adjustment/manifest.json), not by a model.
  patient_hcc   one row per patient, year and V28 payment HCC, with its label and the ICD-10 codes behind it.
  aco_contract  one row per contract and performance year from config/agere/contracts/*.json (schema agere-aco-contract/1):
                payer, benchmark PMPM in dollars, minimum savings rate, sharing rate, whether the quality standard is met,
                and whether the terms are authored for a demonstration.

The two risk tables are computed once per warehouse version and kept in a cache file beside the saved recipes; a new
warehouse version gets a new file. They are built from the semantic layer itself, so on a mapped warehouse they are not
available (the engine reads this layer's tables directly) and recipes that read them do not apply there.

    python -m clinical_core.agere.tiered.aco build     # (re)build the risk-score cache for the current warehouse
"""
import json
import fcntl
from contextlib import closing
import re
import sqlite3
import sys
from pathlib import Path

from . import store

CACHE = Path('artifacts/agere-tiered-core/governed')
CONTRACTS = Path('config/agere/contracts')
YEARS = (2026, 2027, 2028, 2029, 2030)
PAYMENT_YEAR = 2026   # the latest payment-year parameters in config/agere/risk_adjustment/payment_parameters.json


def _version():
    """The warehouse's own version, read from its meta table directly (a store connection would install this module again)."""
    raw = sqlite3.connect(Path(store.path()).resolve().as_uri() + '?mode=ro', uri=True)
    try:
        rows = dict(raw.execute("SELECT key, value FROM meta WHERE key IN ('version', 'source_digest')"))
    finally:
        raw.close()
    return f"{rows.get('version')}:{str(rows.get('source_digest'))[:16]}"


def cache_path():
    safe = re.sub(r'[^A-Za-z0-9._-]+', '_', _version())
    return CACHE / f'risk-{safe}.sqlite3'


def build(path=None, *, reuse=False):
    """Publish one completed SQLite file, coordinating every process using this cache."""
    from ..clinical import risk_adjustment as ra
    out = Path(path or cache_path())
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if reuse and out.is_file():
            return out
        tmp = out.with_suffix('.building')
        tmp.unlink(missing_ok=True)
        try:
            with closing(sqlite3.connect(Path(store.path()).resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(tmp)) as db:
                db.execute('CREATE TABLE risk_score(patient_id TEXT, year TEXT, payment_year INTEGER, segment TEXT, v28_raw REAL, v24_raw REAL, '
                           'payment_raf REAL, demographic_raf REAL, hcc_count INTEGER, PRIMARY KEY (patient_id, year))')
                db.execute('CREATE TABLE patient_hcc(patient_id TEXT, year TEXT, hcc INTEGER, label TEXT, codes TEXT, PRIMARY KEY (patient_id, year, hcc))')
                for year in YEARS:
                    months = src.execute("SELECT patient_id, MAX(line_of_business = 'dual') FROM member_month WHERE substr(month, 1, 4) = ? "
                                         "AND line_of_business IN ('medicare', 'dual') GROUP BY patient_id", (str(year),)).fetchall()
                    for segment, ids in (('community_non_dual', [p for p, d in months if not d]), ('community_full_dual', [p for p, d in months if d])):
                        if not ids: continue
                        report = ra.execute(store.path(), ids, {'year': year, 'coverage': 'all', 'segment': segment, 'payment_year': PAYMENT_YEAR, 'top': 500})
                        for p in report.get('patients', []):
                            db.execute('INSERT OR REPLACE INTO risk_score VALUES (?,?,?,?,?,?,?,?,?)',
                                       (p['patient_id'], str(year), PAYMENT_YEAR, p.get('segment'), p['raw'].get('V28'), p['raw'].get('V24'),
                                        p.get('payment_raf'), p.get('demographic_payment_raf'), len(p['hccs'].get('V28', []))))
                            for h in p['hccs'].get('V28', []):
                                db.execute('INSERT OR REPLACE INTO patient_hcc VALUES (?,?,?,?,?)',
                                           (p['patient_id'], str(year), h['hcc'], h['label'], ','.join(h['codes'])))
                db.execute("CREATE TABLE built(key TEXT, value TEXT)")
                db.executemany('INSERT INTO built VALUES (?, ?)', [('schema_version', _version()), ('payment_year', str(PAYMENT_YEAR)),
                                                                   ('engine', 'clinical_core/agere/clinical/risk_adjustment.py')])
                db.commit()
            tmp.replace(out)
        finally:
            tmp.unlink(missing_ok=True)
    return out


def contracts():
    """-> rows (contract_id, payer_id, year, benchmark_pmpm_dollars, minimum_savings_rate, sharing_rate, quality_standard_met, authored_synthetic)."""
    rows = []
    for f in sorted(CONTRACTS.glob('*.json')):
        try:
            c = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if c.get('schema') != 'agere-aco-contract/1': continue
        for year, t in sorted((c.get('years') or {}).items()):
            rows.append((c['id'], c['payer_id'], str(year), float(t['benchmark_pmpm_dollars']), float(t['minimum_savings_rate']),
                         float(t['sharing_rate']), int(bool(t.get('quality_standard_met'))), int(bool(c.get('authored_synthetic')))))
    return rows




import threading
_BUILD = threading.RLock()


def install(db, cohort=None):
    """Create the governed ACO views on one connection (before it is made read-only). Called by store.connect."""
    db.execute('CREATE TEMP TABLE aco_contract(contract_id TEXT, payer_id TEXT, year TEXT, benchmark_pmpm_dollars REAL, '
               'minimum_savings_rate REAL, sharing_rate REAL, quality_standard_met INTEGER, authored_synthetic INTEGER)')
    db.executemany('INSERT INTO aco_contract VALUES (?,?,?,?,?,?,?,?)', contracts())
    if store.mapping() or store.foreign(): return   # the risk engine reads this semantic layer's own tables
    # A patient-authorized chart can expose the semantic tables for observations
    # without having the warehouse membership source used to build these scores.
    if not db.execute("SELECT 1 FROM main.sqlite_master WHERE name='member_month' AND type IN ('table','view')").fetchone():
        return
    path = cache_path()
    key = str(path)
    _ready = store.scoped('aco_ready')
    if key not in _ready:
        with _BUILD:
            if key not in _ready:
                try:
                    if not path.is_file():
                        build(path, reuse=True)
                    _ready[key] = path.is_file()
                except (sqlite3.Error, KeyError, ValueError):
                    _ready[key] = False
    if not _ready[key]: return
    db.execute(f"ATTACH DATABASE '{path.resolve().as_uri()}?mode=ro' AS gov")
    inside = ' WHERE patient_id IN (SELECT patient_id FROM cohort)' if cohort is not None else ''
    db.execute('CREATE TEMP VIEW risk_score AS SELECT * FROM gov.risk_score' + inside)
    db.execute('CREATE TEMP VIEW patient_hcc AS SELECT * FROM gov.patient_hcc' + inside)


if __name__ == '__main__':
    if sys.argv[1:2] == ['build']:
        print(build())
    else:
        print(__doc__)
MEMBER_PERIOD_SQL = """SELECT DISTINCT patient_id, payer_id AS attribution_payer_id,
    substr(month,1,7) AS attribution_month FROM member_month
    WHERE patient_id IS NOT NULL AND payer_id IS NOT NULL AND month IS NOT NULL"""
ATTRIBUTION_VIEWS = {'ask_member_period':MEMBER_PERIOD_SQL}
ATTRIBUTED_EVENTS = (
    ('ask_member_medical_claim','payer_claim','service_from',True),
    ('ask_member_pharmacy_claim','payer_pharmacy_claim','fill_date',True),
    ('ask_member_dispensing','fill','fill_date',False),
    ('ask_member_visit','visit','event_date',False),
    ('ask_member_measurement','measurement','event_date',False),
    ('ask_member_started_visit_group','visit_group','start_date',False),
    ('ask_member_discharged_stay','visit_group','end_date',False),
)
for _name, _source, _clock, _same_payer in ATTRIBUTED_EVENTS:
    _filters = " AND e.payer_id=m.attribution_payer_id" if _same_payer else ""
    if _name == 'ask_member_discharged_stay':
        _filters += " AND e.has_inpatient=1 AND e.discharge_known=1"
    ATTRIBUTION_VIEWS[_name] = (
        f'SELECT e.*, m.attribution_payer_id, m.attribution_month FROM "{_source}" e '
        f'JOIN ask_member_period m ON m.patient_id=e.patient_id AND m.attribution_month=substr(e.{_clock},1,7)' + _filters
    )


# Only received identifiers, clocks and source names cross into SQL. Original
# narrative and free-text interpretation still use the scoped document reader.
ATTRIBUTION_VIEWS['ask_member_source_record'] = """SELECT e.record_id,e.patient_id,e.event_date,e.stream,
    m.attribution_payer_id,m.attribution_month FROM "record" e JOIN ask_member_period m ON m.patient_id=e.patient_id
    AND m.attribution_month=substr(e.event_date,1,7)"""


CLAIM_LINEAGE_SQL = """SELECT n.patient_id,n.payer_id,n.payer_claim_id AS replacement_id,
 n.service_from,n.claim_type,n.final_status,n.version_status,n.counts_in_metrics,
 n.original_payer_claim_id AS declared_predecessor_id,o.payer_claim_id AS found_predecessor_id,
 o.claim_type AS predecessor_type,o.version_status AS predecessor_status,
 o.superseded_by_payer_claim_id AS recorded_reverse_id,
 n.paid_cents AS replacement_paid_cents,o.paid_cents AS predecessor_paid_cents,
 n.paid_cents-o.paid_cents AS paid_change_cents
 FROM payer_claim n LEFT JOIN payer_claim o
 ON o.patient_id=n.patient_id AND o.payer_id=n.payer_id AND o.payer_claim_id=n.original_payer_claim_id
 WHERE nullif(trim(n.original_payer_claim_id),'') IS NOT NULL"""


def install_attribution(db, present):
    if 'payer_claim' in present:
        fields = {r[1] for r in db.execute('PRAGMA table_info(payer_claim)')}
        required = set(re.findall(r'\b[no]\.(\w+)', CLAIM_LINEAGE_SQL))
        if required <= fields:
            db.execute('CREATE TEMP VIEW ask_claim_predecessor AS ' + CLAIM_LINEAGE_SQL)
    if 'member_month' not in present:
        return
    for name, sql in ATTRIBUTION_VIEWS.items():
        if name=='ask_member_started_visit_group' and 'start_date' not in {c[1] for c in db.execute('PRAGMA table_info(visit_group)')}:
            continue
        if name=='ask_member_source_record' and not {'record_id','patient_id','event_date','stream'} <= {
                col[1] for col in db.execute('PRAGMA table_info(record)')}:
            continue
        if name == 'ask_member_period' or any(f'FROM "{t}" e' in sql for t in present):
            db.execute(f'CREATE TEMP VIEW "{name}" AS '+sql)


def requested_event_membership(question, db):
    """Bind explicitly requested effective-dated event attribution to an available source."""
    import re
    text=question.casefold()
    if not re.search(r'\battribut\w*|\bmember[- ]months?\b',text):
        return None
    if re.search(r'(?:without (?:requiring|restricting)|regardless of|do not (?:require|restrict)).{0,32}attribut',text):
        return None
    if not re.search(r'\bclaim|\bfill|\bdispens|\bvisit|\bstay|\bencounter|\bdischarge|\bspecimen|\blab|\bmeasurement|\bresult',text):
        return None
    if not re.search(r'\bhow many|\bcount|\btotal|\bcompare|\bpercent|\bproportion|\breconcile|\bsum\b|\brate\b',text):
        return None
    from . import scoped_analytics
    period=scoped_analytics.calendar_period(question)
    named_month=period and period[0][:7]==period[1][:7] and re.search(r'\b(?:people|patients|members) attributed to\b',text)
    if not named_month and not re.search(r'\b(?:service|discharge|fill|member|patient)[- ]months?\b|\b(?:attributed|same|each) (?:calendar )?months?\b',text):
        return None
    views={r[0] for r in db.execute("SELECT name FROM sqlite_temp_master WHERE name LIKE 'ask_member_%'")}
    if 'ask_member_period' not in views:
        return None
    return {'views':sorted(views),'named_payers':observed_payers(question,db),'grain':'patient and effective event month'}


def observed_payers(question, db):
    """Resolve names against recorded attribution, independently of risk contracts or event types."""
    text=question.casefold()
    values=db.execute('SELECT DISTINCT payer_id FROM member_month WHERE payer_id IS NOT NULL')
    return [payer for (payer,) in values if str(payer).casefold() in text or
            (len(str(payer).split('-')[-1])>=3 and re.search(r'\b'+re.escape(str(payer).split('-')[-1].casefold())+r'\b',text))]



# Native event clocks supported by the warehouse; attribution follows the event,
# including dispensing paid by a different payer from the attribution contract.
EVENT_CLOCKS = {
    'ask_member_source_record': 'event_date',
    'fill': 'fill_date', 'payer_pharmacy_claim': 'fill_date', 'pharmacy_claim_event': 'fill_date',
    'payer_claim': 'service_from', 'visit': 'event_date', 'visit_group': 'end_date',
    'inpatient_transition': 'discharge_date', 'encounter': 'event_date', 'wellness_visit': 'event_date',
    **{name:clock for name, _, clock, _ in ATTRIBUTED_EVENTS},
}


def _joined_membership(sql):
    """Check person and event month on the same relation pair in the contributing query."""
    from sqlglot import exp
    from sqlglot.errors import OptimizeError
    from sqlglot.optimizer.scope import Scope, build_scope
    from . import governed

    tree = governed._sql_tree(sql)
    if tree is None or any(node.args.get('recursive') for node in tree.find_all(exp.With)):
        return False
    scope = build_scope(tree)
    member_tables = {'member_month', 'ask_member_period'}
    governed_events = ATTRIBUTION_VIEWS.keys() - {'ask_member_period'}

    def role(source):
        if isinstance(source, exp.Table):
            name = source.name.casefold()
            if name in member_tables:
                return 'member'
            if name in EVENT_CLOCKS:
                return 'event'
        if isinstance(source, Scope) and len(source.selected_sources) == 1:
            return role(next(iter(source.selected_sources.values()))[1])
        return None

    def column_kind(source, name):
        """Trace a projected CTE/subquery column instead of trusting its alias."""
        if isinstance(source, exp.Table):
            table = source.name.casefold()
            if name == 'patient_id':
                return 'person'
            if ((table in member_tables and name in ('month', 'attribution_month'))
                    or (table in governed_events and name == 'attribution_month')):
                return 'month'
            if EVENT_CLOCKS.get(table) == name:
                return 'day'
        elif isinstance(source, Scope) and len(source.selected_sources) == 1:
            origin = next(iter(source.selected_sources.values()))[1]
            for field in source.expression.selects:
                if field.alias_or_name.casefold() == name:
                    return key_kind(origin, field.unalias())
                if field.is_star:
                    return column_kind(origin, name)
        return None

    def key_kind(source, expr):
        if isinstance(expr, exp.Column):
            return column_kind(source, expr.name.casefold())
        if isinstance(expr, (exp.Cast, exp.Paren)):
            return key_kind(source, expr.this)
        if (isinstance(expr, exp.Substring) and str(expr.args.get('start')) == '1'
                and str(expr.args.get('length')) == '7' and key_kind(source, expr.this) in ('day', 'month')):
            return 'month'
        if isinstance(expr, exp.TimeToStr) and getattr(expr.args.get('format'), 'this', '') == '%Y-%m':
            value = expr.this
            if isinstance(value, exp.TsOrDsToTimestamp):
                value = value.this
            if key_kind(source, value) in ('day', 'month'):
                return 'month'
        return None

    def governed_slice(source):
        """Recognize SELECT patient_id FROM one scoped relation at one payer-month."""
        if not isinstance(source,Scope) or len(source.selected_sources)!=1:
            return None
        table=next(iter(source.selected_sources.values()))[1]
        if not isinstance(table,exp.Table) or table.name.casefold() not in ATTRIBUTION_VIEWS:
            return None
        query=source.expression
        if not isinstance(query,exp.Select) or not query.args.get('where'):
            return None
        if not any(isinstance(field,exp.Column) and field.name.casefold()=='patient_id'
                   for field in query.selects):
            return None
        interval={}
        predicate=query.args['where'].this
        for term in predicate.flatten() if isinstance(predicate,exp.And) else [predicate]:
            if isinstance(term,exp.EQ):
                for field,value in ((term.left,term.right),(term.right,term.left)):
                    if (isinstance(field,exp.Column) and field.name in ('attribution_payer_id','attribution_month')
                            and isinstance(value,(exp.Literal,exp.Placeholder))):
                        interval[field.name]=value.sql()
        if len(interval)==2:
            return table.name.casefold(),interval
        return None

    def governed_intersection(query,sources):
        if not isinstance(query,exp.Select) or not query.args.get('joins') or query.find(exp.Subquery):
            return False
        origin=query.args.get('from_')
        if not origin or not isinstance(origin.this,exp.Table):
            return False
        root=origin.this.alias_or_name.casefold()
        base=governed_slice(sources.get(root))
        if not base or base[0]!='ask_member_period':
            return False
        for join in query.args['joins']:
            alias=join.this.alias_or_name.casefold()
            scope=governed_slice(sources.get(alias))
            if not scope or scope[0] not in governed_events or scope[1]!=base[1]:
                return False
            on=join.args.get('on')
            if (not isinstance(on,exp.EQ) or not all(isinstance(k,exp.Column) and k.name.casefold()=='patient_id'
                        for k in (on.left,on.right)) or {on.left.table.casefold(),on.right.table.casefold()}!={root,alias}):
                return False
        return True

    def grouped_month(source, column):
        """Trace a month used as both group key and output of a count subquery."""
        if not isinstance(source, Scope) or not isinstance(source.expression, exp.Select):
            return False
        query = source.expression
        group = query.args.get('group')
        if not group or len(group.expressions) != 1:
            return False
        fields = [f.unalias() for f in query.selects if f.alias_or_name.casefold() == column.name.casefold()]
        if len(fields) != 1 or fields[0] != group.expressions[0] or not isinstance(fields[0], exp.Column):
            return False
        if not all(f.unalias() == fields[0] or isinstance(f.unalias(), exp.Count) for f in query.selects):
            return False
        sources = source.selected_sources
        alias = fields[0].table
        if not alias and len(sources) == 1:
            alias = next(iter(sources))
        origin = sources.get(alias)
        return bool(origin and key_kind(origin[1], fields[0]) == 'month')

    def governed_rollup_origin(scope):
        """Trace a unary projection chain back to a payer-filtered registered relation."""
        while isinstance(scope, Scope) and isinstance(scope.expression, exp.Select) and len(scope.selected_sources)==1:
            alias,(_,child)=next(iter(scope.selected_sources.items()))
            if scope.expression.find(exp.Subquery) or scope.expression.args.get('joins'):
                return None
            if isinstance(child,exp.Table):
                if child.name.casefold() not in ATTRIBUTION_VIEWS:
                    return None
                where=scope.expression.args.get('where')
                terms=where.this.flatten() if where and isinstance(where.this,exp.And) else [where.this] if where else []
                payers=set()
                for term in terms:
                    if isinstance(term,exp.EQ):
                        for col,value in ((term.left,term.right),(term.right,term.left)):
                            if (isinstance(col,exp.Column) and col.name.casefold()=='attribution_payer_id'
                                    and (not col.table or col.table.casefold()==alias.casefold())
                                    and isinstance(value,exp.Literal) and value.is_string):
                                payers.add(value.this)
                return (child.name.casefold(),payers.pop()) if len(payers)==1 else None
            scope=child
        return None

    def monthly_rollup(query, sources):
        """A roster count and a separately proven event count can join at month grain."""
        joins = query.args.get('joins') or []
        if len(sources) != 2 or len(joins) != 1 or not query.args.get('from_'):
            return False
        root = query.args['from_'].this.alias_or_name.casefold()
        event = joins[0].this.alias_or_name.casefold()
        on = joins[0].args.get('on')
        using=joins[0].args.get('using') or []
        if len(using)==1 and not on:
            keys={alias:exp.column(using[0].name,table=alias) for alias in (root,event)}
        elif isinstance(on, exp.EQ) and all(isinstance(c, exp.Column) for c in (on.left, on.right)):
            keys = {c.table.casefold(): c for c in (on.left, on.right)}
        else:
            return False
        if set(keys) != {root, event} or not all(grouped_month(sources[k], keys[k]) for k in keys):
            return False
        member_scope, event_scope = sources[root], sources[event]
        roster=governed_rollup_origin(member_scope)
        events=governed_rollup_origin(event_scope)
        if (roster and events and roster[0]=='ask_member_period' and events[0] in governed_events
                and roster[1]==events[1] and not any(f.find(exp.Subquery) for f in query.selects)):
            return True
        if (len(member_scope.selected_sources) != 1 or len(event_scope.selected_sources) != 2
                or not proves(event_scope) or any(f.find(exp.Subquery) for f in query.selects)):
            return False

        def member_payers(scope):
            origins = scope.selected_sources
            member = next((a for a, (_, table) in origins.items() if role(table) == 'member'), None)
            where = scope.expression.args.get('where')
            if not member or not where:
                return set()
            predicates = [where.this, *(j.args['on'] for j in scope.expression.args.get('joins') or [] if j.args.get('on'))]
            values, linked = {}, {member}
            for pred in predicates:
                for term in (pred.flatten() if isinstance(pred, exp.And) else [pred]):
                    if not isinstance(term, exp.EQ):
                        continue
                    for col, val in ((term.left, term.right), (term.right, term.left)):
                        if not isinstance(col, exp.Column) or col.name.casefold() not in ('payer_id', 'attribution_payer_id'):
                            continue
                        alias = col.table or (member if len(origins) == 1 else None)
                        if isinstance(val, exp.Literal) and val.is_string:
                            values.setdefault(alias, set()).add(val.this)
                        elif (alias == member and isinstance(val, exp.Column) and val.table in origins
                              and val.name.casefold() == 'payer_id'):
                            linked.add(val.table)
            return set().union(*(values.get(a, set()) for a in linked))

        payers = member_payers(member_scope)
        return len(payers) == 1 and member_payers(event_scope) == payers

    def crosses_own_total(current, sources):
        """A single scalar total of the same qualified event stream cannot change row membership."""
        joins=current.expression.args.get('joins') or []
        if len(sources)!=2 or len(joins)!=1 or str(joins[0].args.get('kind','')).upper()!='CROSS':
            return False
        lhs=sources.get(current.expression.args['from_'].this.alias_or_name.casefold())
        rhs=sources.get(joins[0].this.alias_or_name.casefold())
        if not isinstance(lhs,Scope) or not isinstance(rhs,Scope):
            return False
        subtotal=rhs.expression
        if (not isinstance(subtotal,exp.Select) or subtotal.args.get('group') or subtotal.args.get('having')
                or not all(isinstance(f.unalias(),exp.AggFunc) for f in subtotal.selects)):
            return False

        def lineage(node):
            found=set()
            while isinstance(node,Scope):
                if id(node) in found or not isinstance(node.expression,exp.Select):
                    break
                found.add(id(node))
                # The first shared source is the anchor. Every derived step before it
                # uses one relation; a nested read is checked separately below.
                if len(node.selected_sources)!=1 or node.subquery_scopes:
                    break
                node=next(iter(node.selected_sources.values()))[1]
            return found

        def pure_projection(node):
            if not isinstance(node,Scope):
                return True
            if not isinstance(node.expression,exp.Select):
                return False
            if any(field.find(exp.Subquery) for field in node.expression.selects):
                return False
            return all(pure_projection(origin) for _,origin in node.selected_sources.values())

        if not pure_projection(lhs) or not pure_projection(rhs):
            return False
        shared=lineage(lhs)&lineage(rhs)
        if not shared or not proves(lhs) or not proves(rhs):
            return False
        # Scalar outputs such as top-N share can reuse the certified rankings.
        # An unrelated read hidden in a projected scalar invalidates that proof.
        def bounded_scalar(sub):
            if len(sub.selected_sources)!=1:
                return False
            origin=next(iter(sub.selected_sources.values()))[1]
            return bool(lineage(origin)&shared) and all(bounded_scalar(child) for child in sub.subquery_scopes)
        return all(bounded_scalar(child) for child in current.subquery_scopes)

    def proves(current, outer=None, outer_months=None):
        if not current:
            return False
        sources = {a.casefold(): origin for a, (_, origin) in current.selected_sources.items()}
        if not outer and governed_intersection(current.expression,sources):
            return True
        if current.set_operation_scopes:
            return all(proves(branch) for branch in current.set_operation_scopes)
        if (not outer and not any(role(origin) == 'event' and not (isinstance(origin, exp.Table) and origin.name.casefold() in governed_events) for origin in sources.values())
                and any(isinstance(origin, exp.Table) and origin.name.casefold() in governed_events for origin in sources.values())):
            return True
        if not outer and len(sources) == 1 and any(proves(origin) for origin in sources.values() if isinstance(origin, Scope)):
            return True
        query = current.expression
        if not isinstance(query, exp.Select):
            return False
        if not outer and (monthly_rollup(query, sources) or crosses_own_total(current,sources)):
            return True
        predicates = [j.args.get('on') for j in query.args.get('joins') or []]
        where = query.args.get('where')
        if where:
            predicates.append(where.this)
        # USING names denote both sides; resolve the underlying fields (including CTE aliases).
        if len(sources) == 2 and {role(source) for source in sources.values()} == {'member', 'event'}:
            for join in query.args.get('joins') or []:
                keys = {tuple(column_kind(src, key.name.casefold()) for src in sources.values())
                        for key in join.args.get('using') or []}
                if {('person','person'), ('month','month')} <= keys:
                    return True
        local = set(sources)
        sources = {**(outer or {}), **sources}
        pairs = {}
        conjuncts = [term for pred in filter(None,predicates)
                     for term in (pred.flatten() if isinstance(pred,exp.And) else [pred])]
        # Equalities to the same calendar month prove the date link as surely as
        # comparing the two month columns. Keep the binding on its own alias.
        months = {alias:values.copy() for alias,values in (outer_months or {}).items() if alias not in local}
        for term in conjuncts:
            if isinstance(term,exp.EQ):
                for field,value in ((term.left,term.right),(term.right,term.left)):
                    if not (isinstance(value,exp.Literal) and value.is_string
                            and re.fullmatch(r'[0-9]{4}-(?:0[1-9]|1[0-2])',value.this)):
                        continue
                    columns=list(field.find_all(exp.Column))
                    if len(columns)==1:
                        alias=columns[0].table.casefold()
                        if alias in local and key_kind(sources[alias],field)=='month':
                            months.setdefault(alias,set()).add(value.this)
        for eq in conjuncts:
            if isinstance(eq, exp.Exists) and not outer:
                inner = next((sub for sub in current.subquery_scopes if sub.expression is eq.this), None)
                if len(local)==1 and inner and proves(inner, sources, months):
                    return True
            if not isinstance(eq, exp.EQ):
                continue
            sides = []
            for side in (eq.left, eq.right):
                columns = list(side.find_all(exp.Column))
                if len(columns) != 1:
                    break
                alias = columns[0].table.casefold()
                source = sources.get(alias)
                sides.append((role(source), alias, key_kind(source, side)))
            if len(sides) != 2 or {s[0] for s in sides} != {'member', 'event'}:
                continue
            if sides[0][2] == sides[1][2]:
                pairs.setdefault(tuple(sorted(s[1] for s in sides)), set()).add(sides[0][2])
        for (a,b),keys in pairs.items():
            if 'person' not in keys or (outer and len({a,b} & local)!=1):
                continue
            fixed = len(months.get(a,()))==1 and months.get(a)==months.get(b)
            if ('month' in keys or fixed) and set(sources)=={a,b}:
                return True
        return False

    try:
        return proves(scope)
    except OptimizeError:
        return False


def membership_evidence(records):
    return any(record.get('attribution_scope') or _joined_membership(record['sql']) for record in records)
