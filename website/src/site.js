import './css/custom.css';
import './pages/landing.css';
import './css/tools.css';
import './navigation.js';
import MiniSearch from 'minisearch';

const field = document.getElementById('docs-search');
document.addEventListener('keydown', event => {
  if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    field.focus();
    field.select();
  }
});

const summary = document.getElementById('search-summary');
if (summary) {
  field.value = new URLSearchParams(location.search).get('q') ?? '';
  const query = field.value.trim();
  if (query) {
    summary.textContent = 'Searching…';
    search(query).catch(() => {
      summary.textContent = 'Could not load the search index. Check your connection and submit the search again.';
    });
  } else {
    summary.textContent = 'Enter a keyword or phrase in the search field.';
    field.focus();
  }
}

async function search(query) {
  const response = await fetch(new URL('search-index.json', field.form.action));
  if (!response.ok) throw new Error('Search index unavailable');
  const [{documents}] = await response.json();
  const index = new MiniSearch({fields: ['title', 'page', 'slug', 'text']});
  index.addAll(documents.map((record, id) => ({...record, id, slug: record.u.split('/').at(-1)})));
  const options = {prefix: true, boost: {title: 4, page: 0.6}};
  const exact = index.search(query, {...options, combineWith: 'AND'});
  const matches = exact.length ? exact : index.search(query, options);
  const results = document.getElementById('results');
  for (const {id} of matches) {
    const {page, title, u, h, text} = documents[id];
    const anchor = document.createElement('a');
    anchor.href = u + h;
    anchor.textContent = h ? page + ' › ' + title : title;
    const excerpt = document.createElement('p');
    const words = text.trim().replace(/\s+/g, ' ');
    excerpt.textContent = words.length > 180 ? words.slice(0, 180) + '…' : words;
    const item = document.createElement('li');
    item.append(anchor, excerpt);
    results.append(item);
  }
  summary.textContent = matches.length
    ? `${exact.length ? '' : 'Partial matches · '}${matches.length} ${matches.length === 1 ? 'result' : 'results'} for “${query}”`
    : `No results for “${query}”. Try fewer words or check the spelling.`;
}

if (navigator.clipboard?.writeText) {
  for (const code of document.querySelectorAll('pre > code')) {
    const button = document.createElement('button');
    button.className = 'copy';
    button.textContent = 'Copy code';
    button.setAttribute('aria-live', 'polite');
    let timer;
    button.addEventListener('click', async () => {
      clearTimeout(timer);
      try {
        await navigator.clipboard.writeText(code.textContent);
        button.textContent = 'Copied';
      } catch {
        button.textContent = 'Copy failed. Select code manually.';
      }
      timer = setTimeout(() => { button.textContent = 'Copy code'; }, 3000);
    });
    code.parentElement.before(button);
  }
}
