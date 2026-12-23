import {readFileSync, realpathSync} from 'node:fs';
import {join, posix} from 'node:path';
import {slug} from 'github-slugger';
import {JSON_SCHEMA, load} from 'js-yaml';
import MarkdownIt from 'markdown-it';
import type Token from 'markdown-it/lib/token.mjs';
import anchor from 'markdown-it-anchor';
import alerts from 'markdown-it-github-alerts';
import Prism from 'prismjs';
import loadLanguages from 'prismjs/components/index.js';
import {base, type Page} from './types.js';

loadLanguages(['bash', 'json', 'markdown', 'toml', 'yaml']);
const md = new MarkdownIt({html: true}).disable('html_inline').use(alerts).use(anchor, {
  level: 2,
  slugify: slug,
  permalink: anchor.permalink.linkInsideHeader(),
});
const {escapeHtml} = md.utils;

// The example review uses native disclosures. Publication metadata stays out of the site.
md.renderer.rules.html_block = (tokens, index) => {
  const {content} = tokens[index];
  if (content.trimStart().startsWith('<!--')) return '';
  if (/<(?!\/?(?:details|summary|strong)>)/.test(content)) throw new Error('Unsupported HTML in public document');
  return content;
};

md.renderer.rules.fence = (tokens, index) => {
  const {info, content} = tokens[index];
  const match = /^(bash|sh|dotenv|json|text|markdown|md|toml|yaml)?(?:\s+title="([^"]+)")?$/.exec(info.trim());
  if (!match) throw new Error('Unsupported code fence: ' + info);
  const [, language = 'text', title] = match;
  const grammar = language === 'dotenv' ? 'bash' : language;
  const code = Prism.highlight(content, Prism.languages[grammar], grammar);
  const block = `<pre class="language-${language}" tabindex="0"><code class="language-${language}">${code}</code></pre>`;
  return title ? `<figure class="code-block"><figcaption>${escapeHtml(title)}</figcaption>${block}</figure>\n` : block + '\n';
};

function readDocument(root: string, source: unknown) {
  if (typeof source !== 'string' || !/^(?:docs|examples\/comments)\/[\w-]+\.md$/.test(source)) {
    throw new Error('Invalid public document path: ' + source);
  }
  const path = join(root, source);
  if (realpathSync(path) !== path) throw new Error('Public document must not be a symlink: ' + source);
  const text = readFileSync(path, 'utf8').replaceAll('\r\n', '\n');
  const header = /^---\n([\s\S]*?)\n---\n/.exec(text);
  if (!header) throw new Error('Missing front matter: ' + source);
  const metadata = load(header[1], {schema: JSON_SCHEMA});
  if (!metadata || typeof metadata !== 'object') throw new Error('Invalid front matter: ' + source);
  const {slug, title, description, sidebar_label: label} = metadata as Record<string, unknown>;
  if (typeof slug !== 'string' || !/^\/[a-z0-9]+(?:-[a-z0-9]+)*$/.test(slug)
      || typeof title !== 'string' || !title.trim()
      || (description !== undefined && typeof description !== 'string')
      || (label !== undefined && typeof label !== 'string')) {
    throw new Error('Invalid public document metadata: ' + source);
  }
  return {source, url: '/docs' + slug, title, label, description, body: text.slice(header[0].length)};
}

function publicLink(source: string, target: string, urls: Map<string, string>): string {
  if (/^(?:#|https?:\/\/|mailto:)/i.test(target)) return target;
  const path = target.split(/[?#]/, 1)[0];
  const file = posix.join(posix.dirname(source), path);
  const url = file.startsWith('website/static/img/') ? file.slice('website/static'.length) : urls.get(file);
  if (!url) throw new Error(`${source} links to unpublished content: ${target}`);
  return base + url + target.slice(path.length);
}

function plainText(inline: Token): string {
  return (inline.children ?? []).map(token => token.type === 'softbreak' ? ' ' :
    token.type === 'text' || token.type === 'code_inline' ? token.content : '').join('').trim();
}

export function documents(): Page[] {
  const manifest: unknown = JSON.parse(readFileSync('public-documents.json', 'utf8'));
  if (!Array.isArray(manifest) || !manifest.length) throw new Error('Invalid public document manifest');
  const root = realpathSync('..');
  const docs = manifest.map(source => readDocument(root, source));
  const urls = new Map(docs.map(doc => [doc.source, doc.url]));
  if (new Set(urls.values()).size !== docs.length) throw new Error('Duplicate public document or slug');

  return docs.map(({body, description, ...page}) => {
    const env = {};
    const tokens = md.parse(body, env);
    const headings: Page['headings'] = [];
    let titles = 0;
    for (const [index, token] of tokens.entries()) {
      if (token.type === 'heading_open' && token.tag === 'h1') titles++;
      if (token.type === 'table_open') token.attrSet('tabindex', '0');
      if (token.type === 'paragraph_open') description ??= plainText(tokens[index + 1]);
      if (token.type === 'alert_open') token.meta.title = escapeHtml(token.meta.title);
      const id = token.attrGet('id');
      if (token.type === 'heading_open' && id) {
        const inline = tokens[index + 1];
        const title = plainText(inline);
        headings.push({id, title, level: Number(token.tag.slice(1))});
        inline.children?.find(child => child.attrGet('class') === 'header-anchor')
          ?.attrSet('aria-label', 'Link to ' + title);
      }
      for (const child of token.children ?? []) {
        const attr = child.type === 'image' ? 'src' : 'href';
        const target = child.attrGet(attr);
        if (target) child.attrSet(attr, publicLink(page.source, target, urls));
      }
    }
    if (titles !== 1) throw new Error('Expected one level-one heading: ' + page.source);
    return {...page, description: description || page.title, headings, html: md.renderer.render(tokens, md.options, env)};
  });
}
