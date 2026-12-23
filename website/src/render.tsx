import {existsSync} from 'node:fs';
import type {ReactNode} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {parse, type DefaultTreeAdapterTypes} from 'parse5';
import {documents} from './documents.js';
import Layout from './Layout.js';
import Home from './pages/index.js';
import {base, type Page} from './types.js';

type Node = DefaultTreeAdapterTypes.Node;
type Section = {u: string; h: string; title: string; page: string; text: string};

function inspectPage(page: Page, html: string) {
  const ids = new Set<string>();
  const links: string[] = [];
  const sections: Section[] = [];
  function visit(node: Node, inArticle = false) {
    if (node.nodeName === '#text' && 'value' in node && inArticle) {
      sections.at(-1)!.text += node.value;
    }
    if ('tagName' in node) {
      const attr = (name: string) => node.attrs.find(item => item.name === name)?.value;
      const id = attr('id');
      if (id) {
        if (ids.has(id)) throw new Error(page.url + ' has duplicate ID ' + id);
        ids.add(id);
      }
      const link = attr('href') ?? attr('src') ?? attr('action');
      if (link) links.push(link);
      if (node.tagName === 'article' && page.source) {
        inArticle = true;
        sections.push({u: base + page.url, h: '', page: page.title, title: page.title, text: ''});
      }
      if (inArticle && id && ['h2', 'h3'].includes(node.tagName)) {
        const heading = page.headings!.find(heading => heading.id === id)!;
        sections.push({u: base + page.url, h: '#' + id, page: page.title, title: heading.title, text: ''});
        // Check links in the heading without copying its title into the excerpt.
        inArticle = false;
      }
    }
    if ('childNodes' in node) for (const child of node.childNodes) visit(child, inArticle);
  }
  visit(parse(html));
  return {ids, links, sections};
}

export function renderSite() {
  const docs = documents();
  const files = new Map<string, string>();
  const pages = new Map<string, ReturnType<typeof inspectPage>>();
  function write(page: Page, content: ReactNode) {
    const html = '<!doctype html>' + renderToStaticMarkup(<Layout page={page} docs={docs}>{content}</Layout>);
    files.set(page.url === '/' ? 'index.html' : page.url.slice(1) + '.html', html);
    pages.set(base + page.url, inspectPage(page, html));
  }
  write({url: '/', title: 'Review Agent', description: 'Evidence-backed pull-request review with deterministic controls.'}, <Home />);
  for (const doc of docs) write(doc, <div dangerouslySetInnerHTML={{__html: doc.html!}} />);
  write({url: '/404', title: 'Page not found', description: 'Return to the documentation.'},
    <main id="main-content" className="standalone">
      <h1>Page not found</h1>
      <p>Check the address or <a href={base + '/docs/overview'}>browse the documentation</a>.</p>
    </main>);
  write({url: '/search', title: 'Search', description: 'Search the Review Agent documentation.'},
    <main id="main-content" className="standalone">
      <h1>Search documentation</h1>
      <noscript>Enable JavaScript for local search or <a href={base + '/docs/overview'}>browse the guides</a>.</noscript>
      <p role="status" id="search-summary" />
      <ol id="results" />
    </main>);

  checkLinks(pages);
  const records = [...pages.values()].flatMap(page => page.sections);
  files.set('search-index.json', JSON.stringify([{documents: records}]));
  const urls = [...pages.keys()].filter(path => path !== base + '/404');
  files.set('sitemap.xml', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
    urls.map(path => '<url><loc>https://ccimen.github.io' + path + '</loc></url>').join('') + '</urlset>');
  return files;
}


function checkLinks(pages: Map<string, ReturnType<typeof inspectPage>>) {
  for (const [path, {links}] of pages) {
    for (const link of links) {
      const url = new URL(link, 'https://ccimen.github.io' + path);
      if (url.origin !== 'https://ccimen.github.io') continue;
      const destination = pages.get(url.pathname);
      if (destination && (!url.hash || destination.ids.has(decodeURIComponent(url.hash.slice(1))))) continue;
      if (url.pathname === base + '/site.css' || url.pathname === base + '/site.js') continue;
      if (url.pathname.startsWith(base + '/img/') && existsSync('static' + url.pathname.slice(base.length))) continue;
      throw new Error(path + ' contains a broken link: ' + link);
    }
  }
}
