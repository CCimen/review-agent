import {build} from 'esbuild';
import {tsImport} from 'tsx/esm/api';

export const config = {
  dir: {input: 'src', output: 'build'},
  pathPrefix: '/review-agent/',
  templateFormats: ['11ty.js'],
};

export default async function (eleventy) {
  eleventy.addPassthroughCopy({static: '/'});
  for (const path of ['public-documents.json', '../docs', '../examples/comments', 'src']) {
    eleventy.addWatchTarget(path, {resetConfig: true});
  }
  eleventy.on('eleventy.before', () => build({
    entryPoints: ['src/site.js'], bundle: true, minify: true, outdir: config.dir.output,
  }));

  const {renderSite} = await tsImport('./src/render.tsx', import.meta.url);
  for (const [path, content] of renderSite()) {
    eleventy.addTemplate(path + '.11ty.js', () => content, {permalink: path});
  }
}
