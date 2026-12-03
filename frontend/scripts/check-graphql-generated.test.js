// @vitest-environment node
import fs from 'fs';
import os from 'os';
import path from 'path';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { findStaleGeneratedFiles } from './check-graphql-generated.js';

const SCHEMA = 'type Query { hello: String! count: Int! }\n';
const CONFIG = `schema: 'schema.graphql'
documents: 'queries/*.graphql'
generates:
  generated.ts:
    plugins:
      - 'typescript'
      - 'typescript-operations'
`;

let dir;

function write(name, content) {
  fs.mkdirSync(path.dirname(path.join(dir, name)), { recursive: true });
  fs.writeFileSync(path.join(dir, name), content);
}

async function regenerate() {
  const { generate } = await import('@graphql-codegen/cli');
  await generate({ ...(await loadConfig()), cwd: dir }, true);
}

async function loadConfig() {
  const { loadCodegenConfig } = await import('@graphql-codegen/cli');
  const { config } = await loadCodegenConfig({
    configFilePath: path.join(dir, 'codegen.yml'),
  });
  return config;
}

beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), 'gql-check-'));
  write('schema.graphql', SCHEMA);
  write('codegen.yml', CONFIG);
  write('queries/hello.graphql', 'query Hello { hello }\n');
});

afterEach(() => {
  fs.rmSync(dir, { recursive: true, force: true });
});

describe('findStaleGeneratedFiles', () => {
  it('passes when generated files match the schema and queries', async () => {
    await regenerate();
    expect(await findStaleGeneratedFiles({ cwd: dir })).toEqual([]);
  });

  it('reports a generated file left stale by a query change', async () => {
    await regenerate();
    write('queries/hello.graphql', 'query Hello { hello count }\n');
    expect(await findStaleGeneratedFiles({ cwd: dir })).toEqual([
      'generated.ts',
    ]);
  });

  it('reports a missing generated file', async () => {
    expect(await findStaleGeneratedFiles({ cwd: dir })).toEqual([
      'generated.ts',
    ]);
  });

  it('rejects a query that does not match the schema', async () => {
    await regenerate();
    write('queries/hello.graphql', 'query Hello { nope }\n');
    await expect(findStaleGeneratedFiles({ cwd: dir })).rejects.toThrow(/nope/);
  });

  it('does not modify generated files', async () => {
    await regenerate();
    const before = fs.readFileSync(path.join(dir, 'generated.ts'), 'utf8');
    write('queries/hello.graphql', 'query Hello { hello count }\n');
    await findStaleGeneratedFiles({ cwd: dir });
    expect(fs.readFileSync(path.join(dir, 'generated.ts'), 'utf8')).toBe(
      before
    );
  });
});
