import {parseArgs} from 'node:util';
import DevServer from '@11ty/eleventy-dev-server';
import {config} from './eleventy.config.js';

const {values} = parseArgs({options: {port: {type: 'string', default: '3000'}}});
const server = DevServer.getServer('docs', config.dir.output, {
  pathPrefix: config.pathPrefix,
  liveReload: false,
});
await server.serve(Number(values.port));
