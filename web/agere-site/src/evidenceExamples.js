// Deliberately authored demo records. These do not refer to a live patient,
// warehouse, or benchmark and are never passed to the Ask API.
export const examples = [
  {
    topic: 'Clinical chart',
    question: 'Did the corrected lab change the reported eGFR?',
    scope: 'Single chart · corrected result',
    answer: 'The eGFR was corrected from 74 to 72.',
    explanation: 'Both values refer to the same blood draw on June 12. The corrected value became available June 14. Before that date, the chart showed 74.',
    sources: [
      {kind: 'Original FHIR Observation', id: 'Observation/demo-egfr-original', evidence: 'Collected June 12. Reported June 12. Value 74 mL/min/1.73 m².'},
      {kind: 'Corrected FHIR Observation', id: 'Observation/demo-egfr-corrected', evidence: 'Collected June 12. Corrected June 14. Value 72 mL/min/1.73 m². Supersedes the original result.'},
    ],
    route: ['Chart lookup', 'Result version history', 'Exact observations'],
  },
  {
    topic: 'Population health',
    question: 'How many patients in our panel had a 30-day readmission?',
    scope: 'Attributed panel · 30-day measure',
    answer: '9 of 120 patients had a readmission.',
    explanation: 'The denominator counts distinct attributed patients with an eligible index discharge. Nine had a qualifying inpatient return within 30 days, a rate of 7.5%.',
    sources: [
      {kind: 'Attribution snapshot', id: 'demo.panel_snapshot_june', evidence: 'The June attribution snapshot defines membership. Of those members, 120 had an eligible index discharge.'},
      {kind: 'Encounter measure', id: 'demo.inpatient_returns_30d', evidence: 'Count of distinct attributed patients with a qualifying inpatient return within 30 days of their index discharge equals 9.'},
    ],
    route: ['Reviewed recipe', 'Native SQL', 'Denominator check'],
  },
  {
    topic: 'Referral follow-up',
    question: 'Was the nephrology referral completed?',
    scope: 'EHR + claims · follow-up',
    answer: 'The referral has evidence of a completed visit.',
    explanation: 'The office ordered nephrology on May 6. A June 3 specialist encounter is marked finished, and a matching claim records the same service date.',
    sources: [
      {kind: 'Referral order', id: 'ServiceRequest/demo-nephrology', evidence: 'Nephrology referral recorded on May 6.'},
      {kind: 'Specialist visit', id: 'Encounter/demo-nephrology-visit', evidence: 'June 3 nephrology encounter. Status is finished and the encounter references the referral order.'},
      {kind: 'Matching claim', id: 'Claim/demo-specialist-visit', evidence: 'June 3 specialist visit claim for the same patient and service date.'},
    ],
    route: ['Bottled workflow', 'Native SQL join', 'Exact record checks'],
  },
];
