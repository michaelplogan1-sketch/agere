"""Navigation and shared presentation for the installed clinical workspace."""
import html
import re
from pathlib import Path

ASSETS = Path(__file__).parent / 'assets'
CONTEXT_ID = re.compile(r'ANS-[0-9a-f]{24}')

# Keys are stable across navigation, including the in-page views in /ask.
PAGES = (
    ('explore', 'Ask your data', '/ask', 'compass'),
    ('chart', 'Patient charts', '/my-chart', 'activity'),
    ('patients', 'Patient populations', '/ask#patients', 'users'),
    ('program', 'CKD program example', '/ask?app=ckd#program', 'curve'),
    ('work', 'Review & work', '/action-center', 'board'),
    ('saved', 'Saved answers', '/ask#saved', 'folder'),
    ('gallery', 'Gallery', '/ask#gallery', 'file'),
    ('data', 'Sources', '/ask#data', 'database'),
    ('review', 'Source review', '/learn', 'check'),
)


def palette_css():
    return (ASSETS / 'workspace_palette.css').read_text()


def shell_css():
    return palette_css() + (ASSETS / 'application_shell.css').read_text()


def nav_script():
    return (ASSETS / 'application_shell.js').read_text()


def navigation(active, context=None, extra='', *, interactive=False, exhibit=False, help_button=''):
    context = context if CONTEXT_ID.fullmatch(context or '') else None
    links = []
    for key, label, path, icon in PAGES:
        if key == 'chart' and not exhibit:
            continue
        selected = ' aria-current="page"' if key == active else ''
        count = '<span id="saved-count" class="nav-number"></span>' if interactive and key == 'saved' else ''
        label = f'<span data-ui-icon="{icon}"></span>{html.escape(label)}{count}'
        if interactive and key in {'explore', 'patients', 'saved', 'gallery', 'data'}:
            link = f'<button type="button" data-page="{key}"{selected}>{label}</button>'
        else:
            base, separator, fragment = path.partition('#')
            scoped = context and key != 'program'
            href = base + (('&' if '?' in base else '?') + 'context=' + context if scoped else '') + separator + fragment
            link = (f'<a data-app-link="{key}" data-app-route="{html.escape(path)}" '
                    f'href="{html.escape(href)}"{selected}>{label}</a>')
        links.append(link)
    new_question = '<button id="newconv" type="button" class="wc-shell-new"><span aria-hidden="true">+</span> New conversation</button>' if interactive else '<a class="wc-shell-new" href="/ask?new=1"><span aria-hidden="true">+</span> New conversation</a>'
    return ('<aside id="workspace-navigation" class="wc-shell-nav" aria-label="Main navigation">'
            '<div class="wc-shell-brand-row"><a class="wc-shell-brand" href="/ask" aria-label="Wollstonecraft home">'
            '<svg aria-hidden="true" viewBox="0 0 32 32" fill="none"><path d="m4 8 5 16 7-12 7 12 5-16M9 24h14" stroke="currentColor" stroke-width="2.5" stroke-linejoin="round"/></svg>'
            '<div>Wollstonecraft<small>Clinical intelligence</small></div></a>'
            '<button type="button" class="wc-shell-close" aria-label="Close navigation">×</button></div>'
            + new_question + '<nav class="wc-shell-links" aria-label="Workspace">' + ''.join(links) + '</nav>' + extra +
            '<div class="wc-shell-foot"><span class="wc-environment-dot" aria-hidden="true"></span>'
            '<span>Synthetic data</span>' + help_button + '</div></aside>'
            '<button type="button" class="wc-shell-shade" hidden tabindex="-1" aria-label="Close navigation"></button>')


def header(title, *, title_id=None, actions=''):
    label_id = f' id="{html.escape(title_id)}"' if title_id else ''
    return ('<header class="wc-shell-header"><button type="button" class="wc-shell-toggle" '
            'aria-label="Open navigation" aria-expanded="false" aria-controls="workspace-navigation">'
            '<span data-ui-icon="menu"></span></button><div class="wc-shell-location"><span>Workspace</span>'
            '<span aria-hidden="true">/</span><strong' + label_id + '>' + html.escape(title) + '</strong></div>'
            '<div class="wc-shell-actions">' + actions + '</div></header>')


def wrap(page, *, active, title, context=None, exhibit=False):
    """Give a standalone workspace page the application navigation."""
    if not re.search(r'<body\b[^>]*>', page):
        page = re.sub(r'(<html\b[^>]*>)', r'\1<head>', page, count=1)
        page = page.replace('</style>', '</style></head><body>', 1)
        page = page.replace('</html>', '</body></html>')
    page = re.sub(r'<title>.*?</title>', '<title>Wollstonecraft · '+html.escape(title)+'</title>', page, count=1, flags=re.S)
    page = page.replace('</style>', shell_css()+'</style>', 1)
    start = navigation(active, context, exhibit=exhibit) + '<div class="wc-shell-page">' + header(title)
    page = re.sub(r'<body\b[^>]*>', lambda match: match[0] + start, page, count=1)
    return page.replace('</body>', '</div><script>' + nav_script() + '</script></body>')
