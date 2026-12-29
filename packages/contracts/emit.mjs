// The compiled ESM package owns its runtime data and never reaches into Python.
import { createHash } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
import { MANIFEST_HASH } from './dist/generated/types.js';

const source = new URL('../../forge/application/_generated_contracts.json', import.meta.url);
const bundle = readFileSync(source);
if (createHash('sha256').update(bundle).digest('hex') !== MANIFEST_HASH) {
  throw new Error('Contract schemas and generated types differ. Run scripts/check_contracts.py.');
}
writeFileSync(new URL('./dist/generated/schemas.json', import.meta.url), bundle);
