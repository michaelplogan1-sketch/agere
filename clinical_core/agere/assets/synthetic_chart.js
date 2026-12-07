(() => {
 const field = id => document.getElementById(id);
 const node = (tag, value) => {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  return element;
 };
 const form = field('chart-question'), input = field('q'), button = form.querySelector('button');
 const resume = field('resume'), detail = field('detail'), resumeButton = resume.querySelector('button');
 const status = field('chart-status'), answer = field('chart-answer');
 const exercise = node('section');
 exercise.setAttribute('aria-label', 'Synthetic follow-through');
 answer.after(exercise);
 let pending = null;

 form.addEventListener('submit', event => {
  event.preventDefault();
  const question = input.value.trim();
  if (question && !button.disabled) send({question}, question);
 });
 input.addEventListener('keydown', event => {
  if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
   event.preventDefault();
   form.requestSubmit();
  }
 });
 resume.addEventListener('submit', event => {
  event.preventDefault();
  const text = detail.value.trim();
  if (text) reply({text});
 });

 function reply(response) {
  if (!pending || button.disabled) return;
  send({conversation_id: pending.conversation_id, clarification_id: pending.id, response},
   pending.original_question);
 }

 function table(columns, rows, title) {
  const wrap = node('div'), table = node('table');
  wrap.className = 'chart-table-scroll';
  if (title) table.createCaption().textContent = title;
  const header = table.createTHead().insertRow();
  for (const value of columns) {
   const cell = node('th', value);
   cell.scope = 'col';
   header.append(cell);
  }
  const body = table.createTBody();
  for (const values of rows) {
   const row = body.insertRow();
   for (const value of values) {
    const text = value == null ? '—' : typeof value === 'object' ? JSON.stringify(value) : String(value);
    row.append(node('td', text));
   }
  }
  wrap.tabIndex = 0;
  wrap.setAttribute('role', 'region');
  wrap.setAttribute('aria-label', title || 'Supporting rows');
  wrap.append(table);
  return wrap;
 }

 function evidence(data) {
  const container = field('rows');
  container.replaceChildren();
  for (const item of data.evidence_tables || []) {
   container.append(table(item.columns, item.rows, item.title));
   if (!item.rows.length) container.append(node('p', 'No matching source rows.'));
  }
  const rows = (data.rows || []).filter(row => row && typeof row === 'object');
  if (rows.length) {
   const details = node('details'), columns = Object.keys(rows[0]);
   details.append(node('summary', 'Supporting rows (' + rows.length + ')'),
    table(columns, rows.map(row => columns.map(key => row[key]))));
   container.append(details);
  }
  if (data.execution_path?.length) {
   const details = node('details'), list = node('ol');
   list.append(...data.execution_path.map(step => node('li', step)));
   details.append(node('summary', 'How Agere answered'), list);
   container.append(details);
  }
  field('chart-evidence').hidden = !container.childElementCount;
 }

 function continuation(card) {
  pending = card || null;
  resume.hidden = !pending;
  field('choices').replaceChildren();
  detail.value = '';
  if (!pending) return;
  field('resumePrompt').textContent = pending.question;
  for (const option of pending.options || []) {
   const choice = node('button', option.label);
   choice.type = 'button';
   choice.className = 'wc-control';
   choice.addEventListener('click', () => reply({option_id: option.id}));
   field('choices').append(choice);
  }
  resume.querySelector('label').hidden = !!pending.options_only;
  resume.querySelector('.chart-continuation-controls').hidden = !!pending.options_only;
 }

 function modelUsage(data) {
  const attempts = data.usage?.attempts || [];
  if (!attempts.some(item => item.subscription_turns > 1)) return (data.model_calls ?? 'Unknown') + ' model calls';
  const turns = attempts.reduce((total, item) => total + (item.subscription_turns || 0), 0);
  return (data.model_calls ?? 'Unknown') + ' model sessions · ' + turns + ' subscription turns';
 }

 function showAnswer(data, question, seconds) {
  continuation(data.clarification);
  const heading = pending
   ? (data.status === 'unfinished' || pending.slot === 'chart_interpretation' ? 'Question unfinished' : 'Clarification needed')
   : (data.status === 'answered' ? 'Answer' : 'What the chart supports');
  field('chart-original').textContent = pending?.original_question || question;
  field('heading').textContent = heading;
  field('result').textContent = data.answer ?? '';
  const limits = field('chart-limits');
  limits.querySelector('ul').replaceChildren(...(data.caveats || []).map(text => node('li', text)));
  limits.hidden = !data.caveats?.length;
  evidence(data);
  const cost = data.known_usd == null ? 'Cost unknown' : '$' + data.known_usd.toFixed(4) + (data.pricing_complete ? '' : ' known');
  field('cost').textContent = [data.patient, data.route, modelUsage(data), cost, seconds + ' seconds'].filter(Boolean).join(' · ');
  answer.hidden = false;
  status.textContent = heading + '.';
  status.dataset.state = 'ready';
  exercise.replaceChildren();
  if (data.follow_through) {
   const start = node('button', 'Open synthetic follow-through');
   start.type = 'button';
   start.addEventListener('click', () => advanceExercise(start, {action: 'start', reference: data.follow_through.reference}));
   exercise.append(start);
  }
 }

 async function advanceExercise(control, payload) {
  const generation = exercise.firstChild;
  exercise.querySelectorAll('button').forEach(item => item.disabled = true);
  try {
   const response = await fetch('/api' + location.pathname + '/follow-through', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({...payload, chart_source_sha256: field('main').dataset.chartSource})
   });
   const task = await response.json();
   if (!response.ok) throw Error(task.error || 'The simulated task could not advance');
   if (exercise.firstChild !== generation) return;
   exercise.replaceChildren(node('h3', 'Synthetic follow-through'),
    node('p', task.stage.replaceAll('_', ' ')));
   const events = node('ol');
   for (const event of task.events) {
    const detail = event.appointment ? ' · ' + event.appointment.date + ' · ' + event.appointment.id
     : event.outcome ? ' · ' + event.outcome.record_id + ' · ' + event.outcome.appointment_id : '';
    events.append(node('li', event.action.replaceAll('_', ' ') + detail));
   }
   if (events.childElementCount) exercise.append(events);
   for (const action of task.next_actions) {
    const step = node('button', action.label);
    const command = {action: action.id, task_id: task.id, revision: task.revision, request_id: crypto.randomUUID()};
    step.type = 'button';
    step.addEventListener('click', () => advanceExercise(step, command));
    exercise.append(step);
   }
  } catch (error) {
   if (exercise.firstChild !== generation) return;
   status.textContent = error.message;
   exercise.querySelectorAll('button').forEach(item => item.disabled = false);
   control.focus();
  }
 }

 async function send(payload, question) {
  button.disabled = true;
  resume.querySelectorAll('button').forEach(control => control.disabled = true);
  delete status.dataset.state;
  status.textContent = payload.question ? 'Reading the chart…' : 'Continuing with saved evidence…';
  answer.setAttribute('aria-busy', 'true');
  const start = performance.now();
  try {
   const res = await fetch('/api' + location.pathname + '/ask', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({...payload, chart_source_sha256: field('main').dataset.chartSource})
   });
   const data = await res.json();
   if (!res.ok) throw Error(data.error || 'The chart could not be read');
   showAnswer(data, question, ((performance.now() - start) / 1000).toFixed(1));
  } catch (error) {
   status.textContent = 'Question unfinished. ' + error.message;
  } finally {
   answer.removeAttribute('aria-busy');
   button.disabled = false;
   resumeButton.disabled = false;
   resume.querySelectorAll('#choices button').forEach(control => control.disabled = false);
  }
 }
})();
