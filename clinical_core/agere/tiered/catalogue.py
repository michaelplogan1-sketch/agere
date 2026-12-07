"""Governed metric definitions: what each measure means in this warehouse, the table that holds it, and the known pitfalls.

The frontier SQL writer sees the schema and every recipe's SQL, but nothing says which of two plausible readings is the
governed one. Every wrong answer on the frozen scorecards so far was that kind of miss: a table holding only each patient's
latest value read as if it held every result, stay rows counted where whole stays were meant, a word the data does not use.
This module states the definitions once. The SQL writer is given them (switch: AGERE_TIERED_CATALOGUE, on by default), and an
answer states the definitions it relied on, so a reader can see the rule behind the number.

Definitions are code-reviewed text, not learned. Changing one changes what Agere answers; record why in the build log.
"""
import contextvars
import os
import re

ENABLED = contextvars.ContextVar('agere_catalogue', default=None)   # None: follow the environment switch


def enabled():
    flag = ENABLED.get()
    return (os.environ.get('AGERE_TIERED_CATALOGUE', 'on') == 'on') if flag is None else bool(flag)


# (name, words that bring it into an answer's stated definitions, the governed definition)
DEFINITIONS = (
    ('hospital stay', r'\bstays?\b|length of stay|\blos\b|admission|discharg',
     "A hospital stay is counted once: stay rows of one patient that repeat, overlap or begin on the day an earlier row ends "
     "are one stay, from the first admission to the last discharge; a row with no discharge date followed within 30 days by a "
     "row admitted and discharged on one day is one stay ending that day. The stay_episode view holds exactly these stays, one "
     "row each (patient_id, admit_date, discharge_date, los_days, is_readmission, readmitted_within_30_days): read it whenever "
     "the question counts stays, admissions, discharges, length of stay or readmissions. utilization_event rows of kind "
     "'inpatient' are admission events, counted as recorded, and are the answer only when the question asks about utilization events."),
    ('readmission', r'readmi',
     "A readmission is an inpatient stay (counted once) that begins 1 to 30 days after the discharge of an earlier inpatient "
     "stay. 'Readmissions in a year' are readmission stays that begin in that year. The 30-day readmission rate for a year is: "
     "stays discharged in that year, each counted once, that are followed by a readmission, divided by all stays discharged in "
     "that year. In stay_episode: readmissions in a year are rows with is_readmission = 1 admitted that year; the rate is "
     "SUM(readmitted_within_30_days) / COUNT(*) over rows discharged that year. The stay table's readmitted_30d flag counts "
     "duplicated rows and overstates the rate; do not use it."),
    ('lab and vital results', r'hba1c|a1c|hemoglobin|lab|result|ldl|creatinine|egfr|blood pressure|potassium|sodium|weight|bnp',
     "Lab and vital results are in measurement, one row per result, concept in lower snake case (hba1c, ldl, creatinine, "
     "egfr, systolic_bp, nt_probnp, weight). To count patients with a result, count or average results within a period, use "
     "measurement. measurement_latest holds only each patient's most recent value of a concept and answers only questions "
     "about the latest value."),
    ('spend', r'cost|spend|paid|pmpm|per member|dollar|expens|claim',
     "Spend is payer_claim.paid_cents on claims with counts_in_metrics = 1, by the year or month of service_from, divided by "
     "100 for dollars. Cost per member per month is that spend divided by member months (member_month rows) in the same period "
     "and line of business. The claim table (claim) is a separate source used for denials (ever_denied) and adjudication."),
    ('members and attribution', r'member|enrol|covered|coverage|attribut|panel|practice|line of business',
     "A member month is one member_month row. Members in a period are distinct patients with a member_month row in it. "
     "Line of business is member_month.line_of_business (commercial, medicaid, medicare, dual, medigap, cob_secondary). The "
     "attributed practice is member_month.attribution_practice_id for that month."),
    ('emergency and utilization events', r'emergency|\bed\b|er visit|observation|utilization',
     "Emergency department visits are utilization_event rows of kind 'ed_visit', dated by event_date; observation stays are "
     "kind 'observation'. A recently discharged patient's emergency arrival is an ed_visit within 30 days after a stay's "
     "discharge, on a day the patient was not in hospital."),
    ('conditions', r'condition|diagnos|diabetes|heart failure|copd|kidney|dementia|cancer|hypertension|on record',
     "Conditions recorded in the clinical record are in condition (concept in lower snake case). A condition 'on record' from "
     "any source, claims diagnoses included, is concept_patient with kind 'condition'. When the question names the condition "
     "table, use condition. Diabetes questions count diabetes, type_2_diabetes and type_1_diabetes together unless one is "
     "named."),
    ('pharmacy fills', r'fill|prescri|drug|medication|statin|glp|insulin|metformin',
     "Pharmacy fills are in fill, one row per fill, dated by fill_date; drug_class is lower snake case (statin, glp1_agonist, "
     "sglt2_inhibitor, ace_inhibitor, arb, beta_blocker, insulin, metformin, loop_diuretic)."),
    ('appointments', r'appointment|no[- ]?show|cancel|kept|schedul',
     "Appointments are in appointment, dated by scheduled_date. A no-show is final_status 'no_show'; a cancellation is "
     "final_status 'cancelled'. A no-show rate is no-shows divided by all appointments scheduled in the period."),
    ('care gaps', r'care gap|quality|measure|screening|mammogra|wellness|awv',
     "Care gaps (measure-style, not certified): among members enrolled in the year; diabetes HbA1c gap = ages 18 to 75 with "
     "diabetes and no HbA1c in the year or a latest value above 9; statin gap = ages 21 to 75 with coronary artery disease or "
     "myocardial infarction and no statin fill in the year; breast cancer screening gap = women 52 to 74 with no "
     "bilateral_screening_mammography from 1 October two years earlier to year end; annual wellness visit gap = Medicare or "
     "dual members with no wellness_visit awv = 1 in the year. Age is at 31 December from patient.birth_date."),
    ('social needs', r'social|food|transport|housing|utilit|insecur|need',
     "Social-need screens are in social_need: need is one of food, transport, housing, utilities, cost_of_care, safety; a "
     "positive screen is positive = 1."),
    ('deaths', r'death|died|mortality', "Deaths are in death, one row per patient, dated by death_date."),
    # Added 2026-11-16 for the hospital operations core.
    ('ED timing', r'length of stay in the (?:ed|er|emergency)|(?:ed|er|emergency department) length of stay|boarding|board(?:ed)?\b|throughput|door[- ]to|\bwait|left without|\blwbs\b|timeliness|\becat\b|arrival|hours in the (?:ed|er|emergency)|time in the (?:ed|er|emergency)',
     "ED times are in hospital_visit, one row per hospital visit: ed_minutes (arrival to departure) and boarding_minutes "
     "(decision to admit to departure), only from minute-level times and only when 0 to 72 hours; other intervals are "
     "implausible (implausible_times = 1) and excluded. For a patient admitted from the ED, departure is the inpatient admission "
     "time. ed_outcome is discharged, observation or admitted. Report ED times as medians unless a mean is asked for. Count ED "
     "visits by COALESCE(ed_arrival, start_date) when a question about ED times needs the visits behind them; a plain count of ED "
     "visits stays utilization_event kind 'ed_visit' (hospital_visit merges a few events into one visit). The ED timeliness eCQM (ECAT) thresholds the data can evaluate are "
     "ecat_boarding_over_4h and ecat_discharged_over_8h; time to a treatment space and leaving before evaluation are not "
     "recorded, so questions about them cannot be answered from this warehouse."),
    ('hospital outcomes', r'sepsis|septic|heart failure|\bhf\b|mortality|died in (?:the )?hospital|in[- ]hospital death|discharge(?:d|s)? before noon|discharge time',
     "Sepsis and heart failure hospitalizations are hospital_visit rows with has_inpatient = 1 and is_sepsis = 1 (principal "
     "diagnosis A40, A41 or R65.2) or is_heart_failure = 1 (I50), counted by discharge year (end_date). Death in hospital is "
     "died_in_hospital = 1. Their length of stay and 30-day readmission come from the stay_episode row the visit falls in "
     "(admit_date <= visit start_date <= discharge_date), not from the visit's own dates. Discharge time is hospital_visit."
     "discharge_time; before noon means its hour is under 12."),
    # Added 2026-11-16 for the ACO job.
    ('ACO population', r'\baco\b|mssp|shared savings|accountable care|assigned beneficiar|attributed beneficiar',
     "The ACO (MSSP) population in a year is the members with a member_month row that year for the ACO's payer, the payer_id "
     "in aco_contract (payer_id IN (SELECT payer_id FROM aco_contract)), not every Medicare member. Its spend is "
     "payer_claim.paid_cents on that payer's claims with counts_in_metrics = 1, by year of service_from; its PMPM divides "
     "that by the population's member months for that payer in the year."),
    ('shared savings', r'shared savings|benchmark|savings rate|minimum savings|settlement|sharing rate',
     "Contract terms are in aco_contract (payer_id, year, benchmark_pmpm_dollars, minimum_savings_rate, sharing_rate, "
     "quality_standard_met, authored_synthetic). Savings = (benchmark PMPM - actual PMPM) x member months; savings rate = "
     "savings / (benchmark PMPM x member months); shared savings = savings x sharing_rate when the savings rate reaches the "
     "minimum savings rate and the quality standard is met, else 0. No aco_contract row for the year means the terms are "
     "unknown: say so rather than assume them. authored_synthetic = 1 means the terms are demonstration assumptions."),
    ('risk scores', r'risk score|\braf\b|\bhccs?\b|risk adjust|\bv28\b|\bv24\b|acuity',
     "CMS-HCC risk scores are in risk_score, one row per patient and diagnosis year (year): payment_raf (the payment-year "
     "score), v28_raw, v24_raw, demographic_raf, hcc_count, segment. The payment HCCs behind each are in patient_hcc (hcc, "
     "label, codes). An average risk score is AVG(payment_raf) unless the question names the raw V28 or V24 score."),
    # Added 2026-11-16: proof_v6 found both Agere arms counting flu shots as vaccine 'influenza' only, because the vocabulary
    # below named that one value; high-dose doses were left out.
    ('immunizations', r'vaccin|immuniz|\bflu\b|influenza|\bshots?\b',
     "Vaccinations are in immunization, one row per dose, dated by event_date. A flu shot is vaccine 'influenza' or "
     "'influenza high-dose': count both unless the question names one."),
    # Added 2026-11-16 after the independent proof_v13: "our hospitals" is the customer's own facilities, a setting.
    ('our facilities', r'\bour (?:[a-z-]+ ){0,2}(?:hospitals?|facilit|eds?\b|emergency|inpatient|admissions|beds|units?|ors?\b|operating)|\b(?:at|in|across) our\b|\bwe (?:admit|discharg|treat|see)',
     "'Our hospitals', 'our EDs', 'our admissions' and the like mean the customer's own facilities: rows whose organization_id "
     "is in own_organization (stays, hospital_visit, utilization_event, encounter; claim.service_organization_id). Without "
     "'our', or when the question says all hospitals, every facility the population used, and our members or patients means "
     "the whole population wherever they were seen."),
    # Added 2026-11-16: revenue cycle (HFMA Claim Integrity Task Force) and perioperative (AACD) definitions.
    ('revenue cycle', r'deni|overturn|appeal|days to (?:pay|payment|submit|bill)|payment lag|clean claim|revenue cycle|\bcarc\b|write[- ]off',
     "For the hospital's own revenue cycle (our denials, initial or final denials, overturns, days to payment or to submit), the "
     "claims are claim rows with claim_source = 'medical_claims' (payer_medical_claims rows are payer reports, not the hospital's "
     "claims), dated by first_adjudication_date. A question about claims ever denied in general counts every claim row with "
     "ever_denied = 1 by service_date. Initial denial = first_status "
     "'denied'; final denial = final_status 'denied'; an overturned denial is first_status 'denied' with final_status 'paid'. "
     "Rates are per adjudicated claim, and by dollars on billed_cents. 'Denial rate' alone is ambiguous (initial or final): "
     "say which. Days to payment = first_submitted_date to first_payer_cash_date; days to submit = discharge_date (or "
     "service_date) to first_submitted_date. Net days in A/R, DNFB, cost to collect and case mix index need the general ledger, "
     "unbilled accounts or the MS-DRG weight table: see measure_readiness."),
    ('operating room', r'\bor\b|operating room|surg|perioperative|procedur|turnover|first case|block utili',
     "An operating room case is a procedure_event row with location_type 'OR'; its minutes run from start (patient in room) to "
     "end (out of room), and it is dated by start. After hours = starting before 07:00, at or after 17:00, or on a weekend. "
     "First-case on-time start, turnover and block utilization need scheduled times, room identifiers and the block schedule: "
     "see measure_readiness."),
)

# The warehouse's own word for common phrasings: (pattern in the question, the value to use, where it lives)
VOCABULARY = (
    (r'\bglp[- ]?1\b', 'glp1_agonist', 'fill.drug_class'),
    (r'\bsglt[- ]?2\b', 'sglt2_inhibitor', 'fill.drug_class'),
    (r'\bace[- ]inhibitor', 'ace_inhibitor', 'fill.drug_class'),
    (r'\b(?:hba1c|a1c|hemoglobin a1c|glycated)\b', 'hba1c', 'measurement.concept'),
    (r'\bheart attack|myocardial infarction\b', 'myocardial_infarction', 'condition.concept'),
    (r'\bkidney disease|\bckd\b', 'chronic_kidney_disease', 'condition.concept'),
    (r'\bcoronary (?:artery )?disease|\bcad\b', 'coronary_artery_disease', 'condition.concept'),
    (r'\bfood (?:insecurity|need)', 'food', 'social_need.need'),
    (r'\btransport(?:ation)? (?:need|insecurity|barrier)', 'transport', 'social_need.need'),
    (r'\bhousing (?:need|instability|insecurity)', 'housing', 'social_need.need'),
    (r'\bno[- ]?shows?\b', 'no_show', 'appointment.final_status'),
    (r'\bmammogra', 'bilateral_screening_mammography', 'cancer_screening.test'),
    (r'\bemergency (?:department|room)|\bed visits?\b|\ber visits?\b', 'ed_visit', 'utilization_event.kind'),
    (r'\bflu (?:shot|vaccine)|\binfluenza vaccin', "influenza and influenza high-dose (both are flu shots)", 'immunization.vaccine'),
)


def facility_scope_text(question):
    """Committee, team and board names identify the audience, not a site restriction."""
    return re.sub(r"\bour\s+(?:hospital|health system)(?:'s|’s)?\s+(?:quality\s+|safety\s+|clinical\s+)?(?:committee|board|team)\b",
                  ' the requesting committee ', str(question).lower())


def relevant(question):
    """-> the definitions whose words appear in the question, in catalogue order."""
    q = ' ' + str(question).lower() + ' '
    return [(name, text) for name, words, text in DEFINITIONS
            if re.search(words, facility_scope_text(q) if name == 'our facilities' else q)]


def vocabulary(question):
    q = str(question).lower()
    return [(value, where) for pattern, value, where in VOCABULARY if re.search(pattern, q)]


def block(question):
    """The text the SQL writer is given: the governed definitions this question calls for, then its vocabulary. Empty when none apply."""
    # Only the definitions the question's words call for: proof_v5 found the whole catalogue in every prompt added about half
    # to the frontier rung's cost for a gain of three right answers in 288.
    from . import customer
    theirs = customer.relevant(question)
    found = relevant(question)
    if not found and not theirs and not vocabulary(question): return ''
    lines = []
    if theirs:
        lines.append("The customer's own definitions (certified by their teams; follow these first: where they differ from the governed "
                     'definitions below, these win):')
        lines += [f'- {name}: {text}' for name, text in theirs]
    if found:
        lines.append('Governed definitions (follow these; they decide between plausible readings):')
        lines += [f'- {name}: {text}' for name, text in found]
    words = vocabulary(question)
    if words:
        lines.append("This question's words in the warehouse's own vocabulary: " + '; '.join(f'{value} ({where})' for value, where in words))
    return '\n'.join(lines)


def stated(question):
    """One line for an answer: the governed definitions that apply to this question."""
    from . import customer
    found = customer.relevant(question) + relevant(question)
    return ('Definitions used: ' + ' '.join(f'{name[0].upper() + name[1:]}: {text}' for name, text in found[:3])) if found else None
