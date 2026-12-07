"""Keep a resolved index stable while answering new questions about its members or events."""
from dataclasses import dataclass, field
from datetime import date, timedelta
import json
import re

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from . import aco, bound_evidence, scoped_analytics, store


@dataclass
class Population:
    title: str
    params: dict
    relations: dict
    schema: dict
    base: dict
    limits: str
    vocabulary: dict = field(default_factory=dict)
    requested_codes: dict = field(default_factory=dict)

    claim_categories: dict = field(default_factory=dict)
    day_windows: dict = field(default_factory=dict)

    def empty_membership_proof(self):
        """Only a complete observed membership base can settle its child counts."""
        root = 'eligible_members' if 'eligible_members' in self.relations else 'monthly_roster'
        if root not in self.relations or not self.base.get('bound'):
            return None
        columns = self.base.get('columns') or []
        rows = self.base.get('rows') or []
        if 'eligible_people' not in columns or len(rows) != 1 or rows[0][columns.index('eligible_people')] != 0:
            return None
        return ('The observed eligible population contains zero people. Every patient count confined to this '
                'population, including any subset, combination of predicates, or missing-data category, is exactly zero. '
                'The number of events linked exclusively to these patients is zero. State the requested counts explicitly. '
                'A rate or average with zero denominator is undefined, and no units or clinical values were observed. '
                'This proves nothing about events outside the cohort, a comparison panel or unreceived records. '
                'Query any independently requested denominator or source fact separately.')

    def starting_evidence(self, question, db):
        tables = [self.base, *bound_evidence.collect_packets(hf_pillar_coverage, question, self, db)]
        if 'scheduled_appointments' in self.relations and self.params.get('start') == self.params.get('end') and self.base['rows'][0][0] <= 200:
            roster = self.relations['scheduled_appointments'] + ' ORDER BY patient_id,appointment_id'
            tables.append(bound_evidence.packet(db,
                self.title+' Individual source appointments for exactly this owner and day.', roster, self.params))
            from . import selected_reading
            # The latest note *with* a finding can be older than the latest
            # note. Select every available original in the defined previsit scope.
            criterion=selected_reading.previsit_note_criterion(question)
            note_fields={c[1] for c in db.execute('PRAGMA table_info(clinical_note)')} if criterion else set()
            if criterion and {'record_id','patient_id','event_date','available_date','text_chars'}<=note_fields:
                ids_sql=('WITH scheduled AS ('+self.relations['scheduled_appointments']+
                    ') SELECT n.record_id,n.patient_id,n.event_date AS note_date,n.available_date,n.text_chars '
                    'FROM clinical_note n WHERE n.patient_id IN (SELECT patient_id FROM scheduled) '
                    'AND n.available_date<:start AND n.event_date<:start ORDER BY n.patient_id,n.event_date,n.record_id')
                from . import read
                cols,rows=store.run(ids_sql+' LIMIT '+str(read.MAX_SCREENED+1),self.params,db)
                if len(rows)<=read.MAX_SCREENED:
                    tables.append(dict(source='All original notes before the requested index day for the complete schedule.',
                        sql=ids_sql,params=self.params,columns=cols,rows=rows,bound=True,input_only=True,
                        document_selection=True,review_before_answer=True,previsit_criterion=criterion,
                        index_day=self.params['start'],schedule_patients=sorted({row[1] for row in tables[-1]['rows']})))
        from . import visit_intervals
        tables.extend(bound_evidence.collect_packets(visit_intervals.collect,question,self,db))
        tables.extend(bound_evidence.collect_packets(panel_measurement_coverage,question,self,db))
        tables.extend(bound_evidence.collect_packets(panel_result_versions,question,self,db))
        from . import panel_trends, selected_reading
        # Event rows and extracted therapy changes cannot stand in for reviewing
        # the clinical notes selected by an explicit panel and note-date range.
        clause = re.search(r'\b(?:clinic(?:al)?|office|progress)?\s*notes?\s+(?:dated|written|signed)\s+([^?:;]+?)(?=\s+(?:say|that|which|mention|discuss|document)\b|[?:;]|$)',question,re.I)
        period = scoped_analytics.calendar_period(clause[1]) if clause and not re.search(r'\bsigned\b',clause[0],re.I) else None
        if 'panel_clinical_note' in self.relations and period and selected_reading.requested_finding(question):
            sql = ('WITH panel AS ('+self.relations['panel_people']+') SELECT n.record_id,n.patient_id,'
                   'n.event_date,n.note_type FROM clinical_note n JOIN panel p ON p.patient_id=n.patient_id '
                   'WHERE n.event_date BETWEEN :note_begin AND :note_end ORDER BY n.patient_id,n.event_date,n.record_id')
            note_params = dict(self.params,note_begin=period[0],note_end=period[1])
            from . import read
            # Candidate IDs are the reader's input. The presentation limit for an
            # answer table must not silently remove notes or stop the investigation.
            columns, rows = store.run(sql + ' LIMIT ' + str(read.MAX_SCREENED + 1), note_params, db)
            if len(rows) <= read.MAX_SCREENED:
                tables.append(dict(source='Original notes in the requested clinician panel and note-date interval',
                    sql=sql,params=note_params,columns=columns,rows=rows,bound=True,
                    review_before_answer=True,document_selection=True,input_only=True,
                    outstanding='Review these records before counting positive findings. Apply the requested setting and distinguish current from copied or historical plans.'))
            else:
                partitions = bound_evidence.packet(db, 'Original notes by month in the requested panel',
                    'SELECT substr(event_date,1,7) AS note_month,count(*) AS original_notes FROM (' + sql + ') GROUP BY 1', note_params)
                partitions.update(input_only=True,outstanding='The full selection exceeds the document reader limit. Review in bounded date partitions before reporting positive findings.')
                tables.append(partitions)
        tables.extend(bound_evidence.collect_packets(panel_trends.listed_diagnoses,question,self,db))
        tables.extend(bound_evidence.collect_packets(panel_trends.collect,question,self,db))
        if ('AS new_user_180' in self.relations.get('eligible_members','')
                and re.search(r'\b(?:new (?:users?|starts?)|newly start\w*)\b',question,re.I)):
            tables.append(bound_evidence.packet(db,self.title+' New, prior or indeterminate use by the original dispensing flag. '
                'People with missing laboratory results remain in the denominator.',
                'SELECT new_user_180,count(*) AS people FROM ('+self.relations['eligible_members']+') GROUP BY new_user_180',
                self.params))
        tables.extend(bound_evidence.collect_packets(paired_start_outcomes,question,self,db))
        tables.extend(bound_evidence.collect_packets(exposure_counts,question,self,db))
        tables.extend(bound_evidence.collect_packets(paired_episode_measurements,question,self,db))
        tables.extend(bound_evidence.collect_packets(stay_assay_inventory,question,self,db))
        tables.extend(bound_evidence.collect_packets(dispensing_observations,question,self,db))
        if 'monthly_discharged_stay' in self.relations and re.search(r'\bquarter(?:s|ly)?\b',question,re.I):
            tables.extend(bound_evidence.collect_packets(discharge_rates,question,self,db))
        if ('index_appointment_attendance' not in self.relations or
                not re.search(r'unknown attendance|attendance (?:was |is )?unknown', question, re.I) or
                not re.search(r'none (?:were |was )?kept|not kept|none (?:were |was )?on record', question, re.I)):
            return tables
        # Keep the no-appointment group even if it contains zero discharges.
        counts = self.execute("""WITH groups(attendance_group) AS
            (VALUES ('kept'),('attendance_unknown'),('none_kept'),('none_on_record'))
            SELECT g.attendance_group,count(a.index_id) AS discharges,
            count(DISTINCT a.patient_id) AS distinct_people
            FROM groups g LEFT JOIN index_appointment_attendance a
              ON a.attendance_group=g.attendance_group GROUP BY g.attendance_group""", db)
        counts['source'] = self.title + ' Appointments ' + self.params['appointment_low'] + ' through ' + self.params['appointment_high'] + ' after discharge. Each discharge appears once.'
        counts['verified_source_section'] = True
        counts['input_only'] = True
        return [*tables, counts]

    def bind_vocabulary(self, question, db):
        from ..clinical.composition_language import drug_surface_forms
        from .chart_packets import measurements
        catalog = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type IN ('view','table')")}
        fields = ' '.join(str(desc) for desc in self.schema.values())
        for relation in self.relations:
            if not relation.endswith('medical_claim') or 'payer_claim' not in catalog:
                continue
            columns = {row[1] for row in db.execute('PRAGMA table_info(payer_claim)')}
            categories = {}
            for field_name in ('final_status','version_status','claim_type','network_status'):
                if field_name not in columns:
                    continue
                values = db.execute(f'SELECT DISTINCT {field_name} FROM payer_claim '
                                    f'WHERE {field_name} IS NOT NULL LIMIT 65').fetchall()
                if 0 < len(values) <= 64:
                    categories[field_name] = sorted(str(row[0]) for row in values)
            self.claim_categories[relation] = categories
        dates, _ = bound_evidence.dates_in(question)
        try:
            anchor = date.fromisoformat(next(iter(dates))) if len(dates) == 1 else None
        except ValueError:
            anchor = None
        if anchor:
            # These phrases describe an inclusive interval ending on the named
            # date. "Days before" and post-event intervals have other semantics.
            for count in re.findall(r'\b(\d{1,4})[- ]days?\s+(?:up to|through|ending(?: on)?)\s+', question, re.I):
                days = int(count)
                if days > 0:
                    self.day_windows[days] = [(anchor-timedelta(days=days-1)).isoformat(),anchor.isoformat()]
        if 'drug_class' in fields and 'drug_class_vocabulary' in catalog:
            keys = sorted(row[0] for row in db.execute("SELECT DISTINCT drug_class FROM drug_class_vocabulary WHERE drug_class IS NOT NULL"))
            # Some sources have a dispensing class before the dictionary is updated.
            if 'fill' in catalog:
                keys = sorted(set(keys) | {row[0] for row in db.execute("SELECT DISTINCT drug_class FROM fill WHERE drug_class IS NOT NULL")})
            if keys:
                self.vocabulary['drug_class'] = keys
                aliases = drug_surface_forms(keys,{})
                aliases.update({key.replace('_',' '):[key] for key in keys})
                named = {value for phrase,values in aliases.items()
                         if re.search(r'(?<!\w)'+re.escape(phrase)+r'(?!\w)',question.replace('-', ' '),re.I) for value in values}
                if named:
                    self.requested_codes['drug_class'] = sorted(named)
        if 'roster_conditions' in self.schema and {'icd10','concept','label'} <= {col[1] for col in db.execute('PRAGMA table_info(condition)')}:
            tokens = set(re.findall(r'[a-z0-9]+', question.lower()))
            matches = []
            for code, concept, label in db.execute(
                    'SELECT DISTINCT icd10,concept,label FROM condition WHERE icd10 IS NOT NULL ORDER BY icd10,concept,label'):
                words = set(re.findall(r'[a-z0-9]+', (str(concept)+' '+str(label)).lower()))
                shared = {w for w in words & tokens if w not in {'disease','the','and','with','type','stage','recorded','without','of','or'}}
                if shared:
                    matches.append((-len(shared), str(code), str(concept), str(label)))
            examples = list(dict.fromkeys((code,concept) for _,code,concept,label in sorted(matches)))[:16]
            if examples:
                self.schema['roster_conditions'] += ' Examples of observed ICD-10 and concept pairs relevant to these words: '+str(examples)+'. Choose the requested stage and diagnosis basis.'
        if 'concept' in fields and 'measurement' in catalog:
            keys = sorted(row[0] for row in db.execute("SELECT DISTINCT concept FROM measurement WHERE concept IS NOT NULL"))
            if keys:
                self.vocabulary['concept'] = keys
                self.requested_codes['concept'] = sorted(set(measurements(question)) & set(keys))
        return self

    def execute(self, sql, db):
        if not isinstance(sql, str) or not sql.strip() or len(sql) > 8000:
            raise ValueError('Supply one compact SQLite SELECT.')
        try:
            trees = sqlglot.parse(sql, read='sqlite')
            if len(trees) != 1 or not isinstance(trees[0], exp.Query):
                raise ValueError('Expected one read-only query.')
            tree = trees[0]
            if any(cte.alias_or_name.lower() in self.relations for cte in tree.find_all(exp.CTE)):
                raise ValueError('An analysis cannot redefine the supplied population or event relations.')
            names = set()
            for scope in traverse_scope(tree):
                for _, source in scope.selected_sources.values():
                    if isinstance(source, exp.Table):
                        if source.db or source.catalog or not isinstance(source.this, exp.Identifier):
                            raise ValueError('Use the supplied relations.')
                        names.add(source.name.lower())
            if not names or names - self.relations.keys():
                raise ValueError('Only query the supplied scoped relations or a derived CTE.')
            if not any(expr.find(exp.Column, exp.AggFunc, exp.Star, exp.Subquery) for expr in tree.selects):
                raise ValueError('The result must derive from observed rows.')
        except sqlglot.errors.SqlglotError as exc:
            raise ValueError(str(exc)) from exc
        # Resolve aliases and inner CTEs to the categorical field actually used.
        # This uses the source-wide vocabulary, so a valid category absent in
        # the current population can still produce a supported zero.
        if self.day_windows:
            validate_inclusive_windows(tree,self.day_windows)
        if self.vocabulary or self.claim_categories:
            from . import recipes
            def available(relation):
                description = self.schema.get(relation, '')
                if isinstance(description, dict):
                    return set(description.get('columns', ()))
                return set(re.findall(r'[a-z_][a-z_0-9]*',description.lower()))
            for relation, column, op, value in recipes._literal_filters(sql, {}, available, True):
                if (relation=='roster_conditions' and column=='concept' and op=='='
                        and value in self.requested_codes.get('concept',[]) and 'roster_measurement_history' in self.relations):
                    raise ValueError('A diagnosis row cannot establish a laboratory value or its unit. Keep the diagnosis cohort and join its people to roster_final_lab_history or roster_measurement_history on patient_id.')
                observed = self.claim_categories.get(relation,{}).get(column)
                if op == '=' and observed and value.casefold() not in {v.casefold() for v in observed}:
                    raise ValueError(f'{relation}.{column} has no status or category {value!r}. '
                                     f'Observed source values: {", ".join(observed)}. '
                                     'Use the recorded value that expresses the request, or report that the category is unavailable.')

                domain = self.vocabulary.get(column)
                if op != '=' or not domain or value in domain:
                    continue
                # A question may name a concept that the entire source has
                # never received. Only reject a guessed translation when a
                # corresponding stored code is known for this question.
                from ..clinical.composition_language import drug_surface_forms
                from .chart_packets import measurements
                label = ' '.join(value.lower().replace('_',' ').split())
                if column == 'drug_class':
                    aliases = drug_surface_forms(domain, {})
                    expected = aliases.get(label, [])
                else:
                    expected = measurements(value)
                expected = sorted(({key for key in expected if key in domain} |
                                   {key for key in domain if key.replace('_',' ').casefold() == label}))
                if expected:
                    raise ValueError(f'{column} value {value!r} is absent from the source vocabulary. '
                                     f'Codes identified in this question: {", ".join(expected)}. Use the stored spellings.')
        sql = sql.strip().rstrip(';')
        prefix = ', '.join(f'{name} AS ({query})' for name, query in self.relations.items())
        table = scoped_analytics.projection(db, self.title, 'WITH '+prefix+' SELECT * FROM ('+sql+')', self.params, self.limits)[0]
        # analysis_sql names scoped CTEs. Its outer SELECT alone does not show the
        # payer, clocks or source inclusions that the database actually executed.
        # These are server-built definitions with bound parameters, not planner claims.
        dependencies = set(names)
        for _ in self.relations:
            used = {dep for name in dependencies for dep in self.relations
                    if re.search(r'\b'+re.escape(dep)+r'\b',self.relations[name],re.I)}
            if used <= dependencies:
                break
            dependencies.update(used)
        table['execution_scope'] = {'definitions':{name:definition for name,definition in self.relations.items()
                                                  if name in dependencies}, 'bindings':dict(self.params)}
        table['analysis_sql'] = sql
        table['relations'] = self.schema
        if 'eligible_members' in self.relations and 'month' in self.params:
            table['attribution_scope']={'payer':self.params['payer'],'month':self.params['month'],'relations':list(self.relations)}
        elif 'eligible_members' in self.relations and 'index_observations' in self.relations:
            table['attribution_scope']={'payer':self.params['payer'],'start':self.params['start'],
                'end':self.params['end'],'clock':'each eligible event month','relations':sorted(names)}
        if 'monthly_roster' in self.relations and any(name.startswith('monthly_') and name!='monthly_roster' for name in names):
            table['attribution_scope']={'payer':self.params.get('payer') or [v for k,v in self.params.items() if re.fullmatch(r'payer\d+',k)],'start':self.params['first_month'],
                                        'end':self.params['last_month'],'relations':sorted(names)}
        table['base_counts'] = dict(zip(self.base['columns'], self.base['rows'][0]))
        return table


def validate_inclusive_windows(tree,windows):
    """Reject a proven extra day in an inclusive BETWEEN, including a named date from a CTE."""
    from sqlglot.optimizer.scope import Scope
    def resolve(node,scope,depth=0):
        if depth > 8 or node is None:
            return None
        if isinstance(node,(exp.Alias,exp.Paren)):
            return resolve(node.this,scope,depth+1)
        if isinstance(node,exp.Column):
            sources=[src for alias,src in scope.sources.items() if not node.table or alias==node.table]
            matches=[(col,src) for src in sources if isinstance(src,Scope) for col in src.expression.selects
                     if col.alias_or_name==node.name]
            return resolve(*matches[0],depth+1) if len(matches)==1 else None
        if isinstance(node,exp.Literal) and node.is_string:
            try:
                return date.fromisoformat(node.this)
            except ValueError:
                return None
        if isinstance(node,exp.Date):
            anchor=resolve(node.this,scope,depth+1)
            mods=[n for n in [node.args.get('zone'),*node.expressions] if n is not None]
            if not mods:
                return anchor
            if anchor and len(mods)==1 and isinstance(mods[0],exp.Literal):
                shift=re.fullmatch(r'([+-]\d{1,4}) days?',mods[0].this,re.I)
                if shift:
                    return anchor+timedelta(days=int(shift[1]))
        return None
    for scope in traverse_scope(tree):
        for predicate in scope.find_all(exp.Between):
            low=resolve(predicate.args.get('low'),scope)
            high=resolve(predicate.args.get('high'),scope)
            if not low or not high or [low.isoformat(),high.isoformat()] in windows.values():
                continue
            for count,(start,end) in windows.items():
                if high.isoformat()==end and (high-low).days==count:
                    raise ValueError(f'The inclusive {count}-day window ending {end} starts {start}. '
                                     f'BETWEEN {low} AND {high} includes {count+1} dates.')


def schedule_period(question):
    """Use the date attached to the index clinic. Other dates can bound labs or notes."""
    named = r'(?:'+bound_evidence.MONTH+r')\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+(?:19|20)\d{2})?'
    day = r'(?P<day>\b(?:'+named+r'|(?:19|20)\d{2}-\d{2}-\d{2})\b)'
    visit = r'(?:clinic|appointments?|schedule|visits?)'
    text = question.casefold()
    matches = [m for pattern in (day+r"\s+(?:(?:clinic|patient)\s+)?"+visit+r"\b",
                                 r'\b'+visit+r'\s+(?:(?:scheduled|booked)\s+)?(?:on|for|dated)\s+'+day)
               for m in re.finditer(pattern,text)]
    dates=set()
    for match in matches:
        if re.search(r'(?:\b(?:from|between|through|until|to|and|or)\s+|[–-]\s*)$', text[:match.start('day')]) or re.match(r'\s*(?:[–-]|(?:to|and|or|through|until)\s+(?:\d|'+bound_evidence.MONTH+r'))',text[match.end('day'):]):
            return None
        days,_=bound_evidence.dates_in(match['day'])
        if not days:
            years=bound_evidence.dates_in(question)[1]
            if len(years)==1:days,_=bound_evidence.dates_in(match['day']+' '+next(iter(years)))
        dates.update(days)
    if dates:
        return (min(dates),max(dates)) if len(dates)==1 else None
    if bound_evidence.dates_in(question)[0]:
        # Preserve an explicit index month if a different clause dates a follow-up.
        month=r'(?:'+bound_evidence.MONTH+r')\s+(?:19|20)\d{2}'
        terms=re.findall(r'\b('+month+r')\s+'+visit+r'\b',text)
        terms+=re.findall(r'\b'+visit+r'\s+(?:in|during|for)\s+('+month+r')\b',text)
        return scoped_analytics.calendar_period(terms[0]) if len(set(terms))==1 else None
    return scoped_analytics.calendar_period(question)


def explicit_appointment_window(question):
    """Bind one stated post-discharge window across kept, missed and unknown attendance."""
    if re.search(r'\b(?:outside|beyond|regardless of|at any time|ever (?:had|kept))\b', question, re.I):
        return None
    ranges = []
    event = r'\b(?:appointments?|clinic follow[- ]?up|follow[- ]?up visits?)\b'
    for clause in re.split(r'[.,;?!]',question.casefold()):
        for occurrence in re.finditer(event, clause):
            tail = clause[occurrence.end():]
            match = re.match(r'(?:\s+(?:was|were|is|are|had|been|kept|scheduled|attended|completed|occurred|held|on|between|in|within|days?)){0,7}\s*'
                             r'(\d{1,3})\s*(?:to|through|[-–]|and)\s*(\d{1,3})\s+days?\s+(?:after|following)\s+(?:the\s+)?discharge\b',tail)
            if match:
                ranges.append(tuple(map(int, match.groups())))
    if len(ranges) != 1:
        return None
    low, high = ranges[0]
    return (low, high) if low <= high else None


def discharge_period(question):
    # Dates mentioned for a subsequent lab or a comparison on admission are independent of the index.
    month = bound_evidence.MONTH
    # Read the period attached to the discharges. Downstream outcome windows
    # and other dates in the same sentence use their own clocks.
    named_year=re.search(r'\b(?:known )?((?:19|20)\d\d) inpatient (?:[a-z -]{1,40} )?discharges?\s*\(principal\b',question,re.I)
    if named_year and not re.search(r'\b(?:fiscal|quarter|through|between)\b',question[:named_year.end()],re.I):
        return scoped_analytics.calendar_period(named_year[1])
    # A known inpatient population can be named before or after its calendar year.
    # Preserve the canonical discharge clock unless the requester selected admission or overlap.
    if not re.search(r'\bfiscal|\brolling|\bquarter|\byear.to.date|\badmitted|admission date|start(?:ing|ed| date)|overlapp', question,re.I):
        episode_year=re.search(r'\bknown\s+(?:((?:19|20)\d\d)\s+)?inpatient\s+(?:[a-z-]+\s+){0,4}(?:discharges?|stays?)\b(?:\s+(?:in|during|for)\s+((?:19|20)\d\d))?',question,re.I)
        if episode_year and len(set(re.findall(r'\b(?:19|20)\d\d\b',question)))==1 and not bound_evidence.calendar_months(question):
            year=episode_year[1] or episode_year[2]
            if year:return scoped_analytics.calendar_period(year)
    month_pair = rf'(?:{month})\s+(?:through|to|[-–])\s+(?:{month})\s+(?:19|20)\d{{2}}'
    anchor = r'(?:\bdischarge\s+dates?\s+(?:(?:from|of|between|in|during)\s+)?|\binpatient\s+discharges?\s+(?:in|during|from|for)\s+)'
    explicit = re.search(anchor + '(' + month_pair + ')\\b', question, re.I)
    if not explicit:
        # The index dates often follow the named principal diagnosis. Do not
        # take a period attached to a later fill, test or return instead.
        explicit=re.search(r'\binpatient discharges?\s+with (?:an? )?principal\s+'
                           r'(?:diagnosis\s+(?:of\s+)?)?[a-z -]{1,60}\s*\([^()]{1,70}\)\s+'
                           r'(?:ending|from|during|in)\s+('+month_pair+r')\b',question,re.I)
    if explicit and not re.search(r'\b(?:fiscal|rolling|exclusive)\b', question, re.I):
        return scoped_analytics.calendar_period(explicit[1])
    from datetime import date
    full_days = re.search(anchor + rf'({month})\s+(\d{{1,2}}),?\s+(?:through|to)\s+({month})\s+(\d{{1,2}}),?\s+((?:19|20)\d{{2}})\b', question, re.I)
    if full_days:
        try:
            first=date(int(full_days[5]),bound_evidence.MONTHS[full_days[1].lower()],int(full_days[2]))
            last=date(int(full_days[5]),bound_evidence.MONTHS[full_days[3].lower()],int(full_days[4]))
        except (ValueError,KeyError):
            return None
        return (first.isoformat(), last.isoformat()) if first<=last else None
    calendar_index = re.search(r'\b(?:for|during|in)\s+calendar year\s+((?:19|20)\d{2})\s*,?\s*(?:among\s+)?(?:all\s+)?(?:known\s+)?inpatient discharges?\b',question,re.I)
    if calendar_index:
        return scoped_analytics.calendar_period(calendar_index[1])
    date_term = rf'(?:(?:{month})\s+)?(?:19|20)\d{{2}}'
    match = re.search(rf'\b({date_term})\s+(?:known\s+)?inpatient\s+discharges?\b', question, re.I)
    if not match:
        match = re.search(rf'\b(?:known\s+)?inpatient\s+discharges?\s+(?:in|during|for)\s+(?:calendar\s+(?:year\s+)?)?({date_term})\b', question, re.I)
    if match and not re.search(r'\b(?:fiscal|rolling|quarter|year.to.date)\b', question, re.I):
        # Do not substitute a single calendar period for one side of an explicit range.
        before = question[:match.start(1)]
        after = question[match.end(1):]
        if not re.search(r'(?:through|until|between|from|since|to|[-–])\s*$', before, re.I) and not re.match(r'\s*(?:through|until|to|[-–])\s*\d', after,re.I):
            return scoped_analytics.calendar_period(match[1])
    return None


def episode_source_coverage(question, db):
    """Describe the explicitly named hospital-wide inpatient base before outcome joins."""
    # A question about a clinical outcome cannot be completed by handing the writer only a table of source-record counts.
    if not re.search(r'\b(?:source[- ]records?|record (?:count|lineage)|reconciled stays?)\b',question,re.I):
        return []
    if not (re.search(r'\ball hospitals\b', question, re.I)
            and re.search(r'\bknown\s+(?:19|20)\d{2}\s+inpatient\b', question, re.I)
            and re.search(r'\b(?:admissions?|discharges?)\b', question, re.I)):
        return []
    if re.search(r'\b(?:attributed|panel|payer|excluding|exclude)\b|\b(?:WH|WHP|SYN)-', question, re.I):
        return []
    period = scoped_analytics.calendar_period(question)
    params = {}
    diagnosis = scoped_analytics.clinical_codes(question, params)
    fields = {r[1] for r in db.execute('PRAGMA table_info(visit_group)')}
    if not period or not diagnosis or not {'n_members','has_inpatient','discharge_known','principal_icd10',
                                            'visit_group_id','start_date','end_date'} <= fields:
        return []
    # The prefix expansion must be explicit before presenting these as source counts.
    if not re.search(r'\b(?:all|including|with) subcodes\b', question, re.I):
        return []
    params.update(start=period[0], end=period[1])
    sql = """WITH base AS (
        SELECT start_date,end_date,n_members,visit_group_id FROM visit_group
        WHERE has_inpatient=1 AND discharge_known=1 AND """ + diagnosis + """),
        clocks(clock) AS (VALUES ('discharge date'),('admission start date'))
        SELECT clock, count(visit_group_id) AS inpatient_groups,
               count(CASE WHEN n_members>1 THEN 1 END) AS multiple_source_records,
               count(CASE WHEN n_members=1 THEN 1 END) AS one_source_record,
               count(CASE WHEN visit_group_id IS NOT NULL AND n_members IS NULL THEN 1 END) AS unknown_record_count,
               count(CASE WHEN n_members=0 THEN 1 END) AS explicit_zero_records
        FROM clocks LEFT JOIN base ON
          CASE WHEN clock='discharge date' THEN end_date ELSE start_date END BETWEEN :start AND :end
        GROUP BY clock ORDER BY clock"""
    return [bound_evidence.packet(db, 'All hospitals, known inpatient group, principal diagnosis and requested period. '
        'Each row uses its own index clock. n_members counts original source records in each reconciled stay. '
        'This is the base before any additional restrictions or outcome window.', sql, params)]


def recorded_stay_durations(question, db):
    """Preserve the unit and cohort clock of a recorded ED duration when a question refers to both ends of a stay."""
    q=question.casefold()
    if not (re.search(r'\b(?:ed|emergency department)\b',q) and re.search(r'\b(?:duration|median)\b',q)
            and re.search(r'\badmissions?\b',q) and re.search(r'\bdischarges?\b',q)
            and not re.search(r'\b(?:attribut\w*|panel|by facility|by hospital|survivors?|readmission|transfer|exclude|excluding)\b|\b(?:WH|WHP|SYN)-',question,re.I)):
        return []
    period=scoped_analytics.calendar_period(question)
    params={}
    condition=scoped_analytics.clinical_codes(question,params)
    fields={v[1] for v in db.execute('PRAGMA table_info(visit_group)')}
    if not period or not condition or not {'has_inpatient','visit_group_id','has_ed','ed_hours','time_precision',
                                              'discharge_known','start_date','end_date','principal_icd10'}<=fields:
        return []
    params.update(duration_start=period[0],duration_end=period[1])
    query="""WITH matched AS (
        SELECT * FROM visit_group WHERE has_inpatient=1 AND discharge_known=1 AND """+condition+"""),
        events AS (SELECT 'admission start date' AS index_clock, * FROM matched WHERE start_date BETWEEN :duration_start AND :duration_end
          UNION ALL SELECT 'known discharge date',* FROM matched WHERE end_date BETWEEN :duration_start AND :duration_end),
        clocks(index_clock) AS (VALUES ('known discharge date'),('admission start date')),
        durations AS (SELECT index_clock,ed_hours,row_number() OVER(PARTITION BY index_clock ORDER BY ed_hours) AS pos,
                   count(*) OVER(PARTITION BY index_clock) AS n FROM events WHERE has_ed=1 AND ed_hours IS NOT NULL) """
    totals=bound_evidence.packet(db,'Known inpatient stay groups by principal code. The same reporting period is applied separately '
        'to admission and discharge dates. Each group counts once per displayed clock. ED duration uses recorded ed_hours.',
        query+"""SELECT c.index_clock,count(e.visit_group_id) AS stays,count(CASE WHEN has_ed=1 THEN 1 END) AS with_ed,
        count(CASE WHEN has_ed=0 THEN 1 END) AS no_ed,count(CASE WHEN e.visit_group_id IS NOT NULL AND has_ed IS NULL THEN 1 END) AS ed_unknown,
        count(CASE WHEN has_ed=1 THEN ed_hours END) AS with_recorded_duration,
        min(CASE WHEN has_ed=1 THEN ed_hours END) AS min_hours,
        (SELECT avg(d.ed_hours) FROM durations d WHERE d.index_clock=c.index_clock AND d.pos IN ((d.n+1)/2,(d.n+2)/2)) AS median_hours,
        max(CASE WHEN has_ed=1 THEN ed_hours END) AS max_hours
        FROM clocks c LEFT JOIN events e ON e.index_clock=c.index_clock GROUP BY c.index_clock ORDER BY c.index_clock""",params)
    precision=bound_evidence.packet(db,'Original timestamp precision among ED stays in each population.',
        query+'SELECT index_clock,time_precision,count(*) AS ed_stays FROM events WHERE has_ed=1 GROUP BY index_clock,time_precision ORDER BY 1,2',params)
    lines=[]
    for clock,n,yes,no,unknown,count,lo,mid,hi in totals['rows']:
        items=[str(label or 'unrecorded')+' '+str(amount) for basis,label,amount in precision['rows'] if basis==clock]
        line=f"Using the {clock} from {period[0]} through {period[1]}: {n} stays, {yes} with ED, {no} without and {unknown} unknown. "
        if count:
            line+=f"{count} ED stays had a recorded duration and {yes-count} did not. The shortest, median and longest were {lo:g}, {mid:g} and {hi:g} hours."
        else:line+='No ED duration was recorded.'
        if items:line+=' Time precision (ED stays): '+', '.join(items)+'.'
        lines.append(line)
    totals['computed_report']=' '.join(lines)+' These are recorded durations. An unusually long entry merits inspection of the original timestamps.'
    for t in (totals,precision):t.update(input_only=True,verified_source_section=True)
    return [totals,precision]


def monthly_capture(question, db):
    """Use all contributing visit records to distinguish an observed zero from a truncated reporting period."""
    q=question.casefold()
    if not (re.search(r'\bmonth(?:s|ly)?\b',q)
            and re.search(r'\bincomplete(?:ness)?\b|\btruncat\w*\b|\bcompleteness\b',q)
            and re.search(r'\b(?:discharges?|admissions?|visits?|stays?)\b',q)):
        return []
    if re.search(r'\b(?:attribut\w*|my panel|this clinic|our practice|at this hospital|single hospital)\b|\b(?:WHP|WH|SYN)-',question,re.I):
        return []
    period=scoped_analytics.calendar_period(question)
    fields={c[1] for c in db.execute('PRAGMA table_info(visit_group)')}
    if not period or not {'start_date','end_date','discharge_known','has_inpatient'}<=fields:
        return []
    discharge=bool(re.search(r'\bdischarge\w*\b',q))
    clock='end_date' if discharge else 'start_date'
    filters=['discharge_known=1'] if discharge else []
    if re.search(r'\binpatient\b',q): filters.append('has_inpatient=1')
    filters.append(clock+' IS NOT NULL')
    sql=('WITH all_received AS (SELECT '+clock+' AS event_date FROM visit_group WHERE '+' AND '.join(filters)+') '
         'SELECT min(event_date) AS first_in_source, max(event_date) AS latest_in_source, '
         'count(DISTINCT CASE WHEN event_date BETWEEN :first AND :last THEN substr(event_date,1,7) END) AS months_with_any_source_record '
         'FROM all_received')
    t=bound_evidence.packet(db,'Visit feed coverage across all diagnoses and hospitals, using the same '+clock+
        ' as the outcome. The coverage query is independent of its principal-diagnosis filter.',sql,dict(first=period[0],last=period[1]))
    first,last,n=t['rows'][0];a,b=[date.fromisoformat(x) for x in period]
    expected=12*(b.year-a.year)+b.month-a.month+1
    if not first or not last:return []
    support=(f"The received visit feed spans {first} through {last} on {clock}, and has records in {n} of "
             f"{expected} reporting months across diagnoses. ")
    if first<=period[0] and last>=period[1] and n==expected:
        support+="There is no observed calendar truncation in that period. A month with zero qualifying events is an observed zero; incomplete capture or missing principal diagnoses remain possible."
    else:
        support+="The available dates or missing calendar months leave reporting completeness uncertain. An empty month cannot establish that no care occurred."
    t.update(input_only=True,verified_source_section=True,requested_source_statement=support)
    return [t]


def source_horizon(question, db):
    """Read a named source-wide clock or unit independently of any filtered outcome cohort."""
    from . import chart_packets
    facts = monthly_capture(question,db)
    # Administrative snapshot time and the last event in each feed can differ.
    # Supply observed dates independently of the cohort used for the numerator.
    window_limit = re.search(
        r'\bwindows?\b[^?.;!]{0,75}\b(?:past|beyond|exceed\w*|extend\w*)\b[^?.;!]{0,50}'
        r'\b(?:data|feed|source|available|observed)\b', question, re.I)
    if window_limit:
        clocks = (
            (r'\b(?:visits?|admissions?|discharges?|inpatient)\b', 'visit_group', 'start_date', 'Latest observed visit start'),
            (r'\b(?:fills?|dispens\w*)\b', 'fill', 'fill_date', 'Latest observed dispensing'),
        )
        projections = []
        for terms, table, clock, label in clocks:
            if re.search(terms, question, re.I) and clock in {r[1] for r in db.execute('PRAGMA table_info('+table+')')}:
                projections.append(f"SELECT '{label}' AS source_clock, MAX({clock}) AS latest_recorded_date FROM {table}")
        if projections:
            horizon = bound_evidence.packet(db, 'Observed data endpoints across all people and dates in each named source.',
                                            ' UNION ALL '.join(projections), {})
            horizon['display_source_horizon'] = True
            facts.append(horizon)
    clauses = re.findall(r'\b(?:latest|most recent)\b[^?.;!]{0,140}?\bin (?:the |this |our )?(?:visit |lab(?:oratory)? |warehouse )?(?:data|source|feed|warehouse)\b',question,re.I)
    for clause in clauses:
        if re.search(r'\b(?:for|among|by|within|after|before|at our|at the|at this|this patient|this hospital|these patients)\b',clause,re.I):
            continue
        if re.search(r'\b(?:start|end|visit|discharge)\b',clause,re.I) and re.search(r'\bvisits?\b',clause,re.I):
            subset = ' WHERE has_inpatient=1' if re.search(r'\binpatient\b',clause,re.I) else ''
            facts.append(bound_evidence.packet(db,'Latest observed start and end dates across the full requested visit source.',
                'SELECT MAX(start_date) AS latest_source_visit_start,MAX(end_date) AS latest_source_visit_end FROM visit_group'+subset,{}))
        for concept in chart_packets.measurements(clause):
            facts.append(bound_evidence.packet(db,'Latest observed collection for '+concept+' across all patients and reporting periods.',
                'SELECT concept,MAX(event_date) AS latest_source_collection FROM measurement WHERE concept=:concept GROUP BY concept',
                {'concept':concept}))
    if re.search(r'\b(?:unit (?:found|recorded)|units? (?:in|from) the source)\b',question,re.I):
        for concept in chart_packets.measurements(question):
            facts.append(bound_evidence.packet(db,'Measurement units observed in the full source for '+concept+'. The subgroup may have no results.',
                'SELECT DISTINCT concept, coalesce(unit_canonical,unit) AS observed_source_unit FROM measurement '
                'WHERE concept=:concept AND coalesce(unit_canonical,unit) IS NOT NULL ORDER BY 1,2',{'concept':concept}))
    for table in facts:
        table.update(input_only=True,verified_source_section=True)
    return facts


def paired_start_outcomes(question, population, db):
    """Compare per-person means on strict opposite sides of an established dispensing index."""
    from . import chart_packets
    if 'person_start_status' not in population.relations or not re.search(r'\baverage|\bmeans?\b',question,re.I):
        return []
    before=re.search(r'\b(\d{1,3}) days? before\b',question,re.I)
    after=re.search(r'\b(\d{1,3}) (?:through|to) (\d{1,3}) days? after\b',question,re.I)
    concepts=chart_packets.measurements(question)
    if not before or not after or len(concepts)!=1 or not 0<int(after[1])<=int(after[2]) or not int(before[1]):
        return []
    params=dict(population.params,measure=concepts[0],before=-int(before[1]),after_low=int(after[1]),after_high=int(after[2]))
    units=db.execute('SELECT DISTINCT coalesce(unit_canonical,unit) FROM measurement WHERE concept=:measure',params).fetchall()
    if len(units)!=1 or not units[0][0]:return []
    prefix='WITH '+', '.join(name+' AS ('+q+')' for name,q in population.relations.items())
    sql=prefix+""", per_person AS (
        SELECT s.patient_id, max(CASE WHEN m.days_from_index BETWEEN :before AND -1 THEN 1 ELSE 0 END) AS any_pre,
            max(CASE WHEN m.days_from_index BETWEEN :after_low AND :after_high THEN 1 ELSE 0 END) AS any_post,
            avg(CASE WHEN m.days_from_index BETWEEN :before AND -1 AND m.result_current=1
                 AND lower(m.result_status) IN ('final','corrected','amended') THEN coalesce(value_canonical,value) END) AS pre,
            avg(CASE WHEN m.days_from_index BETWEEN :after_low AND :after_high AND m.result_current=1
                 AND lower(m.result_status) IN ('final','corrected','amended') THEN coalesce(value_canonical,value) END) AS post
        FROM person_start_status s LEFT JOIN start_observations m ON m.patient_id=s.patient_id AND m.concept=:measure
        AND typeof(coalesce(m.value_canonical,m.value)) IN ('real','integer') AND m.excluded_reason IS NULL
        WHERE s.start_status='new_start' GROUP BY s.patient_id)
        SELECT count(*) AS new_start_people,count(pre) AS with_before,count(post) AS with_after,
        count(CASE WHEN pre IS NOT NULL AND post IS NOT NULL THEN 1 END) AS with_both,
        avg(CASE WHEN post IS NOT NULL THEN pre END) AS paired_mean_before,
        avg(CASE WHEN pre IS NOT NULL THEN post END) AS paired_mean_after,
        count(CASE WHEN post<pre THEN 1 END) AS lower_after,count(CASE WHEN post>pre THEN 1 END) AS higher_after,
        count(CASE WHEN post=pre THEN 1 END) AS unchanged,coalesce(sum(any_pre),0) AS with_any_numeric_before,
        coalesce(sum(any_post),0) AS with_any_numeric_after FROM per_person"""
    t=bound_evidence.packet(db,'Non-excluded numeric '+concepts[0]+' values in '+str(units[0][0])+
        ' within '+before[1]+' days before and days '+after[1]+' through '+after[2]+' after the index. '
        'The primary before and after means require current final or corrected numeric readings. The last two fields include numeric records of unconfirmed status. Paired changes require readings on both sides.',sql,params)
    t.update(input_only=True,verified_source_section=True)
    return [t]


def exposure_counts(question, population, db):
    """Bound evidence for the dispensing population, independently of later outcomes, null ingredients or empty subgroups."""
    classes=population.requested_codes.get('drug_class',[])
    if not classes or not re.search(r'\b(?:fill(?:s|ed)?|dispens\w*)\b',question,re.I):
        return []
    if 'monthly_dispensing' in population.relations:
        source=population.relations['monthly_dispensing']
        prefix=''
        label='Dispensings across all paying sources matched to attribution in the fill month.'
    elif 'panel_fill' in population.relations:
        source=population.relations['panel_fill']
        prefix='panel_people AS ('+population.relations['panel_people']+'), '
        label='Observed dispensings for the assigned primary-care panel, across paying sources.'
    else:
        return []
    # Bind the event interval before inspecting independent measurement or document dates.
    parts=re.split(r'[?!;]|\.(?=\s|$)',question)
    dated={v for part in parts if re.search(r'\b(?:fills?|filled|dispens\w*)\b',part,re.I)
           and (v:=scoped_analytics.calendar_period(part))}
    period=next(iter(dated)) if len(dated)==1 else scoped_analytics.calendar_period(question) if not dated else None
    if not period or not {'fill_id','patient_id','fill_date','drug_class','drug_name','rxnorm_ingredient'}<={
            c[1] for c in db.execute('pragma table_info(fill)')}:
        return []
    params=dict(population.params,exposure_from=period[0],exposure_to=period[1],requested_classes=json.dumps(classes))
    prefix='WITH '+prefix+'scoped_fills AS ('+source+'), exposures AS (SELECT DISTINCT fill_id,patient_id,drug_class,'+(
        "coalesce(nullif(trim(rxnorm_ingredient),''),nullif(trim(drug_name),''),'(ingredient missing)') AS ingredient, "
        "CASE WHEN nullif(trim(rxnorm_ingredient),'') IS NOT NULL THEN 'ingredient' WHEN nullif(trim(drug_name),'') IS NOT NULL "
        "THEN 'recorded drug name' ELSE 'missing' END AS name_source FROM scoped_fills WHERE fill_date BETWEEN :exposure_from AND :exposure_to "
        "AND drug_class IN (SELECT value FROM json_each(:requested_classes))) ")
    label+=' Selected classes '+', '.join(classes)+', fill dates '+period[0]+' through '+period[1]+'.'
    total=bound_evidence.packet(db,label,prefix+'SELECT count(DISTINCT fill_id) AS matched_fills, '
        'count(DISTINCT patient_id) AS distinct_exposed_people FROM exposures',params)
    tables=[total]
    if re.search(r'\bingredients?\b',question,re.I):
        tables.append(bound_evidence.packet(db,'Observed ingredient, falling back to the charted drug name when that field is missing.',
            prefix+'SELECT ingredient,group_concat(DISTINCT name_source) AS name_sources,count(DISTINCT fill_id) AS fills, '
            'count(DISTINCT patient_id) AS people FROM exposures GROUP BY ingredient ORDER BY fills DESC,ingredient',params))
        matched,people=total['rows'][0]
        parts=[f"Across the matched {', '.join(classes)} dispensings, there were {matched} fills and {people} distinct people. "
               +label+" The full grouping uses the recorded drug name where the standardized ingredient is unavailable. "
               "A person can occur in more than one group."]
        for name,basis,count,persons in tables[-1]['rows']:
            parts.append(f"{name} ({basis}): {count} fills, {persons} distinct people.")
        total['computed_report']=' '.join(parts)
    if 'panel_fill' in population.relations and len(classes)==2 and re.search(r'\boverlap\w*\b',question,re.I):
        params.update(class_a=classes[0],class_b=classes[1])
        pairs=('WITH panel_people AS ('+population.relations['panel_people']+'), f AS ('+source+'), pairs AS ('
            'SELECT a.patient_id,a.fill_id AS a_id,b.fill_id AS b_id,a.fill_date AS a_start,a.supply_end AS a_end,'
            'b.fill_date AS b_start,b.supply_end AS b_end FROM f a JOIN f b ON b.patient_id=a.patient_id '
            'AND a.drug_class=:class_a AND b.drug_class=:class_b WHERE a.fill_date BETWEEN :exposure_from AND :exposure_to '
            'AND b.fill_date BETWEEN :exposure_from AND :exposure_to) ')
        missing='a_end IS NULL OR b_end IS NULL'
        overlap='a_end IS NOT NULL AND b_end IS NOT NULL AND a_start<=b_end AND b_start<=a_end'
        tables.append(bound_evidence.packet(db,'Patients with both named classes dispensed in the interval, count of overlapping pairs, '
            'and people with at least one indeterminate pair. The dates describe supply. Actual ingestion is unknown.',
            pairs+'SELECT count(DISTINCT patient_id) AS people_with_both_classes,count(CASE WHEN '+overlap+
            ' THEN 1 END) AS overlapping_pairs,count(DISTINCT CASE WHEN '+missing+
            ' THEN patient_id END) AS people_with_an_indeterminate_pair FROM pairs',params))
        tables.append(bound_evidence.packet(db,'Recorded fill and supply-end dates for overlapping pairs of '+classes[0]+' and '+classes[1]+'.',
            pairs+'SELECT * FROM pairs WHERE '+overlap+' ORDER BY patient_id,a_start,b_start,a_id,b_id',params))
        if tables[-2]['rows'][0][0]==0:
            source=f"From {period[0]} through {period[1]}, no patient on this panel had a recorded dispensing in both {classes[0]} and {classes[1]}."
            total['computed_report']=(source+" There were zero overlapping supply pairs and zero patients whose overlap could not be assessed because a supply end was missing. "
                "There are no pair dates to list. Supply dates alone cannot establish whether a patient took the medicines.")
            if re.search(r'\b(?:for|among|in) (?:these|those|such) patients\b',question,re.I):
                total['computed_report']+=" The requested review for those patients has an empty population, so there is no patient-specific note or reason to report for that group."

    for table in tables:
        table.update(input_only=True,verified_source_section=True)
    if total['rows']==[(0,0)] or total['rows']==[[0,0]]:
        total['source']+=' No patient had that exposure. Each patient count restricted to a subset of those exposed is zero. Independent source facts need their own evidence.'
    return tables


def payer_feed_coverage(question, db):
    """Separate source coverage from a question's historical service-period result."""
    from . import source_catalog
    from ..clinical.patient_ids import NAMED_FORMAT
    if (not re.search(r'\b(?:latest|most recent)\b[^?!.;]{0,100}\b(?:in|across|on) (?:the |this )?(?:data|feed|source|warehouse)\b',question,re.I)
            or not re.search(r'\b(?:received|available|availability)\b',question,re.I)
            or NAMED_FORMAT.search(question)
            or re.search(r'\b(?:panel|patients?|attributed|assigned|practice|clinician|hospital|facility|pharmacy|denied|voided|reversed)\b',question,re.I)):
        return []
    payer=source_catalog.named_claim_payer(question,db)
    if not payer:
        return []
    present={c[1] for c in db.execute('PRAGMA table_info(payer_claim)')}
    fields=[c for c in ('service_from','service_to','claim_received_date','first_available_date','last_available_date') if c in present]
    if not fields:
        return []
    query='SELECT '+','.join('max('+f+') AS latest_'+f for f in fields)+' FROM payer_claim WHERE payer_id=:payer'
    title='Latest source dates for '+payer+' across all service periods'
    if re.search(r'\bcounted\b',question,re.I) and re.search(r'\bfinal[- ]paid\b',question,re.I):
        if not {'counts_in_metrics','final_status'}<=present:
            return []
        query+=" AND counts_in_metrics=1 AND lower(final_status)='paid'"
        title+=' on counted, final-paid claims'
        if re.search(r'\bcurrent\b',question,re.I) and 'version_status' in present:
            query+=" AND version_status='current'"
            title+=' in their current version'
    table=bound_evidence.packet(db,title,query,{'payer':payer})
    table.update(input_only=True,verified_source_section=True)
    return [table]


def replacement_evidence(question,db):
    """Follow a corrected measurement to its original-person replacement before counting any threshold crossing."""
    from . import chart_packets
    if not re.search(r'\breplace(?:d|ment)s?\b',question,re.I) or not re.search(r'\battributed\b',question,re.I):
        return []
    if not re.search(r'\b(?:collection|specimen|measurement) month\b',question,re.I):
        return []
    payers=aco.observed_payers(question,db)
    concepts=chart_packets.measurements(question)
    period=scoped_analytics.calendar_period(question)
    if len(payers)!=1 or len(concepts)!=1 or not period:
        return []
    cutoff=re.search(r'\bcross(?:ed|ing)?\s+(?:the\s+)?(\d+(?:\.\d+)?)\b',question,re.I)
    fields={r[1] for r in db.execute('pragma table_info(measurement)')}
    if not {'record_id','patient_id','concept','value','unit','event_date','available_date','correction_link_issue',
            'superseded_by_record_id','excluded_reason','result_current','result_status','value_censor'}<=fields:
        return []
    params={'payer':payers[0],'concept':concepts[0],'first':period[0],'last':period[1]}
    sql="""WITH originals AS (SELECT m.* FROM measurement m WHERE m.concept=:concept AND event_date BETWEEN :first AND :last
        AND m.superseded_by_record_id IS NOT NULL AND EXISTS(SELECT 1 FROM member_month a
        WHERE a.patient_id=m.patient_id AND a.payer_id=:payer AND a.month=substr(m.event_date,1,7))),
        pairs AS (SELECT o.record_id,o.patient_id,o.value old_value,o.unit old_unit,r.value new_value,r.unit new_unit,
        o.value_censor old_censor,r.value_censor new_censor,o.correction_link_issue orig_issue,r.correction_link_issue new_issue,
        CASE WHEN r.record_id IS NULL THEN 'missing'
             WHEN r.concept=o.concept AND r.result_current=1 AND lower(r.result_status) IN ('amended','corrected','final')
                  AND r.excluded_reason IS NULL THEN 'usable' ELSE 'unusable' END state,
        r.available_date<o.available_date early FROM originals o LEFT JOIN measurement r
        ON r.patient_id=o.patient_id AND r.record_id=o.superseded_by_record_id) """
    result=bound_evidence.packet(db,'Original measurements replaced under the requested payer in their collection month. '
             'Join to received replacement by original link and patient. Flag a source issue and an earlier receipt separately. '
             'Use the observed current usable replacement for current measures; retain both versions for audit.',
             sql+"""SELECT count(*) linked_originals,count(CASE WHEN state='usable' THEN 1 END) usable,
             count(CASE WHEN state='missing' THEN 1 END) missing,count(CASE WHEN state='unusable' THEN 1 END) present_unusable,
             count(CASE WHEN coalesce(orig_issue,'') NOT IN ('','0') OR coalesce(new_issue,'') NOT IN ('','0') THEN 1 END) link_flagged,
             count(CASE WHEN early THEN 1 END) replacement_received_earlier,
             count(CASE WHEN early OR coalesce(orig_issue,'') NOT IN ('','0') OR coalesce(new_issue,'') NOT IN ('','0') THEN 1 END) flagged_or_earlier
             FROM pairs""",params)
    result.update(verified_source_section=True,input_only=True)
    output=[result]
    if cutoff:
        comparison=bound_evidence.packet(db,'Usable numeric pairs at the supplied threshold, by recorded units. '
                 'Compare only the same unit with no censor flags. Below versus at-or-above uses the supplied threshold.',
                 sql+""", counted AS (SELECT *,CASE WHEN old_value<:threshold AND new_value>=:threshold THEN 'up'
                    WHEN old_value>=:threshold AND new_value<:threshold THEN 'down' ELSE 'same side' END direction
                    FROM pairs WHERE state='usable' AND typeof(old_value) IN ('integer','real') AND typeof(new_value) IN ('integer','real')
                    AND nullif(trim(old_unit),'') IS NOT NULL AND old_unit=new_unit
                    AND coalesce(old_censor,'') IN ('','=') AND coalesce(new_censor,'') IN ('','='))
                    SELECT old_unit AS unit,count(*) numeric_pairs,
                    count(CASE WHEN direction='up' THEN 1 END) crossed_up,count(DISTINCT CASE WHEN direction='up' THEN patient_id END) people_up,
                    count(CASE WHEN direction='down' THEN 1 END) crossed_down,count(DISTINCT CASE WHEN direction='down' THEN patient_id END) people_down,
                    count(CASE WHEN direction<>'same side' THEN 1 END) crossed_either,count(DISTINCT CASE WHEN direction<>'same side' THEN patient_id END) people_either
                    FROM counted GROUP BY old_unit ORDER BY old_unit""",{**params,'threshold':float(cutoff[1])})
        comparison.update(verified_source_section=True,input_only=True)
        output.append(comparison)
    before=bound_evidence.packet(db,'All original collected results in the same payer-month population before requiring a replacement link. '
             'These units describe the source population. A unit absent in the qualifying pairs is never implied to have occurred in those pairs.',
             """SELECT m.unit AS source_unit,m.unit_canonical AS normalized_unit,count(*) AS measurement_rows,
             count(DISTINCT m.patient_id) AS people FROM measurement m WHERE m.concept=:concept
             AND m.event_date BETWEEN :first AND :last AND EXISTS(SELECT 1 FROM member_month a WHERE a.patient_id=m.patient_id
             AND a.payer_id=:payer AND a.month=substr(m.event_date,1,7)) GROUP BY m.unit,m.unit_canonical ORDER BY m.unit,m.unit_canonical""",params) if 'unit_canonical' in fields else None
    if before:
        before.update(verified_source_section=True,input_only=True)
        output.append(before)
    if result['rows'] and not result['rows'][0][0]:
        report=(f"No {params['concept']} result with a replacement link was observed among people attributed to {params['payer']} "
                f"in the collection month from {params['first']} through {params['last']}. Usable replacements, missing replacements, "
                "unusable replacements, source-flagged links and earlier replacement receipts each numbered zero.")
        if cutoff:
            report+=f" Zero results and zero people crossed {cutoff[1]} in either direction. No paired unit was observed."
        if before and before['rows']:
            units=', '.join(sorted({str(r[0]) for r in before['rows'] if r[0]}))
            normalized=', '.join(sorted({str(r[1]) for r in before['rows'] if r[1]}))
            if units:report+=' The source results before applying the replacement requirement used '+units+'.'
            if normalized and normalized!=units:report+=' The normalized source units were '+normalized+'.'
        result['computed_report']=report+' When following a correction, count only a linked, eligible current replacement once. Retain the original for provenance.'
    return output


def stay_assay_inventory(question,population,db):
    """Count the observed assay across stays and expose all recorded alternatives, including uncoded names."""
    if not {'index_measurements','index_discharges'} <= population.relations.keys():
        return []
    match=re.search(r'\bany ([a-z][a-z0-9 -]{0,40}?) (?:result|specimen|measurement)s?\b',question,re.I)
    if not match or not re.search(r'during (?:the|each|their) (?:stay|admission)|in.stay',question,re.I):
        return []
    term=' '.join(match[1].casefold().split())
    normalized="(lower(trim(name))=:assay OR lower(replace(concept,'_',' '))=:assay)"
    # Only adopt an unambiguous received label or canonical concept. The complete
    # inventory remains available through the population query for other wording.
    if not db.execute('SELECT 1 FROM measurement WHERE '+normalized+' LIMIT 1',{'assay':term}).fetchone():
        return []
    params={**population.params,'assay':term}
    sql=("WITH idx AS ("+population.relations['index_discharges']+"""), observations AS (
        SELECT i.index_id,m.name,m.concept,m.record_id FROM idx i JOIN measurement m
        ON m.patient_id=i.patient_id AND m.event_date BETWEEN i.start_date AND i.end_date)
        """)
    counts=bound_evidence.packet(db,'Result presence across complete inpatient windows',
        sql+"SELECT (SELECT count(*) FROM idx) AS total_stays,count(DISTINCT index_id) AS stays_with_any_measurement,"
            +"count(DISTINCT CASE WHEN "+normalized+" THEN index_id END) AS stays_with_named_assay FROM observations",params)
    inventory=bound_evidence.packet(db,'Every observed result name across those stay windows',
        sql+"SELECT name,concept,count(DISTINCT record_id) AS result_records,count(DISTINCT index_id) AS stays "
            "FROM observations GROUP BY name,concept ORDER BY name,concept",params)
    total,with_any,matched=counts['rows'][0]
    for table in (counts,inventory):table['verified_source_section']=True
    counts['computed_report']=(f"Using the recorded discharge date, {matched} of {total} qualifying stays had a {term} "
        f"measurement recorded between admission and discharge, inclusive. {with_any} had any recorded measurement. "
        "The accompanying table lists every result label received for those windows. The records alone cannot establish "
        "whether a test was ordered or performed elsewhere, or whether the clinical response was appropriate.")
    return [counts,inventory]


def panel_result_versions(question, population, db):
    """Resolve received revisions within the named panel before interpreting changes in value."""
    from . import chart_packets
    roster = population.relations.get('panel_people')
    if not roster or not re.search(r'\bversions?|\bcorrect(?:ed|ions?)\b', question, re.I):
        return []
    concepts = chart_packets.measurements(question)
    period = scoped_analytics.calendar_period(question)
    fields = {r[1] for r in db.execute('PRAGMA table_info(measurement)')}
    if not period or not concepts or not {'patient_id','concept','event_date','event_time','record_id',
            'available_date','recorded_date','superseded_by_record_id','result_current','result_status','unit','value'} <= fields:
        return []
    params = dict(population.params, start=period[0], end=period[1], measures=json.dumps(concepts))
    sql = """WITH panel AS ("""+roster+"""), observed AS (
        SELECT m.* FROM measurement m JOIN panel p ON p.patient_id=m.patient_id
        WHERE m.event_date BETWEEN :start AND :end AND m.concept IN (SELECT value FROM json_each(:measures))),
        groups AS (
        SELECT patient_id,concept,event_date,event_time, count(*) AS received_rows,
               count(superseded_by_record_id) AS replacement_links
        FROM observed GROUP BY patient_id,concept,event_date,event_time) """
    counts = bound_evidence.packet(db,'Received measurements in the named panel and collection period. '
        'Repeated collection timestamps without an explicit replacement link are ambiguous. A link with no same-collection '
        'sibling is reported separately. The record ID does not determine the first or last version.',sql+"""
        SELECT count(*) AS collection_groups, count(CASE WHEN received_rows>1 AND replacement_links>0 THEN 1 END) AS revised_groups,
          count(DISTINCT CASE WHEN received_rows>1 AND replacement_links>0 THEN patient_id END) AS people_with_revised_groups,
          count(CASE WHEN received_rows>1 AND replacement_links=0 THEN 1 END) AS same_time_unlinked_groups,
          count(CASE WHEN received_rows=1 AND replacement_links>0 THEN 1 END) AS single_row_with_link
        FROM groups""",params)
    versions = bound_evidence.packet(db,'All received rows in multi-row collections with an explicit replacement link. '
        'Compare received availability date and recorded date. Tied or missing clocks do not prove a version order.',sql+"""
        SELECT o.patient_id,o.concept,o.event_date,o.event_time,o.record_id,o.available_date,o.recorded_date,
            o.value,o.unit,o.result_current,o.result_status,o.superseded_by_record_id
        FROM observed o JOIN groups g ON o.patient_id=g.patient_id AND o.concept=g.concept
            AND o.event_date=g.event_date AND o.event_time IS g.event_time
        WHERE g.received_rows>1 AND g.replacement_links>0
        ORDER BY o.patient_id,o.concept,o.event_date,o.event_time,o.available_date,o.recorded_date""",params)
    return [counts,versions]


def panel_measurement_coverage(question,population,db):
    """Scope receipt coverage to the same roster before applying finality or value criteria."""
    from . import chart_packets, scoped_analytics
    roster = population.relations.get('panel_people')
    # A diagnosis cutoff and the measurement interval can have different clocks.
    years=set(re.findall(r'\b(?:collected|measured|tested) (?:in|during) ((?:19|20)\d{2})(?=\s*[,.;?(]|\s*$)',question,re.I))
    if len(years)==1:
        year=years.pop()
        period=(year+'-01-01',year+'-12-31')
    else:
        period=scoped_analytics.calendar_period(question)
    concepts = chart_packets.measurements(question)
    if not roster or not period or not concepts:
        return []
    params = {**population.params,'coverage_start':period[0],'coverage_end':period[1],
              'coverage_concepts':json.dumps(concepts)}
    sql = """WITH panel AS ("""+roster+"""), concepts AS (SELECT value AS concept FROM json_each(:coverage_concepts)),
        measured AS (SELECT m.*, CASE WHEN m.result_current=1 AND m.excluded_reason IS NULL
            AND LOWER(m.result_status) IN ('final','corrected','amended') THEN 1 ELSE 0 END AS final_in_scope
          FROM measurement m JOIN panel p ON p.patient_id=m.patient_id
          WHERE m.event_date BETWEEN :coverage_start AND :coverage_end AND m.concept IN (SELECT concept FROM concepts))
        SELECT c.concept,(SELECT COUNT(DISTINCT patient_id) FROM panel) AS assigned_panel_people,
          COUNT(m.patient_id) AS recorded_measurements, COUNT(DISTINCT m.patient_id) AS people_with_any_recorded_measurement,
          COUNT(DISTINCT CASE WHEN m.final_in_scope=1 THEN m.patient_id END) AS people_with_current_final_measurement,
          COUNT(CASE WHEN m.final_in_scope=1 AND m.value_canonical IS NOT NULL THEN 1 END) AS numeric_current_final_measurements,
          GROUP_CONCAT(DISTINCT m.unit) AS recorded_units,GROUP_CONCAT(DISTINCT m.unit_canonical) AS canonical_units
        FROM concepts c LEFT JOIN measured m ON m.concept=c.concept GROUP BY c.concept ORDER BY c.concept"""
    item=bound_evidence.packet(db,'Recorded and current-final measurements in the assigned panel, '+period[0]+' through '+period[1]+
        '. Counts of people with any record include measurements with unknown status. Current-final counts apply the separate status and currency conditions. Units come from those same panel records.',sql,params)
    return [item]


def paired_episode_measurements(question,population,db):
    """Compare the boundary observations inside and after each qualifying episode."""
    from . import chart_packets
    if 'index_discharges' not in population.relations:
        return []
    text=question.casefold()
    before=re.search(r'\blast (?:usable |final |recorded )?[\w -]{1,45} (?:during|in) (?:the |each )?(?:stay|admission)\b',text)
    after=re.search(r'\bfirst (?:usable |final |recorded )?[\w -]{1,45} in days? (\d{1,3})[-–](\d{1,3}) after discharge\b',text)
    concepts=set(chart_packets.measurements(question))
    if not before or not after or len(concepts)!=1 or not 1<=int(after[1])<=int(after[2]):
        return []
    if not all(re.search(r'\b'+word+r'\b',text) for word in ('final','current')):
        return []
    required={'record_id','patient_id','event_date','concept','unit','value','value_censor','result_current','result_status','excluded_reason'}
    if not required<={r[1] for r in db.execute('PRAGMA table_info(measurement)')}:
        return []
    params={**population.params,'measure':next(iter(concepts)),'lo':'+'+after[1]+' days','hi':'+'+after[2]+' days'}
    source='WITH idx AS ('+population.relations['index_discharges']+"""), observations AS (
        SELECT i.index_id,m.event_date,m.value,m.unit,m.value_censor,
        CASE WHEN m.event_date BETWEEN i.start_date AND i.end_date THEN 'during'
             WHEN m.event_date BETWEEN date(i.end_date,:lo) AND date(i.end_date,:hi) THEN 'after' END phase
        FROM idx i JOIN measurement m ON m.patient_id=i.patient_id AND m.concept=:measure
        AND m.event_date BETWEEN i.start_date AND date(i.end_date,:hi)
        WHERE m.result_current=1 AND m.excluded_reason IS NULL AND lower(m.result_status) IN ('final','amended','corrected')),
        boundaries AS (SELECT index_id,phase,
            CASE WHEN phase='during' THEN max(event_date) ELSE min(event_date) END event_date
            FROM observations WHERE phase IS NOT NULL GROUP BY index_id,phase),
        chosen AS (SELECT o.* FROM observations o JOIN boundaries b USING(index_id,phase,event_date)),
        readings AS (SELECT index_id,phase,min(value) value,min(unit) unit,
            max(CASE WHEN value IS NULL OR nullif(trim(unit),'') IS NULL OR coalesce(value_censor,'') NOT IN ('','=') THEN 1 ELSE 0 END)=0
                AND count(DISTINCT value)=1 AND count(DISTINCT unit)=1 AS comparable FROM chosen GROUP BY index_id,phase),
        paired AS (SELECT i.index_id,
            CASE WHEN a.index_id IS NULL THEN 'no in-stay result' WHEN b.index_id IS NULL THEN 'no subsequent result'
                 WHEN NOT a.comparable OR NOT b.comparable OR a.unit<>b.unit THEN 'cannot compare'
                 WHEN b.value<a.value THEN 'lower' WHEN b.value>a.value THEN 'higher' ELSE 'same' END change
            FROM idx i LEFT JOIN readings a ON a.index_id=i.index_id AND a.phase='during'
            LEFT JOIN readings b ON b.index_id=i.index_id AND b.phase='after') """
    counts=bound_evidence.packet(db,'All eligible discharges, with the requested in-stay and post-discharge observations for '+
                params['measure']+'. Missing, conflicting, censored and incompatible results retain distinct meanings. '
                'This is a comparison of recorded results within the observed care, without an inference of causation.',
                source+"""SELECT count(*) AS total_discharges,
                count(CASE WHEN change='lower' THEN 1 END) AS lower,
                count(CASE WHEN change='higher' THEN 1 END) AS higher,count(CASE WHEN change='same' THEN 1 END) AS same,
                count(CASE WHEN change='no in-stay result' THEN 1 END) AS no_in_stay,
                count(CASE WHEN change='no subsequent result' THEN 1 END) AS no_followup,
                count(CASE WHEN change='cannot compare' THEN 1 END) AS cannot_compare,
                (SELECT group_concat(unit,' | ') FROM (SELECT DISTINCT unit FROM chosen WHERE unit IS NOT NULL ORDER BY unit)) AS observed_units
                FROM paired""",params)
    if sum(counts['rows'][0][1:7])!=counts['rows'][0][0]:
        raise ValueError('Each eligible discharge must enter exactly one measurement category.')
    counts.update(verified_source_section=True,input_only=True,handoff_summary=True)
    return [counts]


def discharge_rates(question,population,db):
    """Calculate event numerators and person-time independently at the requested grain."""
    text=question.casefold()
    if not re.search(r'person[- ]months?|member[- ]months?',text) or not re.search(r'discharg',text):
        return []
    params=dict(population.params)
    payers=[v for k,v in params.items() if re.fullmatch(r'payer\d*',k)]
    if not payers or not {'first_month','last_month'}<=params.keys():
        return []
    begin,end=params['first_month'],params['last_month']
    quarters=[f'{year}-Q{q}' for year in range(int(begin[:4]),int(end[:4])+1) for q in range(1,5)
              if f'{year}-{3*q:02}' >= begin and f'{year}-{3*q-2:02}'<=end]
    params.update(programs=json.dumps(payers),quarters=json.dumps(quarters))
    # Only an explicit principal code can narrow this general episode table.
    codes=sorted(set(x.upper() for x in re.findall(r'\b([A-Z][0-9]{2}(?:\.[A-Z0-9]+)?)\b',question,re.I)))
    if codes and not re.search(r'\bprincipal\b',text):
        return []
    for i,code in enumerate(codes):
        params['prefix'+str(i)]=code
    icd=' AND ('+' OR '.join(f'substr(upper(principal_icd10),1,length(:prefix{i}))=:prefix{i}' for i in range(len(codes)))+')' if codes else ''
    quarter="substr(attribution_month,1,4)||'-Q'||(1+(cast(substr(attribution_month,6,2) AS integer)-1)/3)"
    scope=population.relations
    sql=f"""WITH roster AS ({scope['monthly_roster']}),discharged AS ({scope['monthly_discharged_stay']}),
        expected AS (SELECT p.value AS payer,q.value AS quarter FROM json_each(:programs) p CROSS JOIN json_each(:quarters) q),
        denominator AS (SELECT attribution_payer_id payer,{quarter} quarter,count(*) person_months
        FROM roster GROUP BY 1,2),outcome AS (SELECT attribution_payer_id payer,{quarter} quarter,
        count(DISTINCT visit_group_id) discharges,count(DISTINCT patient_id) people FROM discharged WHERE 1=1 {icd} GROUP BY 1,2)
        SELECT e.payer,e.quarter,coalesce(d.person_months,0) AS attributed_person_months,
        coalesce(o.discharges,0) AS known_inpatient_discharges,coalesce(o.people,0) AS distinct_discharged_people,
        round(1000.0*coalesce(o.discharges,0)/nullif(d.person_months,0),3) AS discharges_per_1000_person_months
        FROM expected e LEFT JOIN denominator d ON d.payer=e.payer AND d.quarter=e.quarter
        LEFT JOIN outcome o ON o.payer=e.payer AND o.quarter=e.quarter ORDER BY e.payer,e.quarter"""
    if len(payers)*len(quarters)>160:
        return []
    output=bound_evidence.packet(db,'Quarterly known inpatient discharges by program, with distinct patients and '
                                'independently counted patient-months of enrollment. Payer matches the discharge month. '
                                +'Principal-code prefixes: '+(', '.join(codes) if codes else 'all diagnoses')+'.',sql,params)
    if len(output['rows'])!=len(payers)*len(quarters):
        return []
    output.update(verified_source_section=True,handoff_summary=True,input_only=True,
                  attribution_scope={'payers':payers,'clock':'discharge month','start':begin,'end':end})
    result=[output]
    if re.search(r'unknown|no known discharge|without (?:a |known )?discharge|missing discharge',text) and 'monthly_started_visit_group' in scope:
        unknown=bound_evidence.packet(db,'Inpatient episodes starting during the period whose discharge is unconfirmed. '
                   'Payer attribution uses the start month because the discharge month is unknown.',
                   f"""WITH starts AS ({scope['monthly_started_visit_group']})
                   SELECT p.value AS payer,count(DISTINCT s.visit_group_id) AS stays_without_known_discharge
                   FROM json_each(:programs) p LEFT JOIN (SELECT * FROM starts WHERE has_inpatient=1
                   AND (discharge_known IS NOT 1 OR end_date IS NULL) {icd}) s
                   ON s.attribution_payer_id=p.value GROUP BY p.value ORDER BY p.value""",params)
        unknown.update(input_only=True,verified_source_section=True)
        result.append(unknown)
    columns=output['columns']
    summaries=[]
    for payer in payers:
        rows=[dict(zip(columns,r)) for r in output['rows'] if r[0]==payer]
        details=[f"{r['quarter']} {r['known_inpatient_discharges']} discharges, {r['distinct_discharged_people']} people, "
                 f"{r['attributed_person_months']} person-months, rate {r[columns[-1]] if r[columns[-1]] is not None else 'undefined'}"
                 for r in rows]
        rates=[r[columns[-1]] for r in rows]
        trend=''
        if len(rates)>1 and all(v is not None for v in rates):
            direction='lower' if rates[-1]<rates[0] else 'higher' if rates[-1]>rates[0] else 'the same'
            trend=f" The final observed rate was {direction} compared with the first quarter."
            if min(rates)<max(rates) and not (rates==sorted(rates) or rates==sorted(rates,reverse=True)):
                trend+=' The intervening quarters fluctuated.'
        summaries.append('For '+payer+', rates are per 1,000 attributed person-months. '+ '. '.join(details)+'.'+trend)
    if len(result)>1:
        summaries.extend(f"{payer} had {count} inpatient starts in the period without a known discharge." for payer,count in result[1]['rows'])
    if 'visit_source_coverage' in scope:
        coverage=bound_evidence.packet(db,'Source-wide inpatient start and end dates across every payer and reporting year, '
                            'with the dated end restricted to a known inpatient discharge.',
                            """SELECT max(start_date) AS latest_inpatient_start,
                                max(CASE WHEN discharge_known=1 THEN end_date END) AS latest_known_inpatient_end
                                FROM visit_group WHERE has_inpatient=1""",{})
        coverage.update(input_only=True,verified_source_section=True)
        result.append(coverage)
        start_day,end_day=coverage['rows'][0]
        summaries.append(f"Across all inpatient stays, the latest start is {start_day or 'unknown'} and the latest known discharge is {end_day or 'unknown'}.")
        attribution=bound_evidence.packet(db,'Latest available attribution month in each requested program, across all years.',
                 """SELECT payer_id,max(month) AS latest_attribution_month FROM member_month
                    WHERE payer_id IN (SELECT value FROM json_each(:programs)) GROUP BY payer_id ORDER BY payer_id""",
                 {'programs':params['programs']})
        attribution.update(input_only=True,verified_source_section=True)
        result.append(attribution)
        for payer,last_month in attribution['rows']:
            summaries.append(f"The latest attribution month for {payer} is {last_month}.")
            if end_day and last_month>=end and end_day[:7]>end:
                summaries.append(f"The {payer} attribution and inpatient feeds extend through the final reporting quarter. "
                                 "Its observed rate can be compared, with uncertainty from small counts and unobserved external care.")
    output['computed_report']=' '.join(summaries)
    return result


def monthly_member_scope(question, db, payer, period):
    """Expose a month-grain roster and its event-clock joins for longitudinal analytics."""
    if not re.search(r'\beach month|\bper month|\bmonthly|\bmonth.by.month|\bby month|\bquarter(?:s|ly)?\b|\bannually\b|\bby year\b|\b(?:in|during) (?:the |each )?month of (?:the |each |their )?(?:fill|dispensing|visit|claim|measurement)\b',question,re.I):
        return None
    text=question.casefold()
    payers=[payer] if isinstance(payer,str) else list(payer)
    params={'first_month':period[0][:7],'last_month':period[1][:7]}
    payer_params={'payer':payers[0]} if len(payers)==1 else {f'payer{i}':v for i,v in enumerate(payers)}
    params.update(payer_params)
    marks=','.join(':'+name for name in payer_params)
    where=f'attribution_payer_id IN ({marks}) AND attribution_month BETWEEN :first_month AND :last_month'
    title=f"Attribution to {', '.join(payers)} from {params['first_month']} through {params['last_month']}, resolved per person in each payer's event month."
    relations={'monthly_roster':'SELECT patient_id,attribution_month,attribution_payer_id FROM ask_member_period WHERE '+where}
    schema={'monthly_roster':'One person-month per patient_id, attribution_payer_id and attribution_month. Includes members without events. Group denominators by payer and requested period before joining results.'}
    start_clock = bool(re.search(r'\b(?:start(?:ed|s)?|began|arrival|admission month|admitted)\b',text))
    discharge_clock = bool(re.search(r'\bdischarg\w*\b',text))
    patterns={'ask_member_started_visit_group':r'visit|admission|inpatient|\bed\b|emergency|observation|hospitaliz',
              'ask_member_discharged_stay':r'inpatient|discharg|hospitaliz','ask_member_medical_claim':r'claim|spend|paid',
              'ask_member_pharmacy_claim':r'pharmacy claim','ask_member_dispensing':r'fill|dispens',
              'ask_member_measurement':r'measur|specimen|laboratory|\blabs?\b','ask_member_visit':r'visit|encounter'}
    for name,pattern in patterns.items():
        if not re.search(pattern,text):
            continue
        if name=='ask_member_discharged_stay' and start_clock and not discharge_clock:
            continue
        cols=[row[1] for row in db.execute(f'PRAGMA table_info("{name}")')
              if row[1] not in ('payload','text')]
        if not cols:
            continue
        alias=name.replace('ask_member_','monthly_')
        relations[alias]='SELECT '+','.join(cols)+' FROM '+name+' WHERE '+where
        schema[alias]=', '.join(cols)+'. Each event already linked by patient and event month to this payer roster. Count events and people separately. Group before joining to roster denominators.'
        if name=='ask_member_started_visit_group':
            schema[alias]+=' One grouped episode per visit_group_id; membership uses its start month. Includes ED-only, observation and inpatient episodes. For ED episodes use has_ed and classify the two disposition flags without inferring avoidability.'
        elif name=='ask_member_discharged_stay':
            schema[alias]+=' Only known inpatient discharges, matched to their discharge month. ED-only visits are outside this relation.'
        elif name=='ask_member_visit':
            schema[alias]+=' One source encounter row, not necessarily one grouped ED or inpatient episode.'
    if len(relations)==1:
        return None
    if 'monthly_medical_claim' in relations and re.search(r'latest|last available|most recent|run.out',text):
        present={c[1] for c in db.execute('PRAGMA table_info(payer_claim)')}
        clocks=[c for c in ('service_from','claim_received_date','last_available_date') if c in present]
        if clocks:
            coverage='SELECT payer_id,'+','.join('MAX('+c+') AS latest_'+c for c in clocks)+f' FROM payer_claim WHERE payer_id IN ({marks})'
            if all(word in text for word in ('counted','final','paid')):
                coverage+=" AND counts_in_metrics=1 AND lower(final_status)='paid'"
                if 'current' in text:
                    coverage+=" AND version_status='current'"
            relations['claim_source_coverage']=coverage+' GROUP BY payer_id'
            schema['claim_source_coverage']='Single source-wide row for this payer, across all service months: '+', '.join('latest_'+c for c in clocks)+'. Use these clocks for claims run-out, not the last member month, payment date or file modification date.'
    if re.search(r'(?:latest|most recent|last recorded) (?:visit date|stay start|stay end|inpatient start)|last quarter.{0,25}(?:reliable|complete)',text) and db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='visit_group'").fetchone():
        relations['visit_source_coverage']='SELECT MAX(date(coalesce(end_date,start_date))) AS latest_visit_date,MAX(start_date) AS latest_start_date,MAX(end_date) AS latest_end_date FROM visit_group'
        schema['visit_source_coverage']='One source-wide row across every registered visit group, independent of roster and study dates. Use the correct start or end clock. A latest source date does not guarantee complete reporting.'
    base=bound_evidence.packet(db,title,'SELECT count(*) AS eligible_patient_months,count(DISTINCT patient_id) AS eligible_people FROM ('+relations['monthly_roster']+')',params)
    limits='These counts reflect received records. Source dates do not guarantee complete capture of care elsewhere or that all events have been reported. Small monthly counts can fluctuate.'
    if 'claim_source_coverage' in relations:
        limits += (' Service, receipt and availability dates show how far the received claim feed extends. '
                   'The feed has no adjudication-completeness guarantee. Later months may still change. '
                   'Only use a numeric run-out threshold if the question or a registered source supplies one.')
    return Population(title,params,relations,schema,base,limits)


def named_panel_clinician(question,db):
    text=question.casefold()
    if not re.search(r'\bpanel\b|\bpatients (?:of|assigned to|empaneled)|\bpcp\b',text):
        return None
    tokens=sorted(set(re.findall(r'(?<![\w-])[\w]+(?:[-.][\w]+)*(?![\w-])',text)))
    if not tokens or len(tokens)>200:
        return None
    if not {'pcp_clinician_id','patient_id'} <= {r[1] for r in db.execute('PRAGMA table_info(patient)')}:
        return None
    marks=','.join('?' for _ in tokens)
    rows=db.execute('SELECT DISTINCT pcp_clinician_id FROM patient WHERE lower(pcp_clinician_id) IN ('+marks+')',tokens).fetchmany(2)
    return rows[0][0] if len(rows)==1 else None


def clinician_panel_scope(question,db):
    """Resolve an explicitly named PCP panel once and keep every clinical stream on that panel."""
    text=question.casefold()
    # A mention of the next clinic gives context. An explicit panel names the population.
    # An appointment filter still requires the schedule even if the clinician is named.
    dated_visits = re.search(r'\bappointments?|\btomorrow|\bnext day|\bscheduled|\b(?:seeing|seen|visit(?:ing)?) (?:in |at )?(?:my |the )?next clinic',text)
    explicit_roster = re.search(r'\bpanel (?:of|assigned to) (?:clinician |pcp )?[\w-]+',text)
    if dated_visits and re.match(r'\s*for (?:my|the|our) panel\b',text):
        # A later appointment can be a requested outcome of a defined panel.
        # It is not the denominator unless the request actually selects scheduled patients.
        outcome = re.search(r'\b(?:whether|and (?:whether|if)|how many (?:had|kept))\b',text)
        if outcome and outcome.start() < dated_visits.start():
            dated_visits = None
    if dated_visits or ('next clinic' in text and not explicit_roster):
        return None
    clinician=named_panel_clinician(question,db)
    if not clinician:
        return None
    params={'clinician':clinician}
    title='Patients assigned to primary care clinician '+clinician+' in the registered panel.'
    roster='SELECT DISTINCT patient_id FROM patient WHERE pcp_clinician_id=:clinician'
    relations={'panel_people':roster}
    schema={'panel_people':'Every assigned patient_id, including those with no matching clinical evidence.'}
    patterns={'condition':r'diagnos|problem list|\bICD|\b[A-Z][0-9]{2}',
              'fill':r'pharmacy|dispens|\bfill|medication|drug',
              'measurement':r'\blabs?\b|specimen|measurement|a1c|egfr|creatinine|blood pressure',
              'clinical_note':r'\bnotes?\b|documentation|original wording',
              'note_therapy_change':r'therapy change|titrati|documented reason',
              'therapy_barrier':r'barrier|not tolerat|intoleran',
              'visit_group':r'visit|admission|hospitaliz|discharge'}
    from . import chart_packets
    if chart_packets.measurements(question):
        patterns['measurement'] = r'.'
    if re.search(r'\b(?:prescri\w*|orders?|ordered)\b',text):
        patterns['prescription']=r'.'
    descriptions={'condition':'Use diagnosis_date or event_date for clinical onset and recorded_date for when entered. Any listed code and explicitly confirmed diagnoses are distinct populations.',
                  'prescription':'Prescriber order and its own first linked dispensing. Filter eligible orders by ordered_date. A fill of the same class alone does not establish the order was fulfilled.',
                  'fill':'Use fill_date and the recorded drug_class. A dispensing is an observed fill. It does not establish ingestion.'}
    for name,pattern in patterns.items():
        if not re.search(pattern,question,re.I):
            continue
        cols=[r[1] for r in db.execute(f'PRAGMA table_info("{name}")') if r[1] not in ('text','payload')]
        if 'patient_id' not in cols:
            continue
        alias='panel_'+name
        relations[alias]='SELECT '+','.join('s.'+c for c in cols)+' FROM '+name+' s JOIN panel_people p ON p.patient_id=s.patient_id'
        schema[alias]=', '.join(cols)+'. '+descriptions.get(name,'Use only the dates and filters requested.')
        if name=='condition' and (rule:=recorded_diagnosis_filter(question,cols,'s')):
            relations[alias]+=rule
            schema[alias]+=' This relation already restricts to documented EHR diagnoses and qualifying problem-list entries. A laboratory-derived condition alone does not establish this cohort.'
    base=bound_evidence.packet(db,title,'SELECT count(*) AS assigned_people FROM ('+roster+')',params)
    return Population(title,params,relations,schema,base,'')


def recorded_diagnosis_filter(question, fields, alias):
    """Bind an explicitly documented diagnosis to the warehouse's EHR evidence rule."""
    if 'is_diagnosis' not in fields or not re.search(r'\b(?:recorded|documented|charted|confirmed|ehr)\s+(?:[\w-]+\s+){0,3}diagnos(?:is|es)\b',question,re.I):
        return ''
    if re.search(r'claim.{0,25}diagnos|laboratory[- ](?:only|derived|evidence)|lab[- ](?:only|derived|evidence)|all (?:diagnosis )?(?:bases|sources)|suspect|rule[- ]out',question,re.I):
        return ''
    flag=alias+'.is_diagnosis'
    basis=f" OR ({flag} IS NULL AND {alias}.diagnosis_basis='ehr_problem_list')" if 'diagnosis_basis' in fields else ''
    return f' WHERE ({flag}=1{basis})'


def dispensing_observations(question,population,db):
    """Use the selected dispensing population for windows, status partitions and latest usable values."""
    concepts = population.requested_codes.get('concept',[])
    if len(concepts)!=1:
        return []
    params = {**population.params, 'measure':concepts[0]}
    if 'index_observations' in population.relations:
        window = re.search(r'\bwithin (\d{1,3}) (?:calendar )?days? (?:from|after|of|following)\b',question,re.I)
        if not window:
            return []
        params['days']=int(window[1])
        prefix='WITH eligible_members AS ('+population.relations['eligible_members']+'), obs AS ('+population.relations['index_observations']+')'
        sql=prefix+""", flags AS (
            SELECT p.patient_id, count(o.record_id) AS records,
                max(o.source_status='usable') AS usable,max(o.source_status='set_aside') AS excluded,
                max(o.source_status='unknown_status') AS unknown
            FROM eligible_members p LEFT JOIN obs o ON o.patient_id=p.patient_id AND o.concept=:measure
                AND o.days_from_index BETWEEN 0 AND :days GROUP BY p.patient_id),
            categories AS (SELECT CASE WHEN records=0 THEN 'absent' WHEN usable THEN 'usable'
                WHEN excluded THEN 'set_aside' WHEN unknown THEN 'unknown' ELSE 'other' END AS category FROM flags)
            SELECT count(*) AS eligible_people, count(*) FILTER(WHERE category='usable') AS usable,
                count(*) FILTER(WHERE category='set_aside') AS set_aside,
                count(*) FILTER(WHERE category='unknown') AS unknown_status,
                count(*) FILTER(WHERE category='other') AS other_unusable,
                count(*) FILTER(WHERE category='absent') AS no_record,
                (SELECT max(event_date) FROM measurement WHERE concept=:measure) AS latest_source_collection_date
            FROM categories"""
        packet=bound_evidence.packet(db,population.title,sql,params)
        total,usable,excluded,unknown,other,absent,last=packet['rows'][0]
        if sum([usable,excluded,unknown,other,absent])!=total:
            raise ValueError('Source-status groups do not partition the dispensing population.')
        packet['computed_report']=(f"{population.title} Of {total} people, {usable} had a usable {concepts[0]} result "
            f"from the dispensing date through day {params['days']}, inclusive. Among the remainder, {excluded} had a result set aside, "
            f"{unknown} had an unknown status, {other} had another unusable result, and {absent} had no recorded result in the window. "
            "People count once. When unusable categories overlap, set-aside takes precedence over unknown status. A usable result must "
            "be current, final, amended or corrected, with no exclusion. "
            + (f"The latest {concepts[0]} collection in the entire source is {last}." if last else "The source has no dated collection for this analyte."))
    elif {'member_final_labs','roster_fill_history'}<=population.relations.keys():
        text=question.casefold()
        if not re.search(r'\b(?:latest|most recent)\b',text):
            return []
        split=re.search(r'\b(?:below|under|less than) (\d+(?:\.\d+)?)\b',text)
        if not split or not re.search(re.escape(split[1])+r'\s*(?:or (?:above|higher|more)|and (?:above|over))',text):
            return []
        fill_range=re.search(r'\b(?:fill|dispens)\w*[^?.;]{0,55}?\b(?:between|from)\s+([^?.;]{2,85}?\b(?:19|20)\d\d)\b',text)
        classes=population.requested_codes.get('drug_class',[])
        if not fill_range or not classes:
            return []
        dates=sorted(bound_evidence.dates_in(fill_range[1])[0])
        if len(dates)!=2:
            return []
        # A different named reading month needs a different event relation.
        read_month=re.search(r'\b(?:latest|most recent)\s+('+bound_evidence.MONTH+r')\s+((?:19|20)\d\d)',text)
        if not read_month or f"{read_month[2]}-{bound_evidence.MONTHS[read_month[1]]:02}"!=params.get('month'):
            return []
        units=db.execute("SELECT DISTINCT coalesce(unit_canonical,unit) FROM measurement WHERE concept=:measure",params).fetchall()
        if len(units)!=1 or not units[0][0]:
            return []
        params.update(fill_start=dates[0],fill_end=dates[1],threshold=float(split[1]))
        for i,code in enumerate(classes):params['drug'+str(i)]=code
        marks=','.join(':drug'+str(i) for i in range(len(classes)))
        sql=('WITH eligible_members AS ('+population.relations['eligible_members']+'), fills AS ('+population.relations['roster_fill_history']+
             '), results AS ('+population.relations['member_final_labs']+'), people AS (SELECT DISTINCT patient_id FROM fills '
             'WHERE fill_date BETWEEN :fill_start AND :fill_end AND drug_class IN ('+marks+""")),
            ranked AS (SELECT r.patient_id,coalesce(value_canonical,value) AS value,
                dense_rank() OVER(PARTITION BY r.patient_id ORDER BY event_date DESC,coalesce(event_time,'') DESC) AS seq
                FROM results r JOIN people p ON p.patient_id=r.patient_id
                WHERE r.concept=:measure AND typeof(coalesce(value_canonical,value)) IN ('integer','real') AND value_censor IS NULL),
            counts AS (SELECT p.patient_id,CASE WHEN count(r.value)=0 THEN 'missing' WHEN max(r.value)<:threshold THEN 'below'
                WHEN min(r.value)>=:threshold THEN 'at_or_above' ELSE 'conflicting' END AS category
                FROM people p LEFT JOIN ranked r ON p.patient_id=r.patient_id AND r.seq=1 GROUP BY p.patient_id)
            SELECT count(*) AS eligible_people,count(*) FILTER(WHERE category='below') AS below,
                count(*) FILTER(WHERE category='at_or_above') AS at_or_above,
                count(*) FILTER(WHERE category='missing') AS no_usable_reading,
                count(*) FILTER(WHERE category='conflicting') AS conflicting_latest_readings,
                (SELECT CASE WHEN count(DISTINCT coalesce(unit_canonical,unit))=1
                      THEN min(coalesce(unit_canonical,unit)) END FROM measurement WHERE concept=:measure) AS source_unit,
                :threshold AS threshold_in_source_unit FROM counts""")
        packet=bound_evidence.packet(db,population.title,sql,params)
        total,below,above,missing,conflicting,observed_unit,threshold=packet['rows'][0]
        if sum([below,above,missing,conflicting])!=total:
            raise ValueError('Latest-result groups do not partition the dispensing population.')
        packet['computed_report']=(f"{total} people attributed to {params['payer']} in {params['month']} had a dispensing in "
            f"{', '.join(classes)} from {dates[0]} through {dates[1]} across payers. Using the latest usable {concepts[0]} that month, "
            f"{below} were below {threshold:g} {observed_unit}, {above} were at or above it, {missing} had no usable reading, "
            f"and {conflicting} had conflicting values at the latest recorded time. A usable reading has a numeric value, current status, "
            "final/amended/corrected status and no recorded exclusion. A dispensing does not establish ingestion. A single reading "
            "cannot establish sustained control, a medication effect, or the reason for a value.")
    else:
        return []
    # Preserve the exact eligible population when handing its result to the release verifier.
    packet['attribution_scope']={'payer':params['payer'],'month':params.get('month'),
        'start':params.get('start',params.get('fill_start')),'end':params.get('end',params.get('fill_end')),
        'clock':'index dispensing month' if 'index_observations' in population.relations else 'fixed roster month'}
    packet['execution_scope']={'population':population.title,'bindings':dict(params),'source_sql':packet['sql']}
    packet['verified_source_section']=True
    return [packet]


def dispensing_event_scope(question, db, payers, period):
    """Select each person's first named dispensing before checking its attribution month."""
    from ..clinical.composition_language import drug_surface_forms
    if (len(payers)!=1 or not period or
            not re.search(r'\bmonth of (?:their|the|each (?:person|patient)[’\']s) first\b[^?.:]{0,70}\b(?:fill|dispensing)\b',question,re.I)):
        return None
    if not {"patient_id","fill_date","drug_class"} <= {c[1] for c in db.execute("PRAGMA table_info(fill)")}:
        return None
    domain = [r[0] for r in db.execute("SELECT DISTINCT drug_class FROM fill WHERE drug_class IS NOT NULL")]
    aliases = drug_surface_forms(domain,{})
    aliases.update({key.replace('_',' '):[key] for key in domain})
    named = {code for label,codes in aliases.items() if re.search(r'(?<!\w)'+re.escape(label)+r'(?!\w)',question,re.I) for code in codes}
    if len(named)!=1:
        return None
    fields = {r[1] for r in db.execute('PRAGMA table_info(measurement)')}
    if not {'record_id','patient_id','concept','name','value','unit','event_date','result_current','result_status','excluded_reason'}<=fields:
        return None
    params = dict(start=period[0],end=period[1],payer=payers[0],drug_class=named.pop())
    root = """WITH first_event AS (SELECT patient_id,min(fill_date) AS index_date FROM fill
        WHERE drug_class=:drug_class AND fill_date BETWEEN :start AND :end GROUP BY patient_id)
        SELECT f.patient_id,f.index_date FROM first_event f WHERE EXISTS (SELECT 1 FROM ask_member_period m
        WHERE m.patient_id=f.patient_id AND m.attribution_month=substr(f.index_date,1,7) AND m.attribution_payer_id=:payer)"""
    if re.search(r'first.ever|first (?:recorded|observed) (?:ever|in (?:their|the) (?:entire )?history)',question,re.I):
        return None
    title=f"First {params['drug_class']} dispensing in {period[0]} through {period[1]}, all payers, then attribution to {payers[0]} in that event month."
    if 'new_user_180' in {c[1] for c in db.execute("PRAGMA table_info(fill)")}:
        root = ("WITH attributed AS ("+root+""") SELECT a.patient_id,a.index_date,
            CASE WHEN count(f.new_user_180)=count(*) AND min(f.new_user_180)=max(f.new_user_180)
                 THEN min(f.new_user_180) END AS new_user_180
            FROM attributed a JOIN fill f ON f.patient_id=a.patient_id AND f.fill_date=a.index_date AND f.drug_class=:drug_class
            GROUP BY a.patient_id,a.index_date""")
    canonical_fields={r[1] for r in db.execute('PRAGMA table_info(measurement)')}
    canonical=','.join('m.'+field if field in canonical_fields else 'NULL AS '+field for field in ('unit_canonical','value_canonical'))
    relations={'eligible_members':root,
        'index_observations':"""SELECT i.patient_id,i.index_date,m.record_id,m.event_date,m.concept,m.name,m.unit,m.value,"""+canonical+""",
            CAST(julianday(m.event_date)-julianday(i.index_date) AS INTEGER) AS days_from_index,
            CASE WHEN m.excluded_reason IS NOT NULL THEN 'set_aside'
                 WHEN m.result_status IS NULL OR m.result_current IS NULL THEN 'unknown_status'
                 WHEN """+bound_evidence.FINAL+""" THEN 'usable' ELSE 'other_unusable' END AS source_status
            FROM eligible_members i JOIN measurement m ON m.patient_id=i.patient_id""",
        'source_measurement_dates':'SELECT concept,name,max(event_date) AS latest_in_source FROM measurement GROUP BY concept,name'}
    schema={'eligible_members':'One row per qualifying patient_id with index_date. Keep every member in the result, including those without observations.',
            'index_observations':'Actual rows only: patient_id,index_date,record_id,event_date,concept,name,unit,value,unit_canonical,value_canonical,days_from_index,source_status. Select analyte and inclusive event window. Group per patient before reporting. No record is a separate group. For mixed status preserve counts and explain any precedence used.',
            'source_measurement_dates':'Every measured concept,name and latest_in_source, across all dates and patients.'}
    if 'AS new_user_180' in root:
        schema['eligible_members']+=' new_user_180 is the recorded prior-dispensing assessment: 1 new, 0 not new, NULL unknown or conflicting. Baseline laboratory availability has no bearing on the new-user flag.'
    relations['source_dispensing_dates']='SELECT drug_class,max(fill_date) AS latest_in_source FROM fill GROUP BY drug_class'
    schema['source_dispensing_dates']='Source-wide dispensing horizon by drug_class, across all patients and payers.'
    base=bound_evidence.packet(db,title,'SELECT count(*) AS eligible_people FROM ('+root+')',params)
    return Population(title,params,relations,schema,base,'The dispensing does not prove use. The latest observed collection date is a source coverage limit.')


def member_scope(question, db):
    """Keep the membership clock independent of the clocks on claims, fills and clinical events."""
    text=question.casefold()
    roster_months = list(re.finditer(r'\b(?:'+bound_evidence.MONTH+r')\s+(?:19|20)\d{2}\s+(?:member[- ]month\s+)?roster\b|'
                             r'\broster\s+(?:in|for|during)\s+(?:'+bound_evidence.MONTH+r')\s+(?:19|20)\d{2}\b',text))
    if len(roster_months)>1:
        return None
    roster_month = next(iter(roster_months), None)
    if not (roster_month or re.search(r'\battribut\w*\b',text)) or re.search(r'(?:regardless of|without requiring|do not require).{0,32}attribut',text):
        return None
    if not db.execute("SELECT 1 FROM sqlite_temp_master WHERE name='ask_member_period'").fetchone():
        return None
    payers=aco.observed_payers(question,db)
    if not payers:
        return None
    anchor=re.search(r'\battributed to\s+[\w-]+\s+(?:in|for|during)\s+('+bound_evidence.MONTH+r')\s+((?:19|20)\d\d)\b',text)
    # Bind a named roster month independently of historical condition, dispensing and visit dates.
    # Comparing multiple rosters belongs on the longitudinal or ordinary query route.
    if roster_month and re.search(r'\b(?:'+bound_evidence.MONTH+r')\s+(?:and|or|through|to|[-–])\s+(?:'+bound_evidence.MONTH+r')\b',text):
        return None
    period=scoped_analytics.calendar_period(anchor[0] if anchor else roster_month[0] if roster_month else question)
    if not period:
        span=re.search(r'\b(?:across|during|from|in)\s+((?:19|20)\d\d)\s+(?:and|through|to)\s+((?:19|20)\d\d)\b',text)
        years=set(re.findall(r'\b(?:19|20)\d{2}\b',text))
        if (not span or re.search(r'\b(?:'+bound_evidence.MONTH+r'|fiscal|rolling|Q[1-4])\b',text,re.I)
                or years!={span[1],span[2]} or span[1]>span[2]
                or (span[1]!=span[2] and ' and ' in span[0] and int(span[2])!=int(span[1])+1)):
            return None
        period=(span[1]+'-01-01',span[2]+'-12-31')
    indexed=dispensing_event_scope(question,db,payers,period)
    if indexed:
        return indexed
    if period[0][:7]!=period[1][:7] or len(payers)>1:
        return monthly_member_scope(question,db,payers,period)
    params={'payer':payers[0],'month':period[0][:7]}
    where='attribution_payer_id=:payer AND attribution_month=:month'
    title=f"Unique people attributed to {payers[0]} in {params['month']}."
    clinician=named_panel_clinician(question,db)
    if clinician:
        params['clinician']=clinician
        where+=' AND patient_id IN (SELECT patient_id FROM patient WHERE pcp_clinician_id=:clinician)'
        title+=' Restricted to patients assigned to clinician '+clinician+'.'
    relation={'eligible_members':'SELECT DISTINCT patient_id FROM ask_member_period WHERE '+where}
    schema={'eligible_members':'One eligible member per patient_id; includes members with no events.'}
    limits=[]
    spans_period = re.search(r'\b(?:prior|previous|before|after|since|within|lookback|following|up to|through|between|later|earlier|beforehand)\b',text)
    if re.search(r'\bpractices?\b',text) and any(row[1]=='attribution_practice_id' for row in db.execute('PRAGMA table_info(member_month)')):
        relation['member_practices'] = ("SELECT DISTINCT patient_id,attribution_practice_id FROM member_month "
                                        "WHERE payer_id=:payer AND substr(month,1,7)=:month")
        schema['member_practices'] = 'Distinct patient_id and attribution_practice_id for the same payer and month. A person may have multiple recorded practices or a missing practice. Use eligible_members for the person denominator.'
    def available_fields(view):
        # These are the normalized event views installed by aco.install_attribution;
        # no document body or arbitrary table enters the set of allowed relations.
        return ','.join(row[1] for row in db.execute(f'PRAGMA table_info("{view}")')
                        if row[1] not in {'payload','text','attribution_payer_id','attribution_month'})

    if re.search(r'\bclaim|\bspend|\bpaid\b|\bpayment',text) and (fields:=available_fields('ask_member_medical_claim')):
        relation['member_claims']='SELECT '+fields+' FROM ask_member_medical_claim WHERE '+where
        schema['member_claims']=fields+'. Same payer and service month. Apply requested status and version; money is in cents. Calculate paid minus allowed or allowed minus paid as requested, explicitly in dollars.'
        if (all(term in text for term in ('current','counted','final','paid')) and
                not re.search(r'supersed|denied|revers|prior version|all versions',text)):
            relation['member_claims']+=" AND version_status='current' AND counts_in_metrics=1 AND final_status='paid'"
            schema['member_claims']+=' Already restricted to current, counted, final-paid medical claims. Count claim users separately from the full roster.'
        if re.search(r'discharg|admit(?:ted|sion)?|paid date|payment date',text):
            # A claim can start before the month in which a stay ends or is paid.
            relation['roster_claim_history'] = ('SELECT c.* FROM payer_claim c JOIN eligible_members m ON c.patient_id=m.patient_id '
                                                'WHERE c.payer_id=:payer')
            schema['roster_claim_history'] = (fields+'. Same attributed people and claim payer; ALL service dates. '
                                              'Apply the requested admission, discharge or payment clock, and status/version filters in your query. '
                                              'Bill types may have leading zeros. An institutional bill is not necessarily an inpatient bill.')
            if all(term in text for term in ('current','counted','final','paid')) and not re.search(r'supersed|denied|revers|prior version|all versions',text):
                relation['roster_claim_history']+=" AND c.version_status='current' AND c.counts_in_metrics=1 AND lower(c.final_status)='paid'"
                schema['roster_claim_history']+=' Current version, counted and final-paid filters have been applied in the relation itself.'
        if re.search(r'responsibil|owe|liabil',text):
            limits.append('Allowed minus paid by itself does not establish the member’s personal responsibility.')
    from .chart_packets import measurements
    named_measurements = measurements(question)
    if (named_measurements or re.search(r'\blab|\bspecimen|\bmeasurement|\bfinalized|\btest result|blood pressure|systolic|diastolic',text)) and (fields:=available_fields('ask_member_measurement')):
        relation['member_final_labs']='SELECT '+fields+' FROM ask_member_measurement WHERE '+where+' AND '+bound_evidence.FINAL
        schema['member_final_labs']=fields+'. Current finalized specimens (final, amended or corrected), collected in the attribution month. Use exact lowercase concept values.'
        if spans_period or named_measurements:
            relation['roster_final_lab_history']=('SELECT e.* FROM measurement e JOIN eligible_members m ON e.patient_id=m.patient_id WHERE '+bound_evidence.FINAL)
            schema['roster_final_lab_history']=fields+'. Current finalized results on all collection dates for the bound people. For an event-relative lookback use event_date relative to each person’s anchor, not the attribution month. Use value_canonical and unit_canonical for standardized findings where present.'
            relation['roster_measurement_history']='SELECT e.* FROM measurement e JOIN eligible_members m ON e.patient_id=m.patient_id'
            schema['roster_measurement_history']=('All measured results, including unknown status and excluded results, on all dates for the bound people. '
                'Use concept, event_date, result_current, result_status, excluded_reason, value_canonical and unit_canonical. '
                'Keep no observed result, unknown current/finality and explicitly excluded results distinct. '
                'Diagnosis codes establish the clinical cohort; tests, values, units and collection dates come from these measurement relations.')
        if re.search(r'order|declin|refus|missing|absence',text):
            limits.append('An absent finalized specimen does not establish whether a test was ordered, declined or performed elsewhere.')
    if re.search(r'\bfill|\bdispens|\bpharmacy',text) and (fields:=available_fields('ask_member_dispensing')):
        relation['member_fills']='SELECT '+fields+' FROM ask_member_dispensing WHERE '+where
        schema['member_fills']=fields+'. All pharmacy payers; dispensing during attribution month. Use days_supply when recorded. A fill does not establish ingestion.'
        if spans_period or roster_month or re.search(r'covering|covered on|days.? supply', text):
            relation['roster_fill_history']='SELECT e.* FROM fill e JOIN eligible_members m ON e.patient_id=m.patient_id'
            schema['roster_fill_history']=available_fields('fill')+'. All received dispensings for the same people, across payers and dates. Apply the requested event clock.'
        if re.search(r'\btak(?:e|en|ing)\b|\btook\b|adheren|actual use',text):
            limits.append('A dispensing alone cannot establish that the patient took the medication.')
    # Diagnosis history and later stays are scoped to the eligible people. Dates
    # of those events may differ from the member month specified in the request.
    for table,alias,pattern,note in (
            ('note_fact','roster_note_facts',r'extract(?:ed|ion)|ejection fraction|\b(?:LVEF|EF)\b',
             'Received facts from notes. Use the latest qualifying fact date and all ties. Preserve recorded unit, value, negated, experiencer and evidence_text. Wording comes from the evidence_text: a stored numeric midpoint can represent a documented range. No fact and a fact without a usable value are distinct.'),
            ('condition','roster_conditions',r'diagnos|condition|problem list|\bHFrEF\b|heart failure with reduced ejection fraction|\bICD|\b(?:I50|E10|E11|N18)','One recorded condition. Use the requested coded diagnosis, date and provenance.'),
            ('visit_group','roster_stays',r'inpatient|admission|discharg','One encounter group. Use has_inpatient and discharge_known for a known inpatient discharge.')):
        fields=available_fields(table)
        if re.search(pattern,question,re.I) and 'patient_id' in fields.split(','):
            relation[alias]='SELECT e.* FROM '+table+' e JOIN eligible_members m USING(patient_id)'
            schema[alias]=fields+'. '+note+' All event dates are available for the same eligible people.'
            if table=='note_fact':
                fact_types=[r[0] for r in db.execute('SELECT DISTINCT fact_type FROM note_fact WHERE fact_type IS NOT NULL ORDER BY fact_type LIMIT 65')]
                if 0<len(fact_types)<=64:
                    schema[alias]+=' Received fact_type values: '+', '.join(fact_types)+'.'
            if table=='condition':
                condition_rule=recorded_diagnosis_filter(question,fields.split(','),'e')
                relation[alias]+=condition_rule
                schema[alias] += (' The recorded diagnosis rule was already applied, including an EHR problem-list row of unknown flag when present.' if condition_rule else ' Includes all recorded condition sources and diagnosis bases, including laboratory-derived condition records when present. No basis is excluded unless the analysis filters it.')
    if 'roster_conditions' in relation:
        # Restrict the original relation before the planner can aggregate it. Only
        # admit a cutoff explicitly attached to the condition or diagnosis clause.
        cutoff = re.search(r'\b(?:diagnos\w*|condition(?: records?| codes?)?)\b[^?.;]{0,55}?\b'
                           r'(?:(recorded and) )?available (?:by|on or before)\s+'
                           r'((?:'+bound_evidence.MONTH+r')\s+\d{1,2}(?:,?\s+(?:19|20)\d{2})?\b|\d{4}-\d{2}-\d{2})',text)
        if cutoff:
            days,years = bound_evidence.dates_in(cutoff[2])
            if not years:
                _,question_years=bound_evidence.dates_in(text)
                if len(question_years)==1:
                    days,_=bound_evidence.dates_in(cutoff[2]+', '+next(iter(question_years)))
            fields = set(available_fields('condition').split(','))
            clocks = ['available_date']
            if cutoff[1]:
                clocks += ['event_date','recorded_date']
            if len(days)==1 and set(clocks)<=fields:
                params['condition_cutoff'] = next(iter(days))
                relation['roster_conditions'] += (' AND ' if condition_rule else ' WHERE ')+' AND '.join('e.'+c+'<=:condition_cutoff' for c in clocks)
                schema['roster_conditions'] += ' Already restricted through '+params['condition_cutoff']+' on '+', '.join(clocks)+'.'
    if re.search(r'\bvisit|\bencounter',text) and (visit_fields:=available_fields('visit')):
        if ('attending_clinician_id' in visit_fields.split(',') and
                {'clinician_id','specialty'} <= set(available_fields('clinician').split(','))):
            relation['roster_visit_history'] = ('SELECT v.*, c.specialty COLLATE NOCASE AS attending_specialty FROM visit v '
                'JOIN eligible_members m USING(patient_id) LEFT JOIN clinician c ON c.clinician_id=v.attending_clinician_id')
            schema['roster_visit_history'] = (visit_fields+',attending_specialty. One visit in the bound patient history. '
                'Use status, event_date and available_date for the requested window. The attending specialty is recorded by the clinician directory.')
            specialties = [r[0] for r in db.execute("SELECT DISTINCT specialty FROM clinician WHERE specialty IS NOT NULL ORDER BY specialty")]
            tags = set(re.findall(r'[a-z]{4,}',text))-{'visit','visits','completed','during','condition','months','patient','people','stage'}
            matches = [v for v in specialties if tags.intersection(re.findall(r'[a-z]+',v.casefold()))]
            if matches and len(matches)<=12:
                schema['roster_visit_history'] += (' Matching specialty names in the directory: '+', '.join(matches)+
                    '. Include matching subspecialties for a general specialty request, unless the user narrows it.')
    if re.search(r'previous|next|still|also attributed|retained|stayed attributed|no .*attribution row',text):
        relation['attribution_history']='SELECT DISTINCT h.patient_id,h.attribution_month FROM ask_member_period h JOIN eligible_members m ON m.patient_id=h.patient_id WHERE h.attribution_payer_id=:payer'
        schema['attribution_history']='Distinct patient_id and attribution_month across all observed months for this same payer and these eligible people.'
        if re.search(r'why|reason',text):
            limits.append('Membership rows identify observed months; they do not establish the reason a member left.')
    base=bound_evidence.packet(db,title,'WITH eligible_members AS ('+relation['eligible_members']+') SELECT count(*) AS eligible_people FROM eligible_members',params)
    return Population(title,params,relation,schema,base,' '.join(limits))


def dispensing_history(question, db):
    """Retain dispensing episodes, the earlier observation period and the source horizon."""
    period = scoped_analytics.calendar_period(question)
    if not period or not re.search(r'\b(?:fills?|dispens\w*|refills?)\b', question, re.I):
        return None
    if not (re.search(r'\b(?:new (?:users?|starts?)|start(?:ed|ing)?|first|initiati\w*)\b',question,re.I)
            and re.search(r'\b180[- ]days?\b',question,re.I)):
        return None
    # An explicit named panel or payer requires its own authorization and membership grain.
    if re.search(r'\b(?:WHP-|WH-|SYN-|MSSP|attribut\w*|my patient|our practice)',question,re.I):
        return None
    columns = {col[1] for col in db.execute('PRAGMA table_info(fill)')}
    required = {'fill_id','patient_id','class_key','drug_class','fill_date','supply_end',
                'days_of_data_before','new_user_180','class_fill_seq'}
    if not required <= columns:
        return None
    params = {'start':period[0], 'end':period[1]}
    root = 'index_fill_candidates'
    title = f"Dispensing events starting {period[0]} through {period[1]}. Establish the drug class and requested person or episode criteria from these rows."
    selected = ','.join(sorted(required))
    relations = {
        root: 'SELECT '+selected+' FROM fill WHERE fill_date BETWEEN :start AND :end',
        'person_fill_history': 'SELECT '+selected+' FROM fill JOIN (SELECT DISTINCT patient_id FROM '+root+') USING(patient_id)',
        'dispensing_horizon': 'SELECT MIN(fill_date) AS first_dispensing_date,MAX(fill_date) AS last_dispensing_date FROM fill',
    }
    schema = {
        root: selected+'. One row per observed dispensing in the index period. Apply the requested drug_class. '
              'new_user_180=1 means starting a class after a 180-day washout with sufficient history, including a restart. '
              'class_fill_seq=1 means first ever observed for this class. For insufficient lookback use days_of_data_before. '
              'If the person is the unit, count distinct patient_id or use the first qualifying event according to the question.',
        'person_fill_history': selected+'. All dispensings for those people, including earlier and later years. Link using patient_id, class, fill_id, and the requested clock.',
        'dispensing_horizon': 'Single row: first_dispensing_date, last_dispensing_date. Original warehouse dispensing dates across all classes and people, independent of the index window.',
    }
    index_phrase = re.split(r'\b(?:how many (?:then |later )?(?:had|received|filled|refilled)|subsequently|went on to|were followed by|then)\b',question,maxsplit=1,flags=re.I)[0]
    resolved = Population(title,params,relations,schema,{},'').bind_vocabulary(index_phrase,db)
    classes = resolved.requested_codes.get('drug_class',[])
    # Only restrict the index when the whole request names one known class.
    # Keep all other fills available for comparison and the global horizon independent.
    # A washout across a set of classes is a different question from a new start of one class.
    # The event per person and the source lookback both precede any outcome measurement.
    diagnosis=re.search(r'\bany (?:ICD[- ]?10 )?([a-z]\d{2}(?:\.\d+)?)\b',question,re.I)
    if (len(classes)>1 and diagnosis and re.search(r'on or before the index date',question,re.I)
            and re.search(r'\bfirst\b.{0,95}\bdispensing\b',question,re.I)
            and re.search(r'no such dispensing in the 180 days before',question,re.I)):
        params.update(class_pool=json.dumps(classes),diagnosis_prefix=diagnosis[1].upper()+'%')
        relations[root]+=' AND drug_class IN (SELECT value FROM json_each(:class_pool))'
        relations['person_start_status']=('SELECT i.patient_id,i.index_date,h.first_dispensing_date, CASE '
            'WHEN EXISTS (SELECT 1 FROM fill f WHERE f.patient_id=i.patient_id AND f.drug_class IN (SELECT value FROM json_each(:class_pool)) '
            "AND f.fill_date >= date(i.index_date,'-180 days') AND f.fill_date < i.index_date) THEN 'not_new_start' "
            "WHEN date(i.index_date,'-180 days') < h.first_dispensing_date THEN 'insufficient_history' ELSE 'new_start' END AS start_status "
            'FROM (SELECT patient_id,MIN(fill_date) AS index_date FROM '+root+' GROUP BY patient_id) i CROSS JOIN dispensing_horizon h '
            'WHERE EXISTS (SELECT 1 FROM condition c WHERE c.patient_id=i.patient_id AND c.icd10 LIKE :diagnosis_prefix '
            'AND c.diagnosis_date<=i.index_date)')
        schema['person_start_status']='One row per person with requested diagnosis on/before their first in-period dispensing of any of the selected classes. patient_id,index_date,first_dispensing_date,start_status. Earlier qualifying fills are checked across all of the classes. Counts are people.'
        relations['start_observations']=('SELECT s.patient_id,s.index_date,s.start_status,m.record_id,m.concept,m.name,m.value,m.unit,'
            'm.unit_canonical,m.value_canonical,m.result_status,m.result_current,m.excluded_reason,m.event_date,'
            'cast(julianday(m.event_date)-julianday(s.index_date) AS INTEGER) AS days_from_index '
            'FROM person_start_status s JOIN measurement m ON m.patient_id=s.patient_id')
        schema['start_observations']='Actual measurement rows of the same person, signed days relative to their first qualifying dispensing. Keep people without a reading by left-joining person_start_status.'
        resolved.title='First in-period dispensing in '+', '.join(classes)+' after a diagnosis matching '+diagnosis[1].upper()+'.'
        resolved.base=bound_evidence.packet(db,resolved.title,'WITH '+', '.join(n+' AS ('+q+')' for n,q in relations.items())+
            " SELECT count(*) AS eligible_people,count(CASE WHEN start_status='new_start' THEN 1 END) AS new_start_people,"
            "count(CASE WHEN start_status='not_new_start' THEN 1 END) AS not_new_start_people,"
            "count(CASE WHEN start_status='insufficient_history' THEN 1 END) AS insufficient_history_people,"
            "(SELECT first_dispensing_date FROM dispensing_horizon) AS source_first_fill_date FROM person_start_status",params)
        return resolved.bind_vocabulary(question,db)
    if len(classes)==1 and not re.search(r'other (?:drug |medication )?classes|any (?:drug|medication) class|across (?:all )?classes|except|excluding',question,re.I):
        params['index_class']=classes[0]
        relations[root]+=' AND drug_class=:index_class'
        relations['new_class_starts']='SELECT * FROM '+root+' WHERE new_user_180=1 AND days_of_data_before>=180'
        relations['first_class_fills_without_lookback']='SELECT * FROM '+root+' WHERE class_fill_seq=1 AND days_of_data_before<180'
        schema['new_class_starts']=selected+'. Only observed new-user starts or restarts of the named drug class with a verified 180-day lookback.'
        schema['first_class_fills_without_lookback']=selected+'. First recorded fill of this class per person, with insufficient earlier source history. An established user whose first fill within the reporting period was a refill is excluded.'
        title=f"Received {classes[0]} dispensings between {period[0]} and {period[1]}. The candidates are restricted to this class, including first fills with short prior observation."
        schema[root]+=' Every candidate, including uncertain-history counts, belongs to '+classes[0]+'.'
    counts = 'count(*) AS eligible_fill_records,count(DISTINCT patient_id) AS people_with_a_fill'
    if 'first_class_fills_without_lookback' in relations:
        counts += (',count(DISTINCT CASE WHEN class_fill_seq=1 AND days_of_data_before<180 THEN patient_id END) AS first_ever_class_fill_insufficient_lookback'
                   ',count(DISTINCT CASE WHEN new_user_180=1 AND days_of_data_before>=180 THEN patient_id END) AS new_class_users_with_180_day_history')
    base = bound_evidence.packet(db,title,'WITH '+root+' AS ('+relations[root]+') SELECT '+counts+' FROM '+root,params)
    resolved.title = title
    resolved.base = base
    return resolved.bind_vocabulary(question,db)


def resolve(question, db):
    membership=member_scope(question,db) or clinician_panel_scope(question,db)
    if membership:
        return membership.bind_vocabulary(question,db)
    text = question.casefold()
    params = {}
    period = discharge_period(question)
    code = scoped_analytics.clinical_codes(question, params) if period else None
    # A visit group records whether an ED encounter became observation or
    # inpatient. A next-day event from another record is a separate question.
    ed_only = re.search(r'\b(?:ED[- ]only|emergency[- ]department[- ]only)\s+visits?\b|'
                        r'\b(?:ED|emergency department)\s+visits?\s+(?:that|which)\s+'
                        r'(?:did not become|were not converted to|did not result in)\s+'
                        r'(?:an?\s+)?(?:observation or inpatient|inpatient or observation)',text,re.I)
    observation_only = re.search(r'\bobservation[- ]only\b|\bobservation\s+(?:visits?|stays?)\s+'
                                 r'(?:without|with no)\s+(?:an?\s+)?inpatient', text)
    encounter_kind = ed_only or observation_only
    encounter_period = None
    if encounter_kind and not re.search(r'\b(?:after|following|within|returned to|with subsequent)\b', text[:encounter_kind.start()]):
        encounter_period = scoped_analytics.calendar_period(question)
    if code or encounter_period:
        if code:
            params.update(start=period[0], end=period[1])
            title = ('Known inpatient discharges from '+period[0]+' through '+period[1]+', principal code prefixes '+
                     ', '.join(v[:-1] for k,v in params.items() if k.startswith('code'))+'.')
            predicate = 'has_inpatient=1 AND discharge_known=1 AND end_date BETWEEN :start AND :end AND '+code
            relation = 'index_discharges'
            clock = 'end_date'
        else:
            params.update(start=encounter_period[0], end=encounter_period[1])
            if ed_only:
                label, flags = 'ED-only', 'has_ed=1 AND has_observation=0 AND has_inpatient=0'
            else:
                label, flags = 'Observation-only', 'has_observation=1 AND has_inpatient=0'
            title = f"{label} visit groups starting {encounter_period[0]} through {encounter_period[1]}. All recorded principal diagnoses and missing diagnoses are included."
            predicate = flags+' AND start_date BETWEEN :start AND :end'
            relation = 'index_visits'
            clock = 'coalesce(end_date,start_date)'
        fields = {r[1] for r in db.execute('PRAGMA table_info(visit_group)')}
        required = {'visit_group_id','patient_id','start_date','end_date','principal_icd10','has_ed','has_inpatient','has_observation'}
        if code:
            required.add('discharge_known')
        if not required <= fields:
            return None
        available = [v for v in ('patient_id','organization_id','start_date','end_date','principal_icd10',
                     'disposition','has_ed','has_inpatient','has_observation','los_days','los_hours','ed_hours',
                     'time_precision','discharge_known','transfer_in','admit_reason','unit','ed_arrival',
                     'ed_departure','inpatient_admit','discharge_time') if v in fields]
        relations = {relation: 'SELECT visit_group_id AS index_id,'+','.join(available)+', '+clock+
                               ' AS index_end FROM visit_group WHERE '+predicate}
        schema = {relation: 'One row per qualified visit group. index_id, '+', '.join(available)+
                  ', index_end. The start_date is the start of the visit, end_date its end. Use the source precision for elapsed hours. '
                  'A known discharge can have day precision. A blank diagnosis is unknown. Apply any requested numerator and subgroup separately.'}
        if encounter_period and not code:
            schema[relation] += ' For visit follow-up, index_end is the recorded end or, when absent, the visit start date.'
        limits = []
        if re.search(r'\b(?:prescri\w*|medication orders?|ordered)\b',text) and 'start_date' in available:
            fields = {row[1] for row in db.execute('PRAGMA table_info(prescription)')}
            columns = [c for c in ('record_id','ordered_date','drug_name','rxcui','first_fill_date','last_fill_date',
                       'fills_received','fill_status','fill_basis','available_date') if c in fields]
            if {'patient_id','record_id','ordered_date','first_fill_date'} <= fields:
                relations['index_prescriptions'] = ('SELECT i.index_id,i.patient_id,i.start_date AS stay_start,'
                    'i.index_end,' + ','.join('p.'+c for c in columns) +
                    ' FROM '+relation+' i JOIN prescription p ON p.patient_id=i.patient_id')
                schema['index_prescriptions'] = ('Eligible index_id, patient_id, stay_start, index_end, '
                    +', '.join(columns)+'. One row per order and index. Filter on ordered_date for the requested '
                    'prescribing window. first_fill_date is linked to that specific order. Retain index rows with '
                    'no qualifying order separately from orders with no linked fill. A fill may precede discharge.')
        if code and re.search(r'\bfirst\b',text):
            relations['first_discharge_in_window']=('SELECT patient_id,min(index_end) AS first_index_date FROM '+
                                                    relation+' GROUP BY patient_id')
            schema['first_discharge_in_window']=('One person and their earliest qualifying discharge in the supplied reporting '
                'window. This is first within the period. An explicit first-ever requirement needs the preceding discharge history.')
        if code and re.search(r'\b(?:documented barrier|therapy change|medication change|documented reason)',text):
            relations['index_therapy_barriers']=('SELECT i.index_id,b.patient_id,b.record_id,b.event_date,b.drug_class,b.gdmt_pillar,'
                'b.assertion,b.negated,b.hypothetical,b.historical,b.experiencer,b.barrier_type,b.evidence_text,'
                'CAST(julianday(b.event_date)-julianday(i.index_end) AS INTEGER) AS days_after FROM '+relation+
                ' i JOIN therapy_barrier b ON b.patient_id=i.patient_id')
            relations['index_therapy_changes']=('SELECT i.index_id,n.patient_id,n.record_id,n.event_date,n.action,n.drug_class,'
                'n.target,n.reason,n.reason_source,n.evidence_text,CAST(julianday(n.event_date)-julianday(i.index_end) AS INTEGER) '
                'AS days_after FROM '+relation+' i JOIN note_therapy_change n ON n.patient_id=i.patient_id')
            schema['index_therapy_barriers']='Source-linked chart barriers with index_id, patient_id, drug_class, gdmt_pillar, record_id, event_date, days_after, assertion, negated, hypothetical, historical, experiencer, barrier_type, evidence_text. Limit timing and actual patient assertions.'
            schema['index_therapy_changes']='Source-linked chart decisions with index_id, patient_id, drug_class, target, action, reason, reason_source, record_id, event_date, days_after, evidence_text. A change with an absent reason does not document why.'
        if code and re.search(r'\b(?:ejection fraction|lvef|ef)\b',text):
            relations['index_ef_records']=("SELECT i.index_id,i.patient_id,n.record_id,n.event_date,n.value,n.unit,n.negated,"
                "n.temporality,n.experiencer,n.qualifier,n.evidence_text FROM "+relation+" i JOIN note_fact n ON "
                "n.patient_id=i.patient_id AND n.fact_type='ejection_fraction'")
            schema['index_ef_records']='Chart-extracted EF from notes and scanned documents. Fields: index_id, patient_id, record_id, event_date, value, unit, negated, temporality, experiencer, qualifier, evidence_text. Use the index date and the actual patient assertion, preserving the source wording and ranges. A recorded EF value alone does not identify a clinician-documented phenotype.'
        if re.search(r'\b(?:fills?|dispens\w*|medication\w*|pharmacy)\b', text):
            relations['cohort_fills'] = 'SELECT f.patient_id,f.fill_date,f.drug_class,f.drug_name FROM fill f JOIN (SELECT DISTINCT patient_id FROM '+relation+') p USING(patient_id) WHERE f.fill_date BETWEEN :start AND :end'
            schema['cohort_fills'] = 'One received dispensing, all payers, within index calendar period: patient_id, fill_date, drug_class, drug_name. MRA=mra, SGLT2 inhibitor=sglt2_inhibitor.'
            if re.search(r'(?:days?|window|through|after|since).{0,40}discharge|discharge.{0,32}(?:later|days?|window)',text):
                relations['post_discharge_fills']=('SELECT i.index_id,i.patient_id,f.fill_date,f.drug_class,f.drug_name,'
                    'CAST(julianday(f.fill_date)-julianday(i.index_end) AS INTEGER) AS days_after FROM '+relation+' i '
                    'JOIN fill f ON i.patient_id=f.patient_id AND f.fill_date>=i.index_end')
                schema['post_discharge_fills']='Dispensing linked to an index_id and patient_id, including after the index calendar period: fill_date, drug_class, drug_name, days_after (0 is discharge date). Apply the requested window.'
            limits.append('Dispensing establishes an observed fill. Actual use, prescribing intent and dose tolerance require separate evidence.')
        from .chart_packets import measurements
        if measurements(question) or re.search(r'\blabs?|\bspecimens?|\bmeasurements?|\bfinalized\b|\bresults?\b|\breadings?\b|blood pressure|systolic|diastolic',text):
            relations['final_labs_after_discharge'] = ('SELECT i.index_id,i.patient_id,m.event_date,m.concept,m.value,m.unit,CAST(julianday(m.event_date)-julianday(i.index_end) AS INTEGER) AS days_after FROM '+relation+' i JOIN measurement m ON m.patient_id=i.patient_id AND m.event_date>=i.index_end WHERE '+bound_evidence.FINAL)
            schema['final_labs_after_discharge'] = 'One current finalized specimen per eligible index_id, patient_id, event_date, concept (canonical lowercase name), value, unit, days_after (0 is discharge date). Limit days in the requested analysis. Repeat specimens and repeated patients are possible.'
            # An index is a restriction on visits, not on the entire patient
            # timeline. Preserve earlier specimens when the anchor is admission.
            cols = [r[1] for r in db.execute('PRAGMA table_info(measurement)')]
            fields = [c for c in ('record_id','concept','name','loinc','event_date','event_time','available_date',
                      'value','value_text','value_censor','unit','reference_range','abnormal_flag','value_canonical','unit_canonical','result_current','result_status','excluded_reason') if c in cols]
            relations['index_measurements'] = (
                'SELECT i.index_id,i.patient_id,'+','.join('m.'+c for c in fields)+', CASE WHEN '+bound_evidence.FINAL+
                ' THEN 1 ELSE 0 END AS current_final, CAST(julianday(m.event_date)-julianday(i.index_end) AS INTEGER) AS days_after, '
                'CAST(julianday(m.event_date)-julianday(i.start_date) AS INTEGER) AS days_from_admission, '
                'CASE WHEN m.event_date BETWEEN i.start_date AND i.end_date THEN 1 ELSE 0 END AS during_stay '
                'FROM '+relation+' i JOIN measurement m ON m.patient_id=i.patient_id')
            schema['index_measurements'] = ('All dated and undated original specimens for the person, linked to each index visit. index_id, patient_id, '+
                ', '.join(fields)+', current_final, days_after (relative to index end), days_from_admission (negative before visit), during_stay. '
                'For an in-stay assay search use during_stay=1 and the recorded name as well as concept. An uncoded name can identify a result. Distinguish zero observed lab records from evidence of no testing. For lookback before admission use days_from_admission. For follow-up use days_after. Apply the requested clock and count distinct index visits or record IDs.')
        if re.search(r'\b(?:appointments?|clinic follow.up)\b',text):
            relations['followup_appointments'] = ('SELECT i.index_id,a.patient_id,a.appointment_id,a.scheduled_date,a.kept,a.final_status,'
                'CAST(julianday(a.scheduled_date)-julianday(i.index_end) AS INTEGER) AS days_after FROM '+relation+' i '
                'JOIN appointment a ON a.patient_id=i.patient_id AND a.scheduled_date>=i.index_end')
            schema['followup_appointments'] = 'Appointment rows by index_id,patient_id,appointment_id,scheduled_date,kept,final_status,days_after. Match to the requested interval and count each index once if requested.'
            window = explicit_appointment_window(question)
            if window:
                low, high = window
                params.update(appointment_low=f'+{low} days', appointment_high=f'+{high} days')
                relations['windowed_followup_appointments'] = relations['followup_appointments'] + (' AND date(a.scheduled_date) BETWEEN '
                    'date(i.index_end,:appointment_low) AND date(i.index_end,:appointment_high)')
                schema['windowed_followup_appointments'] = f'Individual appointments in the stated window of days {low} through {high}, inclusive. Same columns as followup_appointments. Use index_appointment_attendance for mutually exclusive windowed groups.'
                schema['followup_appointments'] += ' This relation includes later appointments outside the requested window.'
                relations['index_appointment_attendance'] = (
                    'SELECT i.index_id,i.patient_id,count(DISTINCT a.appointment_id) AS appointments_in_window,'
                    "CASE WHEN count(a.appointment_id)=0 THEN 'none_on_record' "
                    "WHEN max(CASE WHEN a.kept=1 THEN 1 ELSE 0 END)=1 THEN 'kept' "
                    "WHEN max(CASE WHEN a.kept IS NULL THEN 1 ELSE 0 END)=1 THEN 'attendance_unknown' "
                    "ELSE 'none_kept' END AS attendance_group FROM "+relation+' i '
                    'LEFT JOIN windowed_followup_appointments a ON a.index_id=i.index_id AND a.patient_id=i.patient_id '
                    'GROUP BY i.index_id,i.patient_id')
                schema['index_appointment_attendance'] = (
                    f'One row per index_id and patient_id. Group this relation by attendance_group for days {low}–{high}. '
                    'The four mutually exclusive groups are kept, attendance_unknown (none kept and at least one unknown), '
                    'none_kept (all recorded as not kept), and none_on_record. appointments_in_window counts distinct appointments.')
        if re.search(r'\b(?:returns?|readmi\w*|subsequent visits?|followed by|another (?:observed )?inpatient)\b',text):
            relations['later_visits'] = ('SELECT i.index_id,n.visit_group_id,n.patient_id,n.organization_id,n.start_date,n.principal_icd10,n.has_ed,n.has_inpatient,n.has_observation,CAST(julianday(n.start_date)-julianday(i.index_end) AS INTEGER) AS days_after FROM '+relation+' i JOIN visit_group n ON n.patient_id=i.patient_id AND n.visit_group_id!=i.index_id AND n.start_date>=i.index_end')
            schema['later_visits'] = 'One subsequent visit group per index_id, visit_group_id, patient_id, organization_id, start_date, principal_icd10 (return diagnosis), has_ed, has_inpatient, has_observation, days_after. Return eligibility is evaluated for each individual later visit.'
        if re.search(r'\b(?:both halves|both periods|more than one (?:period|group)|appear in both)\b',text):
            limits.append('A person with qualifying discharges in different periods can contribute to each period; distinct-person counts across periods can overlap.')
        followup = re.search(r'\b(?:followed by|subsequent|later|next|returned (?:as|for|to))\b([^?.;]{0,160})',text)
        if ('later_visits' in relations and followup
                and re.match(r'\s+(?:an?\s+)?(?:observed\s+)?inpatient (?:stay|admission|visit)',followup[1])
                and not re.search(r'\b(?:observation|ED|emergency|outpatient|any visit)\b',followup[1],re.I)):
            relations['later_visits'] += ' AND n.has_inpatient=1'
            schema['later_visits'] += ' The requested subsequent event is an inpatient stay. Each row has has_inpatient=1.'
        root = relation
    else:
        period = schedule_period(question)
        dispensing=dispensing_history(question,db)
        if dispensing:
            return dispensing
        keys = set(re.findall(r'\bWH-(?:CLIN|PRACTICE)-[A-Z0-9-]+\b',question,re.I))
        if not period or len(keys)!=1 or not re.search(r'\bappointments?|\bschedule\b',text):
            return None
        key = keys.pop()
        domains = [f for f in ('clinician_id','organization_id') if db.execute(f'SELECT 1 FROM appointment WHERE {f}=? COLLATE NOCASE LIMIT 1',(key,)).fetchone()]
        if len(domains)!=1:
            return None
        field = domains[0]
        params.update(start=period[0],end=period[1],owner=key)
        root = 'scheduled_appointments'
        title = f'Appointment records for {field} {key}, scheduled {period[0]} through {period[1]}.'
        relations = {root:f'SELECT appointment_id,patient_id,scheduled_date,final_status,ever_no_show,ever_cancelled,ever_rescheduled,kept FROM appointment WHERE {field}=:owner COLLATE NOCASE AND scheduled_date BETWEEN :start AND :end'}
        schema = {root:'One appointment record: appointment_id, patient_id, scheduled_date, final_status, ever_no_show, ever_cancelled, ever_rescheduled, kept (flags are 0/1).'}
        limits = []
        if re.search(r'\b(?:non[- ]cancelled|not (?:end up |finally )?cancelled)\b',text):
            relations[root]+=" AND lower(trim(final_status)) NOT IN ('cancelled','canceled')"
            title+=' Limited to appointments whose recorded final status was not cancelled.'
            schema[root]+=' This index excludes final cancelled statuses. Any later or previous visit uses its own requested status.'
        if re.search(r'\b(?:previous|prior|earlier|last) (?:kept |completed )?(?:visits?|appointments?)\b',text):
            # The schedule bounds the index visits. Earlier history and events in the
            # individual intervals remain available outside the schedule month.
            relations['previous_kept_visits'] = (f'SELECT i.appointment_id,i.patient_id,i.scheduled_date,i.final_status,'
                f'(SELECT max(a.scheduled_date) FROM appointment a WHERE a.patient_id=i.patient_id AND a.{field}=:owner COLLATE NOCASE '
                'AND a.kept=1 AND a.scheduled_date<i.scheduled_date) AS previous_kept_date FROM scheduled_appointments i')
            schema['previous_kept_visits']='Every index appointment with appointment_id,patient_id,scheduled_date,final_status,previous_kept_date. NULL means no earlier kept visit with the same owner. Select the requested index first.'
            for source,alias,date_column,requested,attributes in (
                ('prescription','interval_orders','ordered_date',r'prescri|medication order',('record_id','drug_name','ordered_date')),
                ('utilization_event','interval_acute_events','event_date',r'emergency|observation|hospital|inpatient',('record_id','kind','event_date','end_date','discharge_known')),
                ('stay_episode','interval_hospital_stays','admit_date',r'hospital|inpatient',('admit_date','discharge_date','los_days'))):
                fields={row[1] for row in db.execute('PRAGMA table_info('+source+')')}
                if not re.search(requested,text) or not {'patient_id',date_column,*attributes}<=fields:
                    continue
                relations[alias]=('SELECT i.appointment_id,i.patient_id,i.previous_kept_date,i.scheduled_date,'+
                    ','.join('e.'+key for key in attributes)+' FROM previous_kept_visits i JOIN '+source+
                    ' e ON e.patient_id=i.patient_id AND e.'+date_column+'>i.previous_kept_date AND e.'+date_column+'<i.scheduled_date')
                schema[alias]='Source rows strictly between the two visits. Join by appointment_id after selecting the requested index. Columns: appointment_id,patient_id,previous_kept_date,scheduled_date,'+','.join(attributes)+'. Keep each order identifier, name and date visible when individual events are requested.'
    base = bound_evidence.packet(db,title,'WITH '+root+' AS ('+relations[root]+') SELECT count(*) AS eligible_records,count(DISTINCT patient_id) AS eligible_people FROM '+root,params)
    return Population(title,params,relations,schema,base,' '.join(limits)).bind_vocabulary(question,db)

def from_query(spec, db, established=None):
    """Bind any authorized row-producing clinical query and verify its stated grain."""
    from . import recipes
    if not isinstance(spec, dict):
        raise ValueError('Provide a source SELECT and its grain column.')
    sql = spec.get('population_sql')
    key = spec.get('grain_key')
    if not isinstance(sql,str) or len(sql)>8000 or not isinstance(key,str) or not re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*',key):
        raise ValueError('Name the unique grain_key produced by the source SELECT.')
    from . import calendar_sql
    sql=calendar_sql.bind(sql.strip().rstrip(';'),db)
    try:
        statements=sqlglot.parse(sql,read='sqlite')
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError(str(exc)) from exc
    if len(statements)!=1 or not isinstance(statements[0],exp.Query) or not statements[0].find(exp.Table):
        raise ValueError('The population must derive from a warehouse source.')
    problem=recipes.unknown_filter_values(sql,{},db,categories_only=True)
    if problem:
        raise ValueError(problem)
    cols,_=store.run('SELECT * FROM ('+sql+') LIMIT 0',db=db)
    if key not in cols or len(cols)>40:
        raise ValueError('Return the grain key and only the columns needed by the analysis.')
    title='Population defined by the retained warehouse query, one row per '+key+'.'
    proof=bound_evidence.packet(db,title,'WITH cohort_rows AS ('+sql+') SELECT count(*) AS eligible_records, '
                                +'count(DISTINCT "'+key+'") AS unique_grain_keys FROM cohort_rows',{})
    records,unique=proof['rows'][0]
    if records!=unique:
        raise ValueError('The proposed grain includes duplicate or null keys. Resolve the grain in the source query.')
    schema={'cohort_rows':{'columns':cols,'grain_key':key,'source_sql':sql}}
    if established is None:
        return Population(title, {}, {'cohort_rows': sql}, schema, proof, '')

    # The planner may enrich the base with more fields. Before reusing the
    # established meaning, prove the identities match, including zero-event members.
    anchors = {'eligible_members': 'patient_id', 'index_discharges': 'index_id',
               'scheduled_appointments': 'appointment_id'}
    anchor = next((name for name in anchors if name in established.relations), None)
    if anchor is None:
        anchor = 'cohort_rows'
        original_key = established.schema[anchor]['grain_key']
    else:
        original_key = anchors[anchor]
    original = established.relations[anchor]
    equality = (f'WITH original_keys AS (SELECT "{original_key}" AS id FROM ({original})), '
                f'proposed_keys AS (SELECT "{key}" AS id FROM ({sql})) '
                'SELECT EXISTS(SELECT id FROM original_keys EXCEPT SELECT id FROM proposed_keys), '
                'EXISTS(SELECT id FROM proposed_keys EXCEPT SELECT id FROM original_keys)')
    _, differences = store.run(equality, established.params, db)
    if any(differences[0]):
        if key == original_key or original_key not in cols:
            raise ValueError('The proposed population changes the already established base. Keep the original keys '
                             'and apply subgroup or numerator conditions in analysis_sql. For a separate event '
                             'grain include the parent key '+original_key+' in the projected fields.')
        # An admission or a claim is a child observation. Keep zero-event
        # parents in the denominator and restrict children to proven parents.
        if anchor == 'cohort_rows':
            raise ValueError('Keep the existing cohort_rows as the base and aggregate child events in analysis_sql.')
        sql = (f'SELECT child.* FROM ({sql}) child JOIN {anchor} parent '
               f'ON child."{original_key}"=parent."{original_key}"')
        schema['cohort_rows'].update(parent_relation=anchor, parent_key=original_key,
                                     scope='Child events within the established base. Use the parent relation for the full denominator.')
    return Population(established.title, dict(established.params),
                      {**established.relations, 'cohort_rows': sql},
                      {**established.schema, **schema}, established.base, established.limits, established.vocabulary, established.requested_codes,
                      established.claim_categories, established.day_windows)


def hf_pillar_coverage(question, population, db):
    """Calculate dated dispensing gaps on the resolved payer roster for each explicit cohort definition."""
    from ..clinical.medication_state import PILLARS

    if not ({'eligible_members', 'roster_conditions', 'member_fills'} <= population.relations.keys()
            and re.search(r'\bHFrEF\b|heart failure with reduced (?:left ventricular )?ejection fraction', question, re.I)
            and re.search(r'\bGDMT\b|\bpillars?\b', question, re.I)
            and re.search(r'\bcover(?:s|ed|ing|age)?\b', question, re.I)):
        return []
    dates, _ = bound_evidence.dates_in(question)
    if len(dates) != 1 or next(iter(dates))[:7] != population.params['month']:
        return []
    day = next(iter(dates))
    params = {**population.params, 'asof': day}
    # Pillars and their normalized dispensing classes are shared with the medication-state engine.
    class_values = []
    for pillar, classes in PILLARS.items():
        for key in classes:
            i = len(class_values)
            params.update({f'pillar{i}': pillar, f'drug{i}': key})
            class_values.append(f'(:pillar{i},:drug{i})')
    sql = 'WITH roster AS (' + population.relations['eligible_members'] + """),
        diagnosis AS (SELECT DISTINCT c.patient_id FROM condition c JOIN roster r USING(patient_id)
            WHERE c.concept='heart_failure_reduced_ef' AND c.event_date<=:asof AND c.available_date<=:asof),
        low_ef AS (SELECT DISTINCT n.patient_id FROM note_fact f
            JOIN clinical_note n ON n.record_id=f.record_id AND n.patient_id=f.patient_id JOIN roster r ON r.patient_id=n.patient_id
            WHERE f.fact_type='ejection_fraction' AND f.negated=0 AND f.experiencer='patient' AND f.temporality='current'
              AND typeof(f.value) IN ('integer','real') AND f.unit='%' AND f.value>0 AND f.value<=40
              AND f.event_date<=:asof AND n.available_date<=:asof),
        broader AS (SELECT patient_id FROM diagnosis UNION SELECT patient_id FROM low_ef),
        cohorts(definition,patient_id) AS (
            SELECT 'Coded HFrEF',patient_id FROM diagnosis UNION ALL
            SELECT 'Coded HFrEF or a recorded EF of 40% or lower',patient_id FROM broader),
        definitions(definition) AS (VALUES ('Coded HFrEF'),('Coded HFrEF or a recorded EF of 40% or lower')),
        classes(pillar,drug_class) AS (VALUES """ + ','.join(class_values) + """),
        coverage AS (SELECT DISTINCT f.patient_id,c.pillar FROM fill f JOIN classes c ON c.drug_class=f.class_key
            JOIN broader b USING(patient_id) WHERE :asof BETWEEN f.fill_date AND f.supply_end)
        SELECT d.definition,p.pillar,count(m.patient_id) AS eligible_members,
            count(m.patient_id)-count(c.patient_id) AS members_without_covering_fill
        FROM definitions d CROSS JOIN (SELECT DISTINCT pillar FROM classes) p
        LEFT JOIN cohorts m ON m.definition=d.definition
        LEFT JOIN coverage c ON c.patient_id=m.patient_id AND c.pillar=p.pillar
        GROUP BY d.definition,p.pillar ORDER BY d.definition,p.pillar"""
    title = (f"GDMT fill coverage on {day} for {population.params['payer']} in {population.params['month']}. "
             "The first definition uses coded HFrEF. The broader review group also includes people with a recorded low EF. "
             "A covering fill measures recorded supply. It cannot establish ingestion or maximum tolerated dose.")
    covered = bound_evidence.packet(db, title, sql, params)
    covered['handoff_summary'] = True
    return [covered]
