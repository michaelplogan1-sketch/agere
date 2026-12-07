"""Accept local note passages when all requested facts can be quoted directly."""
from contextlib import closing
import re
import sqlite3

from . import primary_findings


RESPIRATORY = r'\bRespirations? (?:fell|decreased|rose|increased) from \d+(?:\s+at arrival)? to \d+'
SATURATION = r'\bsaturation (?:fell|decreased|rose|increased) from \d+\s*% to \d+\s*%'
MAR_EVENT = re.compile(r'^([a-z][a-z -]{1,60}) at \d{2}:\d{2} UTC$',re.I)
CHART_DATE = re.compile(r'\b(?:19|20)\d{2}-\d\d-\d\d\b')


def section(note, title):
    for block in re.split(r'\n\s*\n',note):
        lines = block.strip().splitlines()
        if len(lines)>1 and re.fullmatch(title,lines[0],re.I):
            return '\n'.join(lines[1:])
    return ''


def matches(text, patterns):
    found = []
    for pattern in patterns:
        excerpts = tuple(dict.fromkeys(m[0] for m in re.finditer(pattern,text,re.I)))
        if len(excerpts)!=1:
            return ()
        found.extend(excerpts)
    return tuple(dict.fromkeys(found))


def antibiotic_events(text, chart, patient):
    events = section(text,r'MAR events(?: available at documentation)?')
    found = []
    try:
        with closing(sqlite3.connect(chart.as_uri()+'?mode=ro',uri=True)) as db:
            for line in events.splitlines():
                event = MAR_EVENT.fullmatch(line.strip())
                if event and db.execute("""SELECT 1 FROM medication WHERE patient_id=?
                    AND lower(drug_name)=lower(?) AND lower(therapeutic_category)='antibiotic' LIMIT 1""",
                    (patient,event[1])).fetchone():
                    found.append(event[0])
    except sqlite3.OperationalError:
        return ()
    return tuple(found) if len(found)==1 else ()


def requested_quotes(question, note, chart, patient):
    # App fixes patient identity and date before this point. Keep unsupported added
    # requests for the hosted path rather than extracting a partial answer.
    text = note['text']
    wording = CHART_DATE.sub('',question.casefold())
    wording = re.sub(r"^in\s+(?:[a-z][a-z-]*\s+){1,4}[a-z][a-z-]*[’']s\b",'in',wording)
    common = 'in note exactly exact original cite source document dated utc recorded documented report say listed'
    if re.search(r'\brespiratory rate\b',wording) and re.search(r'\b(?:before|arrival)\b',wording) and re.search(
        r'\b(?:after|reassessment)\b',wording,
    ) and primary_findings.covers(wording,common+' his her medicine progress iv furosemide '
                                'reassessment respiratory rate oxygen saturation arrival'):
        clocks = set(re.findall(r'\b\d{2}:\d{2}\b',wording))
        if clocks and not all(re.search(r'\b(?:furosemide[^.\n]{0,30}'+re.escape(clock)+'|'+
                            re.escape(clock)+r'[^.\n]{0,30}furosemide)\b',text,re.I) for clock in clocks):
            return ()
        respiratory = RESPIRATORY.replace(r'(?:\s+at arrival)?',r'\s+at arrival') if 'arrival' in wording else RESPIRATORY
        patterns = (respiratory,SATURATION) if 'oxygen saturation' in wording else (respiratory,)
        return matches(text,patterns)
    physical = section(text,r'Physical examination')
    if 'tenderness' in wording and 'rigidity' in wording and primary_findings.covers(
        wording,common+' ed chief complaint right lower abdominal pain tenderness rigidity focused physical examination',
    ):
        return matches(physical,(r'[^.\n]*\btenderness\b[^.\n]*\b(?:without|no)\b[^.\n]*\brigidity\b[^.\n]*',))
    if 'appetite' in wording and 'vomiting' in wording and primary_findings.covers(
        wording,common+' ed chief complaint right lower abdominal pain history appetite vomiting',
    ):
        history = section(text,r'History of present illness')
        # The history may have continuation paragraphs before the next named section.
        start = re.search(r'^History of present illness\s*$',text,re.I|re.M)
        end = re.search(r'^Relevant history and medication review\s*$',text,re.I|re.M)
        if start and end and start.end()<end.start():
            history = text[start.end():end.start()]
        return matches(history,(r'\b(?:reduced|normal|poor|decreased|increased) appetite\b',
                                 r'\b(?:no|denies) [^.\n]{0,90}\bvomiting\b[^.\n]*'))
    if 'mar events' in wording and 'antibiotic' in wording and 'time' in wording and primary_findings.covers(
        wording,common+' nursing bedside assessment antibiotic administration time mar events section',
    ):
        return antibiotic_events(text,chart,patient)
    vitals = section(text,r'Vital signs(?: available at documentation)?')
    if 'repeat blood pressure' in wording and 'oxygen saturation' in wording and primary_findings.covers(
        wording,common+' nursing reassessment repeat blood pressure oxygen saturation vital signs section',
    ) and re.search(r'\b(?:repeat|recheck)\b',text,re.I):
        return matches(vitals,(r'\bBlood pressure \d{2,3}/\d{2,3} mmHg\b',r'\bOxygen saturation \d{2,3}\s*%'))
    if 'apixaban' in wording and 'restart' in wording and primary_findings.covers(
        wording,common+' anticoagulant review status inpatient apixaban order restart',
    ):
        assessment = section(text,r'Medication assessment')
        return matches(assessment,(r'\b[^.\n]*\bapixaban\b[^.\n]*\.\s*The inpatient order is on hold',
                                   r'\bNo restart has been recorded\b'))
    if re.search(r'\btracked at (?:the )?bedside\b',wording) and 'lab update' in wording and primary_findings.covers(
        wording,common+' shift nursing handoff tracked bedside lab update sent admitting team',
    ):
        bedside = section(text,r'Bedside assessment(?: and actions)?')
        return matches(bedside,(r'\b[^.!?\n]+\btracked\b[^.!?\n]*',
                                r'\b[^.!?\n]+\bwas sent to the admitting team\b'))
    if 'new home medications' in wording and 'was waiting with' in wording and primary_findings.covers(
        wording,common+' bedside assessment actions section new home medications waiting her him',
    ):
        bedside = section(text,r'Bedside assessment(?: and actions)?')
        return matches(bedside,(r'\bNo new home medications reported\b',
                                r'\bPatient (?:is|was) waiting with (?:her|his|their) [a-z][a-z -]*\b'))
    if 'alert' in wording and 'scalp bleeding' in wording and primary_findings.covers(
        wording,common+' nursing reassessment bedside assessment about alert she scalp bleeding recurred whether',
    ):
        bedside = section(text,r'Bedside assessment(?: and actions)?')
        return matches(bedside,(r'\b(?:awake|alert)\b[^.\n]*',r'\bNo recurrent scalp bleeding\b'))
    return ()


def answer(question, note, ranked, chart, patient):
    quotes = requested_quotes(question,note,chart,patient)
    def overlaps(quote,line):
        quote,line = ' '.join(quote.split()),' '.join(line.split())
        return quote in line or (len(line)>20 and line in quote)
    if not quotes or not any(overlaps(quote,p['text']) for quote in quotes for p in ranked if p['id'].startswith('1:')):
        return None
    return {'findings':[{'finding':quote.rstrip('.')+'.',
                         'sources':[{'record_id':note['record_id'],'field':'text','quote':quote}]}
                        for quote in quotes],
            'missing':[]}
