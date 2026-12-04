// node --test .github/scripts/outside-guard.test.mjs
// The plain-file rule of outside-guard.mjs: one fixture per way a proof file could carry code
// that runs while it compiles (or hide it from a reader), and the honest shapes that must pass.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { checkGap, checkImports } from './outside-guard.mjs';

test('published tasks accept a community proof with an opted-in support import', () => {
  const gap = {
    id: 'L-goldbach-example',
    file: 'lean/Conjectures/Goldbach/Example.lean',
    module: 'Conjectures.Goldbach.Example',
    statement: 'True',
    imports: ['ResearchSupport.GRH'],
  };
  assert.deepEqual(checkGap({ gaps: [gap] }, g => g.id === gap.id, gap.file),
    { id: gap.id, statement: gap.statement, imports: gap.imports });
  const support = { ...gap, module: 'ResearchSupport.GRH', file: 'lean/ResearchSupport/GRH.lean' };
  assert.throws(() => checkGap({ gaps: [support] }, () => true, support.file), /not the file/);
});

const head = 'import Mathlib\nimport ResearchSupport.Defs\n\n';
const run = (body) => checkImports(new TextEncoder().encode(head + body), ['ResearchSupport.Defs']);
const refused = (name, body, word) => test(`refused: ${name}`, () => {
  assert.throws(() => run(body), (e) => e.message.includes(word), 'not refused, or for another reason');
});
const passes = (name, body) => test(`passes: ${name}`, () => { assert.deepEqual(run(body), ['Mathlib', 'ResearchSupport.Defs']); });
const thm = 'theorem Conjectures.Goldbach.X1 : True := trivial\n';
const by = (tac) => `theorem Conjectures.Goldbach.X1 : True := by\n  ${tac}\n`;

refused('an initialize', `initialize pure ()\n${thm}`, 'initialize');
refused('an indented initialize', `${thm}  initialize pure ()\n`, 'initialize');
refused('run_cmd, indented', `${thm} run_cmd pure ()\n`, 'run_cmd');
refused('#eval', `${thm} #eval 1\n`, '#');
refused('a tactic that runs code', by('run_tac (do return ())'), 'run_tac');
refused('an elaborator, indented', `${thm} elab x : term => pure default\n`, 'elab');
refused('a macro, indented', `${thm} macro x : tactic => y\n`, 'macro');
refused('notation3', `${thm} notation3 x => y\n`, 'notation');
refused('an attribute command', `${thm} attribute [simp] Nat.add_comm\n`, 'attribute');
refused('a generating attribute', `@[to_additive] theorem foo : True := trivial\n${thm}`, '@[');
refused('an option that is not a limit', `set_option debug.skipKernelTC true in\n${thm}`, 'set_option');
refused('an indented option that is not a limit', by('set_option debug.skipKernelTC true in\n  trivial'), 'set_option');
refused('a same-line option that is not a limit', `set_option maxHeartbeats 1 in set_option debug.skipKernelTC true in\n${thm}`, 'set_option');
refused('an axiom', `${thm} axiom a : False\n`, 'axiom');
refused('sorry', by('sorry'), 'sorry');
refused('sorryAx', 'theorem Conjectures.Goldbach.X1 : False := sorryAx _\n', 'sorry');
refused('lcProof', 'theorem Conjectures.Goldbach.X1 : False := lcProof\n', 'lcProof');
refused('native_decide', by('native_decide'), 'native');
refused('decide +native', by('decide +native'), 'native');
refused('bv_decide', by('bv_decide'), 'bv_decide');
refused('a simproc', `${thm}  simproc foo (x) := y\n`, 'simproc');
refused('open Lean', `open Lean in\n${thm}`, 'Lean');
refused('ofReduceBool', by('exact ofReduceBool x true rfl'), 'ofReduce');
refused('_root_', by('exact _root_.id trivial'), '_root_');
passes('published theorem name containing local_root_pair', thm.replace('L_x_1', 'L_quadratic_primes_local_root_pair'));
refused('include_str', by('exact include_str x'), 'include_str');
refused('polyrith', by('polyrith'), 'polyrith');
refused('a string literal', `private def s : String := "x"\n${thm}`, '"');
refused('a character-literal trick', `${thm}  -- '"'\n`, '"');
refused('a quoted identifier', `private def «a» : Nat := 1\n${thm}`, '«');
refused('code hidden behind a comment trick', `-- a note /- here\n  initialize pure ()\n-- done -/\n${thm}`, 'initialize');
refused('a command after a comment on one line', `/- note -/ initialize pure ()\n${thm}`, 'initialize');
refused('a syntax quotation', by('exact \x60(tactic| trivial)'), '(tactic|');
refused('#check', `#check Nat\n${thm}`, '#check');
refused('#print axioms, indented', `${thm}  #print axioms Nat.add_comm\n`, '#print');
refused('a direction-changing character', `-- ‮\n${thm}`, 'invisible');
refused('no theorem at all', 'def x : Nat := 1\n', 'no theorem');

passes('one theorem', thm);
passes('helpers, definitions, namespaces, a docstring', `namespace Gap\nopen Finset\nvariable {n : ℕ}\n/-- A doc comment. -/\nprivate def f (x : ℕ) : ℕ := x\nprivate lemma l : f 1 = 1 := rfl\nend Gap\n\n${thm}`);
passes('a block comment with indented prose', `/-\n  The idea of the proof,\n  in two lines.\n-/\n${thm}`);
passes('the simp attributes', `@[simp] private theorem a : True := trivial\n@[local simp] private theorem b : True := trivial\n${thm}`);
passes('the four limit options', `set_option maxHeartbeats 400000 in\nset_option maxRecDepth 2000 in\n${thm}`);
passes('an indented limit option inside a proof', by('set_option maxRecDepth 2000 in\n  trivial'));
passes('comment prose at column 0 and a heading (form is not judged)', `/-!\n# A heading\n\nProse that starts in column 0,\nover two lines.\n-/\n${thm}`);
passes('a small enumerated type and an instance', `private inductive Stack | input | output\n  deriving DecidableEq\n\nprivate instance : Inhabited Stack := ⟨.input⟩\n${thm}`);
passes('open scoped, and a cardinality written with a hash', `open scoped BigOperators\ntheorem Conjectures.Goldbach.X1 (s : Finset ℕ) : #s = #s := rfl\n`);
passes('a pair in backticks inside a doc comment', '/-- The coordinates \x60(a, b, c, d)\x60 of the block. -/\n' + thm);
passes('lemma names that contain add_', by('simp only [Nat.add_comm, add_zero]'));

// The closure rule: which listed modules the base step may build, and which are outside-written
// and built only in the locked step. The base tree is a map here; `read` answers null for a file
// that is not a plain file of the base tree.
import { importClosure, headerImports } from './outside-guard.mjs';
const tree = (files) => (m) => (m in files ? new TextEncoder().encode(files[m]) : null);
const proof = (imports, name = 'Conjectures.Goldbach.X2') => `${imports.map((m) => `import ${m}\n`).join('')}\ntheorem ${name} : True := trivial\n`;
const judged = 'Conjectures.Goldbach.X1';
test('migration inventory and normal guard use the same actual closures', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'goldbach-cache-test-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const mod = 'Conjectures.Goldbach.A', dep = 'Conjectures.Goldbach.B';
  const write = (name, text) => {
    const p = join(dir, name); mkdirSync(dirname(p), { recursive: true }); writeFileSync(p, text);
  };
  write('lean/Conjectures/Goldbach/A.lean', proof([dep], mod));
  write('lean/Conjectures/Goldbach/B.lean', proof(['ResearchSupport.X'], dep));
  write('lean/ResearchSupport/X.lean', 'import Mathlib\n');
  write('lean/ResearchSupport/Unused.lean', 'import Mathlib\n');
  write('proof.lean', proof([mod], judged));
  write('roots.json', JSON.stringify([mod, 'ResearchSupport.Unused']));
  const guard = (...args) => execFileSync(process.execPath, [fileURLToPath(new URL('./outside-guard.mjs', import.meta.url)), ...args]);
  guard('cache-inventory', dir, join(dir, 'roots.json'), dir);
  const plan = JSON.parse(readFileSync(join(dir, 'cache-inventory.json')));
  assert.deepEqual(plan.scopes[mod], ['ResearchSupport.X']);
  guard('closure', dir, join(dir, 'roots.json'), 'lean/Conjectures/Goldbach/X1.lean', dir);
  const scopes = JSON.parse(readFileSync(join(dir, 'outside-pinned-imports.json')));
  assert.deepEqual(scopes[judged], plan.scopes[mod]);
  assert.deepEqual(JSON.parse(readFileSync(join(dir, 'submission-outside-imports.json'))).sort(), [mod, dep]);
});
test('a community certificate uses just its own transitive pinned imports', () => {
  const a = 'Conjectures.Goldbach.A', b = 'Conjectures.Goldbach.B', c = 'Conjectures.Goldbach.C';
  const files = {
    [a]: proof([b, c], a), [b]: proof(['Lib.Part'], b), [c]: proof(['Mathlib'], c),
    'Lib.Part': 'import Lib.Base\n', 'Lib.Base': 'import Mathlib\n', Main: 'import Lib.Part\n',
  };
  const pinned = {};
  importClosure(['Main', a], tree(files), judged, [], 16, pinned);
  assert.deepEqual(pinned, { [a]: ['Lib.Base', 'Lib.Part'], [b]: ['Lib.Base', 'Lib.Part'], [c]: [] });
  importClosure(['Main', a], tree(files), judged, [], 16, pinned, { leafImports: ['Mathlib', a] });
  assert.deepEqual(pinned[judged], ['Lib.Base', 'Lib.Part']);
  importClosure(['Main', a], tree(files), judged, [], 16, pinned, { leafImports: [c] });
  assert.deepEqual(pinned[judged], []);
});

const closure = (listed, files, buildOrder) => importClosure(listed, tree(files), judged, buildOrder);
const closureRefused = (name, listed, files, word) => test(`closure refused: ${name}`, () => {
  assert.throws(() => closure(listed, files), (e) => e.message.includes(word), 'not refused, or for another reason');
});

test('closure: base modules only, as before', () => {
  assert.deepEqual(closure(['ResearchSupport.Sample.A'], { 'ResearchSupport.Sample.A': 'import Mathlib\nimport ResearchSupport.Sample.B\n', 'ResearchSupport.Sample.B': '-- note\nimport ResearchSupport.Defs\n', 'ResearchSupport.Defs': 'import Mathlib\n' }),
    { outside: [], base: ['ResearchSupport.Defs', 'ResearchSupport.Sample.A', 'ResearchSupport.Sample.B'] });
});
test('closure: a listed outside module is never handed to the base step; the base modules it imports are', () => {
  const buildOrder = [];
  const r = closure(['Conjectures.Goldbach.Derived'], {
    'Conjectures.Goldbach.Derived': proof(['Mathlib', 'ResearchSupport.Defs', 'Conjectures.Goldbach.Weights'], 'Conjectures.Goldbach.Derived'),
    'Conjectures.Goldbach.Weights': proof(['Mathlib', 'ResearchSupport.Sample.Weights'], 'Conjectures.Goldbach.Weights'),
    'ResearchSupport.Defs': 'import Mathlib\n', 'ResearchSupport.Sample.Weights': 'import ResearchSupport.Defs\n' }, buildOrder);
  assert.deepEqual(buildOrder, ['Conjectures.Goldbach.Weights', 'Conjectures.Goldbach.Derived']);
  assert.deepEqual(r, { outside: ['Conjectures.Goldbach.Derived', 'Conjectures.Goldbach.Weights'], base: ['ResearchSupport.Defs', 'ResearchSupport.Sample.Weights'] });
});
closureRefused('the judged file itself', [judged], {}, 'the file being judged');
closureRefused('an outside module that imports the judged file', ['Conjectures.Goldbach.X2'], { 'Conjectures.Goldbach.X2': proof([judged]) }, 'the file being judged');
test('closure: a community proof may import a proof from another desk', () => {
  const dependency = 'Conjectures.TwinPrimes.X2';
  const current = 'Conjectures.Goldbach.Sample';
  const order = [];
  importClosure([current], tree({
    [current]: proof([dependency], current),
    [dependency]: proof(['Mathlib'], dependency),
  }), 'Conjectures.Goldbach.Downstream', order);
  assert.deepEqual(order, [dependency, current]);
});
closureRefused('a listed module missing from the base', ['Conjectures.Goldbach.X9'], {}, 'not a plain file of the base tree');
closureRefused('a listed base module missing from the base', ['ResearchSupport.Sample.Nope'], {}, 'not a plain file of the base tree');
closureRefused('a base module that imports an outside module', ['ResearchSupport.Sample.A'], { 'ResearchSupport.Sample.A': 'import ResearchSupport.Sample.B\n', 'ResearchSupport.Sample.B': '/- x -/ import Conjectures.Goldbach.X2\n', 'Conjectures.Goldbach.X2': proof(['Mathlib']) }, 'imports the outside-written');
closureRefused('a base module behind an outside module that imports another outside module', ['Conjectures.Goldbach.X2'], { 'Conjectures.Goldbach.X2': proof(['ResearchSupport.Sample.B']), 'ResearchSupport.Sample.B': 'import Conjectures.Goldbach.X3\n', 'Conjectures.Goldbach.X3': proof([]) }, 'imports the outside-written');
closureRefused('an outside module that runs code when it compiles', ['Conjectures.Goldbach.X2'], { 'Conjectures.Goldbach.X2': `import Mathlib\ninitialize pure ()\n${thm}` }, 'initialize');
closureRefused('an outside module with an import below its header', ['Conjectures.Goldbach.X2'], { 'Conjectures.Goldbach.X2': `import Mathlib\n${thm}/- -/ import ResearchSupport.Sample.B\n` }, 'the word "import"');
closureRefused('an outside module importing something not Mathlib and not the project', ['Conjectures.Goldbach.X2'], { 'Conjectures.Goldbach.X2': proof(['Lean.Elab']) }, 'not allowed');
closureRefused('a module under Conjectures that is not a proof file name', ['Conjectures.Helper'], { 'Conjectures.Helper': proof(['Mathlib']) }, 'not the name of an outside proof file');
test('closure: a cycle between outside modules ends', () => {
  assert.deepEqual(closure(['Conjectures.Goldbach.X2'], { 'Conjectures.Goldbach.X2': proof(['Conjectures.Goldbach.X3']), 'Conjectures.Goldbach.X3': proof(['Conjectures.Goldbach.X2']) }).outside, ['Conjectures.Goldbach.X2', 'Conjectures.Goldbach.X3']);
});

test('header: comments, module, modifiers, quoted names', () => {
  assert.deepEqual(headerImports('/- a /- nested -/ b -/\n-- c\nmodule\npublic import «Conjectures».Goldbach.X2\nmeta import all Mathlib.Tactic\nimport ResearchSupport.Defs -- d\n\ntheorem t : True := trivial\n', 'm'),
    ['Conjectures.Goldbach.X2', 'Mathlib.Tactic', 'ResearchSupport.Defs']);
});
test('header: an import line below the header is refused, never passed over', () => {
  assert.throws(() => headerImports('import Mathlib\ndef x := 1\nimport Conjectures.Goldbach.X2\n', 'm'), /below its header/);
});

// Checker fixtures are excluded from proof dependencies, and outside modules are capped.
import { MAX_OUTSIDE } from './outside-guard.mjs';
closureRefused('a listed fixture module', ['CheckerSuite.Pass'], { 'CheckerSuite.Pass': 'import Mathlib\n' }, 'not under an allowed project root');
closureRefused('a base module that imports a fixture module', ['ResearchSupport.Sample.A'], { 'ResearchSupport.Sample.A': 'import CheckerSuite.Pass\n', 'CheckerSuite.Pass': 'import Mathlib\n' }, 'not under an allowed project root');
closureRefused('an outside module that imports a fixture module', ['Conjectures.Goldbach.X2'], { 'Conjectures.Goldbach.X2': proof(['CheckerSuite.Pass']), 'CheckerSuite.Pass': 'import Mathlib\n' }, 'not under an allowed project root');
const many = (n) => Object.fromEntries(Array.from({ length: n }, (_, k) => [`Conjectures.Goldbach.X${k + 10}`, proof(['Mathlib'], `Conjectures.Goldbach.X${k + 10}`)]));
test(`closure: ${MAX_OUTSIDE} outside modules pass`, () => {
  assert.equal(MAX_OUTSIDE, 32);
  assert.equal(closure(Object.keys(many(MAX_OUTSIDE)), many(MAX_OUTSIDE)).outside.length, MAX_OUTSIDE);
});
closureRefused(`${MAX_OUTSIDE + 1} outside modules listed`, Object.keys(many(MAX_OUTSIDE + 1)), many(MAX_OUTSIDE + 1), `more than ${MAX_OUTSIDE} outside modules`);
test(`closure refused: ${MAX_OUTSIDE + 1} outside modules, one listed and the rest reached through it`, () => {
  const files = many(MAX_OUTSIDE);
  files['Conjectures.Goldbach.X1000'] = proof(Object.keys(many(MAX_OUTSIDE)), 'Conjectures.Goldbach.X1000');
  assert.throws(() => closure(['Conjectures.Goldbach.X1000'], files), new RegExp(`more than ${MAX_OUTSIDE} outside modules`));
});
test('closure: an auto-assembled parent wrapper passes its subtree through without exhausting MAX_OUTSIDE', () => {
  const children = many(MAX_OUTSIDE + 4);
  const childNames = Object.keys(children);
  const bridge = 'Conjectures.Goldbach.Bridge';
  const parent = 'Conjectures.Goldbach.AssembledParent';
  const files = {
    ...children,
    [bridge]: proof(['Mathlib'], bridge),
    [parent]: `import Mathlib\nimport ${bridge}\n${childNames.map((m) => `import ${m}\n`).join('')}-- goldbach-assembled-proof\ntheorem ${parent} : (True) :=\n  (@${bridge} ${childNames.map((m) => `@${m}`).join(' ')})\n`,
  };
  const order = [];
  const res = closure([parent], files, order);
  assert.equal(res.outside.length, MAX_OUTSIDE + 6);
  assert.equal(order.at(-1), parent);
});

test('accepts a 2 MiB proof and refuses one extra byte', () => {
  const limit = 2 * 1024 * 1024;
  const proof = Buffer.alloc(limit + 1, 0x20);
  proof.write(head + thm);
  assert.deepEqual(checkImports(proof.subarray(0, limit), ['ResearchSupport.Defs']), ['Mathlib', 'ResearchSupport.Defs']);
  assert.throws(() => checkImports(proof, ['ResearchSupport.Defs']), /2097152 bytes/);
});

test('allows the GRH source modules for a task that opts in', () => {
  const proof = Buffer.from('import ResearchSupport.GRH\n' + thm);
  assert.deepEqual(checkImports(proof, ['ResearchSupport.GRH']), ['ResearchSupport.GRH']);
  assert.throws(() => checkImports(proof, []), /ResearchSupport\.GRH is not allowed/);
  const internal = Buffer.from('import ResearchSupport.GRHSource.Main\n' + thm);
  assert.deepEqual(checkImports(internal, ['ResearchSupport.GRH']), ['ResearchSupport.GRHSource.Main']);
  assert.throws(() => checkImports(internal, []), /ResearchSupport\.GRHSource\.Main is not allowed/);
});

// The completed GRH adaptation: importable without the gap listing it, resolvable under the
// Migrated snapshot, and the compact edition and the comparator file stay out.
import { createHash } from 'node:crypto';
import { DEFS_MODULE_RE, GRH_MODULE_RE, GRH_SRC, loadPromotedHashes, sourcePath } from './outside-guard.mjs';
test('ResearchSupport.Defs and per-desk Defs submodules are importable without being listed', () => {
  const ok = Buffer.from('import Mathlib\nimport ResearchSupport.Defs\nimport ResearchSupport.Defs.Goldbach\nimport ResearchSupport.Defs.JoshiAbc\n' + thm);
  assert.deepEqual(checkImports(ok, []), [
    'Mathlib',
    'ResearchSupport.Defs',
    'ResearchSupport.Defs.Goldbach',
    'ResearchSupport.Defs.JoshiAbc',
  ]);
  assert.equal(DEFS_MODULE_RE.test('ResearchSupport.Defs'), true);
  assert.equal(DEFS_MODULE_RE.test('ResearchSupport.Defs.JoshiAbc'), true);
  assert.equal(DEFS_MODULE_RE.test('ResearchSupport.GRH'), false);
  assert.equal(DEFS_MODULE_RE.test('ResearchSupport'), false);
  assert.throws(() => checkImports(Buffer.from('import ResearchSupport\n' + thm), []), /is not allowed/);
});
test('closure: SHA-256 pinned promoted baseline modules stay in outside build order without consuming MAX_OUTSIDE quota', (t) => {
  const promotedMods = Object.fromEntries(
    Array.from({ length: 20 }, (_, k) => [`Conjectures.Goldbach.Promoted${k + 1}`, proof(['Mathlib'], `Conjectures.Goldbach.Promoted${k + 1}`)]),
  );
  const regularMods = many(MAX_OUTSIDE);
  const allFiles = { ...promotedMods, ...regularMods };
  const promotedHashes = Object.fromEntries(
    Object.entries(promotedMods).map(([m, src]) => [m, createHash('sha256').update(src).digest('hex')]),
  );
  const order = [];
  const res = importClosure(Object.keys(allFiles), tree(allFiles), judged, order, MAX_OUTSIDE, {}, { promotedHashes });
  assert.equal(res.outside.length, 20 + MAX_OUTSIDE);
  assert.deepEqual(res.base, []);

  // Adding a 33rd unpromoted module still triggers MAX_OUTSIDE refusal
  const tooManyRegular = many(MAX_OUTSIDE + 1);
  assert.throws(
    () => importClosure(
      [...Object.keys(promotedMods), ...Object.keys(tooManyRegular)],
      tree({ ...promotedMods, ...tooManyRegular }),
      judged, [], MAX_OUTSIDE, {}, { promotedHashes },
    ),
    new RegExp(`more than ${MAX_OUTSIDE} outside modules`),
  );

  // Tampering with a promoted module's bytes refuses immediately
  const tamperedFiles = {
    ...promotedMods,
    'Conjectures.Goldbach.Promoted1': promotedMods['Conjectures.Goldbach.Promoted1'] + '-- modified\n',
  };
  assert.throws(
    () => importClosure(['Conjectures.Goldbach.Promoted1'], tree(tamperedFiles), judged, [], MAX_OUTSIDE, {}, { promotedHashes }),
    /does not match its pinned sha256/,
  );

  // End-to-end CLI closure + cache-inventory --promoted test
  const dir = mkdtempSync(join(tmpdir(), 'goldbach-promoted-test-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const write = (name, text) => {
    const p = join(dir, name); mkdirSync(dirname(p), { recursive: true }); writeFileSync(p, text);
  };
  const pMod = 'Conjectures.Goldbach.HubLemma';
  const pSrc = proof(['ResearchSupport.Defs.Goldbach'], pMod);
  const pHash = createHash('sha256').update(pSrc).digest('hex');
  write('lean/Conjectures/Goldbach/HubLemma.lean', pSrc);
  write('lean/ResearchSupport/Defs/Goldbach.lean', 'import Mathlib\n');
  write('research/promoted-baseline.json', JSON.stringify({
    version: 1,
    modules: { [pMod]: { file: 'lean/Conjectures/Goldbach/HubLemma.lean', sha256: pHash } },
  }));
  assert.deepEqual(loadPromotedHashes(dir), { [pMod]: pHash });
  const guard = (...args) => execFileSync(process.execPath, [fileURLToPath(new URL('./outside-guard.mjs', import.meta.url)), ...args]);
  guard('cache-inventory', dir, '--promoted', dir);
  const inv = JSON.parse(readFileSync(join(dir, 'cache-inventory.json'), 'utf8'));
  assert.deepEqual(inv.scopes[pMod], ['ResearchSupport.Defs.Goldbach']);
});
test('the GRH modules are importable without being listed; the compact edition is not', () => {
  const ok = Buffer.from('import Main\nimport Lib.Analytic.DirichletTheta\nimport New.Main\nimport Statements\n' + thm);
  assert.deepEqual(checkImports(ok, []), ['Main', 'Lib.Analytic.DirichletTheta', 'New.Main', 'Statements']);
  for (const name of ['GRHCompact', 'GRHCompact.New.Main', 'Challenge', 'Lib', 'New', 'Migrated.Main', 'Main.Extra']) {
    assert.throws(() => checkImports(Buffer.from(`import ${name}\n` + thm), []), /is not allowed/);
  }
});
test('GRH modules resolve under the Migrated snapshot, other modules under lean/', () => {
  assert.equal(sourcePath('/base', 'Main'), join('/base', 'lean', GRH_SRC, 'Main.lean'));
  assert.equal(sourcePath('/base', 'Lib.Analytic.DirichletTheta'), join('/base', 'lean', GRH_SRC, 'Lib', 'Analytic', 'DirichletTheta.lean'));
  assert.equal(sourcePath('/base', 'ResearchSupport.Defs'), join('/base', 'lean', 'ResearchSupport', 'Defs.lean'));
  assert.equal(GRH_MODULE_RE.test('Main'), true);
  assert.equal(GRH_MODULE_RE.test('Lib'), false);
  assert.equal(GRH_MODULE_RE.test('Challenge'), false);
});
test('closure: GRH modules are base modules, never outside-written', () => {
  assert.deepEqual(closure(['Main'], { Main: 'import New.Main\n', 'New.Main': 'import Lib.Analytic.DirichletTheta\n', 'Lib.Analytic.DirichletTheta': 'import Mathlib\n' }),
    { outside: [], base: ['Lib.Analytic.DirichletTheta', 'Main', 'New.Main'] });
});
