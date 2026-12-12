import React, {useState} from 'react';
import {createRoot} from 'react-dom/client';
import {
  Activity, ArrowDown, ArrowRight, ArrowUpRight,
  ChevronDown, ClipboardList, Database, FileSearch, Github,
  Layers3, ListFilter, Route, Workflow,
} from 'lucide-react';
import {examples} from './evidenceExamples.js';
import {StackExplorer} from './StackExplorer.jsx';
import heroImage from './assets/agere-evidence-stack.webp';
import './landing.css';

const repository = 'https://github.com/michaelplogan1-sketch/agere';
const installUrl = repository + '#first-run';
const publicSite = import.meta.env.MODE === 'github-pages';

function Brand() {
  return <a className="brand" href="#top" aria-label="Agere home">
    <span className="brand-mark"><Layers3 size={20} strokeWidth={2.3} aria-hidden="true"/></span>
    Agere<span className="brand-dot">.</span>
  </a>;
}

function AppLink({href = '/ask', children = 'Open Agere', className = 'button button-primary'}) {
  return <a className={className} href={href}>{children}<ArrowUpRight size={17} aria-hidden="true"/></a>;
}

function Hero({askUrl, askLabel}) {
  return <section className="hero" aria-labelledby="hero-title">
    <div className="hero-art" aria-hidden="true">
      <img src={heroImage} alt="" width="1672" height="941" fetchPriority="high"/>
    </div>
    <div className="wrap hero-content">
      <div className="hero-label"><span className="signal"/>Healthcare analytics</div>
      <h1 id="hero-title">Healthcare answers<br className="desktop-break"/> you can <em>trace.</em></h1>
      <p>Ask across charts, claims, and warehouse data. Follow each finding to the records that support it and see how Agere got there.</p>
      <div className="hero-actions">
        <a className="button button-primary" href="#explore">Explore an answer <ArrowDown size={17} aria-hidden="true"/></a>
        <AppLink href={askUrl} className="button button-secondary">{askLabel}</AppLink>
      </div>
    </div>
  </section>;
}

function SourceBar() {
  return <div className="source-bar">
    <div className="wrap source-inner">
      <span className="source-label">Data Agere can read</span>
      <ul>
        <li><FileSearch aria-hidden="true"/> EHR &amp; FHIR</li>
        <li><ClipboardList aria-hidden="true"/> Claims &amp; remittance</li>
        <li><Database aria-hidden="true"/> Healthcare warehouses</li>
      </ul>
    </div>
  </div>;
}

const exampleIcons = [Activity, ListFilter, Workflow];

function EvidenceExplorer() {
  const [selected, setSelected] = useState(0);
  const example = examples[selected];

  return <section id="explore" className="section explorer" aria-labelledby="explore-title">
    <div className="wrap">
      <div className="section-heading">
        <div>
          <span className="eyebrow"><span className="section-line"/> Interactive demo</span>
          <h2 id="explore-title">Follow the evidence.</h2>
        </div>
        <p>Choose a question, open the supporting records, and see which parts of the stack can answer it.</p>
      </div>
      <div className="explorer-layout">
        <div className="scenario-list" role="group" aria-label="Choose a synthetic example">
          {examples.map(({topic, question}, index) => {
            const Icon = exampleIcons[index];
            return <button key={topic} type="button" className="scenario" aria-pressed={selected === index}
              aria-controls="example-result" onClick={() => setSelected(index)}>
              <span className="scenario-icon"><Icon size={20} aria-hidden="true"/></span>
              <span><strong>{topic}</strong><span>{question}</span></span>
              <ArrowRight className="scenario-arrow" size={17} aria-hidden="true"/>
            </button>;
          })}
          <p className="example-note">Illustrative synthetic records. No model runs when you switch examples.</p>
        </div>
        <div className="result" id="example-result">
          <div className="result-top">
            <span><span className="status-dot"/> Example answer</span>
            <span>{example.scope}</span>
          </div>
          <div className="result-content">
            <div aria-live="polite" aria-atomic="true" className="result-announcement">
              <h3>{example.answer}</h3>
              <p>{example.explanation}</p>
            </div>
            <div key={example.topic} className="result-sources">
              <h4>Source records</h4>
              {example.sources.map(({kind, id, evidence}) => <details className="source-record" key={id}>
                <summary><FileSearch size={17} aria-hidden="true"/><span><strong>{kind}</strong><code>{id}</code></span><ChevronDown size={16} className="source-chevron" aria-hidden="true"/></summary>
                <p>{evidence}</p>
              </details>)}
            </div>
            <div className="result-route">
              <h4><Route size={17} aria-hidden="true"/> Example route</h4>
              <ol>{example.route.map((step, index) => <li key={step}>
                {index > 0 && <ArrowRight size={12} aria-hidden="true"/>}<span>{step}</span>
              </li>)}</ol>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>;
}

function Benchmark() {
  return <section id="benchmark" className="benchmark" aria-labelledby="benchmark-title">
    <div className="wrap benchmark-inner">
      <div>
        <span className="eyebrow"><span className="section-line"/> Measured results</span>
        <h2 id="benchmark-title">40 questions. 40 complete.</h2>
        <p>On a 40-question synthetic chart and warehouse benchmark, Agere matched read-only Haiku on complete answers and exact citations at about one-tenth of the metered model cost.</p>
      </div>
      <div className="benchmark-scorecard">
        <table>
          <caption>Matched benchmark on Agere build <code>2aa6f593</code></caption>
          <thead><tr><th scope="col">Stack or control</th><th scope="col">Complete</th><th scope="col">Exact cites</th><th scope="col">Model cost</th></tr></thead>
          <tbody>
            <tr><th scope="row">Agere</th><td>40/40</td><td>27/27</td><td>$0.01120</td></tr>
            <tr><th scope="row">Read-only Haiku</th><td>40/40</td><td>27/27</td><td>$0.11952</td></tr>
            <tr><th scope="row">Read-only Luna</th><td>36/40</td><td>25/27</td><td>$0.10044</td></tr>
          </tbody>
        </table>
        <p>Exact citations were scored on the 27 tasks that required them. Five Agere questions used Haiku. Metered model cost excludes local hardware and operations.</p>
      </div>
    </div>
  </section>;
}

function Footer({askUrl, askLabel}) {
  return <>
    <section id="ask" className="ask-cta" aria-labelledby="ask-title">
      <div className="wrap ask-inner">
        <div>
          <span className="eyebrow"><span className="section-line"/> Agere workspace</span>
          <h2 id="ask-title">{publicSite ? 'Run Agere locally.' : 'Put your question to Agere.'}</h2>
          <p>{publicSite ? 'Use the GitHub setup guide to connect a local workspace.' : 'Explore a synthetic chart, measure a cohort, or trace a claim.'}</p>
        </div>
        <AppLink href={askUrl}>{askLabel}</AppLink>
      </div>
    </section>
    <footer className="footer">
      <div className="wrap footer-inner">
        <Brand/>
        <nav aria-label="Footer navigation">
          {publicSite ? <>
            <a href="#explore">Interactive demo</a>
            <a href="#stack">The stack</a>
            <a href="#benchmark">Benchmark</a>
          </> : <>
            <a href="/ask#saved">Saved analyses</a>
            <a href="/action-center">Follow-up work</a>
            <a href="/learn">Source review</a>
          </>}
          <a href={repository}>GitHub <ArrowUpRight size={14} aria-hidden="true"/></a>
        </nav>
        <span>Synthetic data demo</span>
      </div>
    </footer>
  </>;
}

function App() {
  const context = new URLSearchParams(window.location.search).get('context');
  const hasSavedAnswer = !publicSite && /^ANS-[0-9a-f]{24}$/.test(context || '');
  const askUrl = publicSite ? installUrl : hasSavedAnswer ? '/ask?context=' + encodeURIComponent(context) : '/ask';
  const askLabel = publicSite ? 'Run locally' : hasSavedAnswer ? 'Resume saved answer' : 'Open Agere';

  return <div id="top">
    <a href="#main" className="skip-link">Skip to content</a>
    <header className="site-header">
      <div className="wrap header-inner">
        <Brand/>
        <nav aria-label="Main navigation">
          <a href="#explore">Explore</a>
          <a href="#stack">The stack</a>
        </nav>
        <div className="header-actions">
          <a className="github-link" href={repository}><Github size={17} aria-hidden="true"/> GitHub</a>
          <AppLink href={askUrl} className="button button-header">{askLabel}</AppLink>
        </div>
      </div>
    </header>
    <main id="main">
      <Hero askUrl={askUrl} askLabel={askLabel}/>
      <SourceBar/>
      <EvidenceExplorer/>
      <Benchmark/>
      <StackExplorer/>
    </main>
    <Footer askUrl={askUrl} askLabel={askLabel}/>
  </div>;
}

createRoot(document.getElementById('root')).render(<App/>);
