const uiPaths={
 menu:'<path d="M4 6h16M4 12h16M4 18h16"/>',
 compass:'<circle cx="12" cy="12" r="9"/><path d="m16 8-3 5-5 3 3-5 5-3z"/>',
 folder:'<path d="M3 7V5h6l2 2h10v13H3z"/>',
 board:'<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16M15 4v16M6 8v5M12 8v8M18 8v3"/>',
 database:'<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 4 16 4 16 0V5M4 12c0 4 16 4 16 0"/>',
 activity:'<path d="M3 17V7m6 10V4m6 13v-7m6 7V2M2 21h20"/>',
 search:'<circle cx="10" cy="10" r="6"/><path d="m15 15 6 6"/>',
 users:'<circle cx="9" cy="8" r="3"/><path d="M3 21v-3a6 6 0 0 1 12 0v3M17 5a3 3 0 0 1 0 6M21 21v-3a6 6 0 0 0-3-5"/>',
 cost:'<path d="M12 2v20M17 6H9a4 4 0 0 0 0 8h6a3 3 0 0 1 0 6H6"/>',
 clock:'<circle cx="12" cy="12" r="9"/><path d="M12 7v6l4 2"/>',
 curve:'<path d="M3 3v18h18M6 7h4v4h4v5h6"/>',
 check:'<path d="m12 3 8 3v6c0 5-8 9-8 9s-8-4-8-9V6zM8 12l3 3 5-6"/>',
 file:'<path d="M14 3H5v18h14V8zM14 3v6h5M8 13h8M8 17h5"/>'
};
function uiIcon(name){return '<svg class="ui-icon" viewBox="0 0 24 24" aria-hidden="true">'+(uiPaths[name]||uiPaths.file)+'</svg>'}
function hydrateUI(){document.querySelectorAll('[data-ui-icon]').forEach(e=>e.innerHTML=uiIcon(e.dataset.uiIcon))}

function workspaceHref(route, id, scoped = true) {
 const url = new URL(route, location.origin);
 if (scoped && /^ANS-[0-9a-f]{24}$/.test(id || '')) url.searchParams.set('context', id);
 return url.pathname + url.search + url.hash;
}

const workspaceNavigation = (() => {
 const nav = document.getElementById('workspace-navigation');
 const toggle = document.querySelector('.wc-shell-toggle');
 const shade = document.querySelector('.wc-shell-shade');
 const compact = matchMedia('(max-width: 800px)');
 const closeButton = nav.querySelector('.wc-shell-close');
 const page = document.querySelector('.wc-shell-page');
 let open = false;
 function setOpen(next, restoreFocus = false) {
  open = compact.matches && next;
  document.body.classList.toggle('wc-shell-open', open);
  nav.inert = compact.matches && !open;
  page.inert = open;
  shade.hidden = !open;
  toggle.setAttribute('aria-expanded', String(open));
  if (open) closeButton.focus();
  else if (restoreFocus && compact.matches) toggle.focus();
 }
 toggle.addEventListener('click', () => setOpen(!open, true));
 closeButton.addEventListener('click', () => setOpen(false, true));
 shade.addEventListener('click', () => setOpen(false, true));
 compact.addEventListener('change', () => {
  const restoreFocus = nav.contains(document.activeElement);
  setOpen(false, restoreFocus);
 });
 document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && open) setOpen(false, true);
 });
 nav.addEventListener('click', event => {
  if (!open || !event.target.closest('[data-page], [data-view], [data-turn], #newconv')) return;
  setOpen(false);
  // Page handlers can move focus to the composer or the newly selected view.
  if (nav.contains(document.activeElement) || document.activeElement === document.body) toggle.focus();
 });
 function context(id) {
  document.querySelectorAll('[data-app-route], [data-context-route]').forEach(link => {
   link.href = workspaceHref(link.dataset.appRoute || link.dataset.contextRoute, id,
    link.dataset.appLink !== 'program');
  });
 }
 context(new URLSearchParams(location.search).get('context'));
 hydrateUI();
 setOpen(false);
 return {context};
})();
