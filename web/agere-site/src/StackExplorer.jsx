import React, {useState} from 'react';
import {ArrowUpRight, ChevronDown, Search} from 'lucide-react';
import {layers, routeUsage, sourceBase} from './stackComponents.js';

const allLayer = {id: 'all', name: 'All components'};
const filters = [allLayer, ...layers];
const inventoryUrl = sourceBase + 'config/agere/component_ledger.json';

function Component({component}) {
  return <details className="component">
    <summary>
      <span><strong>{component.name}</strong><span>{component.role}</span></span>
      <ChevronDown className="component-chevron" size={18} aria-hidden="true"/>
    </summary>
    <div className="component-body">
      <dl>
        <div><dt>Accuracy</dt><dd>{component.accuracy}</dd></div>
        <div><dt>Cost &amp; tokens</dt><dd>{component.cost}</dd></div>
      </dl>
      {component.availability && <p className="component-availability">{component.availability}</p>}
      <a className="component-source" href={sourceBase + component.source}>
        View source <ArrowUpRight size={13} aria-hidden="true"/>
        <span className="sr-only"> for {component.name}</span>
      </a>
    </div>
  </details>;
}

function ComponentList() {
  const [filter, setFilter] = useState('routing');
  const [query, setQuery] = useState('');
  const term = query.trim().toLowerCase();
  const groups = layers
    .filter(layer => filter === allLayer.id || layer.id === filter)
    .map(layer => ({
      ...layer,
      components: layer.components.filter(component =>
        !term || [component.name, component.role, component.accuracy, component.cost]
          .some(value => value.toLowerCase().includes(term)),
      ),
    }))
    .filter(layer => layer.components.length > 0);
  const count = groups.reduce((total, layer) => total + layer.components.length, 0);

  function search(value) {
    setQuery(value);
    setFilter(allLayer.id);
  }

  return <>
    <div className="component-controls">
      <div role="group" aria-label="Filter components by stage" className="component-filters">
        {filters.map(({id, name}) => <button key={id} type="button" aria-pressed={filter === id}
          onClick={() => { setFilter(id); setQuery(''); }}>{name}</button>)}
      </div>
      <label className="component-search">
        <Search size={17} aria-hidden="true"/>
        <span className="sr-only">Search components</span>
        <input type="search" placeholder="Find a component" value={query}
          onChange={event => search(event.target.value)}/>
      </label>
    </div>
    <p className="component-count" role="status">{count} {count === 1 ? 'component' : 'components'}</p>
    {groups.map(layer => <section className="component-layer" key={layer.id} aria-labelledby={'layer-' + layer.id}>
      <h3 id={'layer-' + layer.id}>{layer.name}</h3>
      <p>{layer.description}</p>
      <div className="component-grid">
        {layer.components.map(component => <Component key={component.name} component={component}/>)}
      </div>
    </section>)}
    {!count && <p className="component-empty">No components match that search.</p>}
    <a className="component-inventory" href={inventoryUrl}>Full engineering inventory <ArrowUpRight size={15} aria-hidden="true"/></a>
  </>;
}

function StackMeasurement() {
  return <div className="stack-measurement">
    <section className="token-explainer" aria-labelledby="tokens-title">
      <h3 id="tokens-title">Where the tokens go</h3>
      <dl>
        <div><dt>Avoid the call.</dt><dd>Native SQL, a compatible bottle, or an exact cache hit can finish without new hosted tokens.</dd></div>
        <div><dt>Shrink the prompt.</dt><dd>Retrieval selects fields and passages. System One can make a typed decision over that evidence. Escalation can send only the part that still needs work.</dd></div>
        <div><dt>Account for the cost.</dt><dd>Count metered input, output, cached tokens, and retries when usage is reported. Local readers still use compute and time. On this run, $0.01120 across 40 complete Agere answers was about $0.00028 in model spend per complete answer.</dd></div>
      </dl>
    </section>
    <section className="route-usage" aria-labelledby="route-usage-title">
      <h3 id="route-usage-title">What actually ran</h3>
      <p>Questions with each component recorded on the 40-question synthetic run at <code>2aa6f593</code>.</p>
      <dl>
        {routeUsage.map(([label, count]) => <div key={label}>
          <dt>{label}</dt>
          <dd><span className="usage-bar" aria-hidden="true"><i style={{width: (count / 40 * 100) + '%'}}/></span><strong>{count}/40</strong></dd>
        </div>)}
      </dl>
      <p>Counts overlap. A recorded component can help plan, read, or review a result. Completed answers and exact citations are scored in the <a href="#benchmark">matched benchmark</a>.</p>
    </section>
  </div>;
}

export function StackExplorer() {
  return <section id="stack" className="section stack" aria-labelledby="stack-title">
    <div className="wrap">
      <div className="section-heading">
        <div>
          <span className="eyebrow"><span className="section-line"/> Architecture</span>
          <h2 id="stack-title">Inside the Agere stack.</h2>
        </div>
        <p>Explore what each component does, which errors it helps prevent, and how it can save model calls or tokens.</p>
      </div>
      <ComponentList/>
      <StackMeasurement/>
      <div className="component-results">
        <article>
          <h3>What MedGemma 2 added</h3>
          <p>On 594 synthetic discharges, better note linking paired with local MedGemma 2 recovered seven missed follow-up plans with their exact quoted evidence. The combined workflow went from 417 to 424 correct plans out of 424, with zero hosted calls.</p>
        </article>
        <article>
          <h3>What bottling reused</h3>
          <p>In the Open Agere referral release checks at <code>4f06431</code>, all eight answers kept exact original EHR and claims citations. Six reused a scoped bottle. None used a hosted model.</p>
        </article>
      </div>
    </div>
  </section>;
}
