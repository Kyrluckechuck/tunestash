#!/usr/bin/env node

/**
 * Offline check that committed GraphQL codegen output is current.
 *
 * Runs codegen in memory against the committed schema and operations, then
 * compares the result with the files on disk. Codegen itself rejects
 * operations that do not validate against the schema, so this also catches
 * invalid queries without needing a running API server.
 */

import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

import { generate, loadCodegenConfig } from '@graphql-codegen/cli';

export async function findStaleGeneratedFiles({
  cwd,
  configFile = 'codegen.yml',
}) {
  const { config } = await loadCodegenConfig({
    configFilePath: path.join(cwd, configFile),
  });
  // A failing codegen run must reject rather than print and exit.
  const outputs = await generate(
    { ...config, cwd, silent: true, errorsOnly: true, watch: false },
    false
  );
  const stale = [];
  for (const { filename, content } of outputs) {
    const target = path.resolve(cwd, filename);
    const current = fs.existsSync(target)
      ? fs.readFileSync(target, 'utf8')
      : null;
    if (current !== content) {
      stale.push(path.relative(cwd, target));
    }
  }
  return stale;
}

async function main() {
  const cwd = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
  let stale;
  try {
    stale = await findStaleGeneratedFiles({ cwd });
  } catch (error) {
    console.error('❌ GraphQL codegen failed against the committed schema:');
    console.error(error && error.message ? error.message : error);
    process.exit(1);
  }
  if (stale.length > 0) {
    console.error('❌ Generated GraphQL files are out of date:');
    stale.forEach(file => console.error(`  • ${file}`));
    console.error('💡 Run `make graphql-generate` and commit the result.');
    process.exit(1);
  }
  console.log('✅ GraphQL operations valid and generated types up to date.');
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  await main();
}
