import type {ReactNode} from 'react';
import {Contrast, ExternalLink, Menu, Search, X} from 'lucide-react';
import {base, type Page} from './types.js';

const repository = 'https://github.com/CCimen/review-agent';
const sections = {
  'Start here': ['overview', 'getting-started', 'how-reviews-work', 'documentation-review', 'example-review'],
  'Set up': [
    'deployment', 'github-app-pilot', 'ai-assisted-setup', 'behavior-ownership',
    'repository-context', 'code-graph', 'admin-panel', 'team-access-and-model-accounts',
  ],
  Operate: ['operations', 'feedback-and-decisions', 'security', 'faq'],
  Reference: ['roadmap'],
};

const primary = {
  Docs: 'overview',
  Deploy: 'deployment',
  Operate: 'operations',
  Capabilities: 'roadmap',
};

const footer = {
  'Start here': {'Getting started': 'getting-started', 'How reviews work': 'how-reviews-work'},
  'Set up': {
    Deploy: 'deployment',
    'GitHub App setup': 'github-app-pilot',
    'Set up with an agent': 'ai-assisted-setup',
    'Configure behavior': 'behavior-ownership',
  },
  Operate: {Operations: 'operations', 'Security model': 'security'},
  Project: {Capabilities: 'roadmap', FAQ: 'faq'},
};

// Apply the saved preference before the stylesheet paints, even on a deep link.
const initialTheme = `{
  let theme;
  try { theme = localStorage.getItem('theme'); } catch {}
  document.documentElement.dataset.theme = theme === 'dark' || theme === 'light'
    ? theme : matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}`;

export default function Layout({page, docs, children}: {
  page: Page;
  docs: Page[];
  children: ReactNode;
}) {
  const bySlug = new Map(docs.map(doc => [doc.url, doc]));
  const groups = Object.entries(sections).map(([label, slugs]) => ({
    label,
    pages: slugs.map(slug => {
      const url = '/docs/' + slug;
      const doc = bySlug.get(url);
      if (!doc) throw new Error('Missing or repeated navigation entry: ' + url);
      bySlug.delete(url);
      return doc;
    }),
  }));
  if (bySlug.size) throw new Error('Missing from navigation: ' + [...bySlug.keys()].join(', '));

  const ordered = groups.flatMap(group => group.pages);
  const position = ordered.findIndex(doc => doc.url === page.url);
  const section = groups.find(group => group.pages.includes(ordered[position]));
  const previous = ordered[position - 1];
  const next = ordered[position + 1];
  const headings = page.headings?.filter(heading => heading.level === 2 || heading.level === 3);
  const links = (items: Record<string, string>) => Object.entries(items).map(([label, slug]) => (
    <a key={slug} href={base + '/docs/' + slug}
       aria-current={page.url === '/docs/' + slug ? 'page' : undefined}>{label}</a>
  ));
  const github = <a href={repository}>GitHub <ExternalLink size={14} aria-hidden="true" /></a>;
  const guides = groups.map(({label, pages}) => (
    <details key={label} open>
      <summary>{label}</summary>
      {pages.map(doc => (
        <a key={doc.url} href={base + doc.url} aria-current={doc.url === page.url ? 'page' : undefined}>
          {doc.label ?? doc.title}
        </a>
      ))}
    </details>
  ));

  return (
    <html lang="en">
      <head>
        <meta charSet="utf-8" />
        <meta name="viewport" content="width=device-width, initial-scale=1" />
        <title>{page.url === '/' ? page.title : page.title + ' | Review Agent'}</title>
        <meta name="description" content={page.description} />
        <link rel="canonical" href={'https://ccimen.github.io' + base + page.url} />
        <script>{initialTheme}</script>
        <link rel="stylesheet" href={base + '/site.css'} />
        <script defer src={base + '/site.js'} />
      </head>
      <body>
        <a className="skip" href="#main-content">Skip to main content</a>
        <header className="navbar">
          <button popoverTarget="mobile-menu" aria-label="Open menu"><Menu aria-hidden="true" /></button>
          <nav id="mobile-menu" popover="auto" aria-label="Site menu">
            <button popoverTarget="mobile-menu" popoverTargetAction="hide"><X aria-hidden="true" /> Close menu</button>
            {links(primary)}
            {github}
            {guides}
          </nav>
          <a className="brand" href={base + '/'}>Review Agent</a>
          <nav aria-label="Main" className="primary">{links(primary)}{github}</nav>
          <button id="theme-toggle" aria-label="Dark theme" hidden>
            <Contrast size={20} aria-hidden="true" />
          </button>
          <form className="site-search" role="search" method="get" action={base + '/search'}>
            <button type="submit" aria-label="Search"><Search size={18} aria-hidden="true" /></button>
            <input id="docs-search" type="search" name="q" placeholder="Search"
                   aria-label="Search documentation" aria-keyshortcuts="Meta+k Control+k" autoComplete="off" />
            <kbd aria-hidden="true" />
          </form>
        </header>
        {page.source ? (
          <div className="docs">
            <nav className="sidebar" aria-label="Documentation">
              <details open>
                <summary>Guides</summary>
                {guides}
              </details>
            </nav>
            <main id="main-content">
              <nav className="crumbs" aria-label="Breadcrumb">
                <a href={base + '/'}>Home</a> / {section?.label} / {page.label ?? page.title}
              </nav>
              {headings?.length ? (
                <details className="toc" open>
                  <summary>On this page</summary>
                  <nav aria-label="On this page">
                    {headings.map(({id, title, level}) => (
                      <a key={id} href={'#' + id} className={level === 3 ? 'sub' : undefined}>{title}</a>
                    ))}
                  </nav>
                </details>
              ) : null}
              <article className="theme-doc-markdown">{children}</article>
              <a href={repository + '/edit/main/' + page.source}>Edit this page on GitHub</a>
              <nav className="pagination" aria-label="Page navigation">
                {previous && <a rel="prev" href={base + previous.url}>Previous<strong>{previous.label ?? previous.title}</strong></a>}
                {next && <a rel="next" href={base + next.url}>Next<strong>{next.label ?? next.title}</strong></a>}
              </nav>
            </main>
          </div>
        ) : children}
        <footer>
          <nav aria-label="Footer">
            {Object.entries(footer).map(([label, items]) => (
              <div key={label}>
                <strong>{label}</strong>
                {label === 'Project' && <a href={repository}>Source on GitHub</a>}
                {links(items)}
              </div>
            ))}
          </nav>
          <p>Documentation for Review Agent. Runtime credentials never reach this site.</p>
        </footer>
      </body>
    </html>
  );
}
