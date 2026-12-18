// Admit expensive Node CLI entrypoints before loading their implementation.
const fs = require('node:fs');
const path = require('node:path');

function alreadyAdmitted() {
  const owner = Number(process.env.DEV_AGENTS_HEAVY_OWNER);
  if (!Number.isInteger(owner) || owner <= 0) return false;
  try {
    process.kill(owner, 0);
    return true;
  } catch (error) {
    return error.code === 'EPERM';
  }
}

function packageCommandIndex(args, start = 0) {
  const valueOptions = new Set([
    '--prefix', '--workspace', '-w', '--filter', '-F', '--dir', '-C', '--cwd',
    '--config', '--userconfig', '--cache', '--registry', '--loglevel', '--store-dir',
    '--location', '--project', '--global-dir', '--use-node-version',
  ]);
  let index = start;
  while (index < args.length && args[index].startsWith('-')) {
    index += valueOptions.has(args[index]) ? 2 : 1;
  }
  return index < args.length ? index : -1;
}

function heavyCommand(argv) {
  if (!argv[1]) return false;
  let entry;
  try {
    entry = fs.realpathSync(argv[1]).replaceAll('\\', '/');
  } catch {
    return false;
  }
  const args = argv.slice(2);
  if (args.some(arg => ['--help', '-h', '--version', '-v', '--watch'].includes(arg))) return false;
  if (/(?:\/npm\/bin\/npm-cli\.js|\/pnpm\.(?:c?js|mjs)|\/yarn(?:\.js|\.cjs))$/.test(entry)) {
    const command = packageCommandIndex(args);
    if (command < 0) return false;
    const verb = args[command];
    const scriptIndex = ['run', 'run-script'].includes(verb) ? packageCommandIndex(args, command + 1) : command;
    const script = args[scriptIndex] || '';
    return /^(?:typecheck|type-check|check|build|test|lint|format:check|format:write|install|ci|add)(?::.+)?$/.test(script)
      && !/(?:^|:)(?:watch|serve)(?:$|:)/.test(script)
      && !(args.includes('--') && args.slice(args.indexOf('--') + 1).includes('-w'));
  }
  if (/\/typescript\/(?:bin\/tsc|lib\/tsc\.js|lib\/_tsc\.js)$/.test(entry)) return !args.includes('-w');
  if (/\/vite\/bin\/vite\.js$/.test(entry)) return args.includes('build');
  if (/\/vitest\/vitest\.mjs$/.test(entry)) return args.includes('run') || args.includes('--run');
  if (/\/(?:oxlint|eslint)\/bin\//.test(entry)) return true;
  if (/\/prettier\/bin\/prettier\.cjs$/.test(entry)) return args.some(arg => ['--check', '--write', '-c'].includes(arg));
  if (/\/tsx\/dist\/cli\.mjs$/.test(entry)) return args.some(arg => /(?:^|\/)build[-.][^/]+$/.test(arg));
  return false;
}

if (process.env.DEV_AGENTS_RESOURCE_ROOT && !alreadyAdmitted() && heavyCommand(process.argv)) {
  const { spawnSync } = require('node:child_process');
  const result = spawnSync(process.env.DEV_AGENTS_RESOURCE_PYTHON, [
    process.env.DEV_AGENTS_RESOURCE_RUNNER, '--lease-node', String(process.pid),
  ], {
    stdio: 'inherit',
    env: { ...process.env, DEV_AGENTS_RESOURCE_LABEL: path.basename(process.argv[1]) },
  });
  if (result.error || result.status !== 0) {
    if (result.error) console.error(`[dev-agents] 资源调度失败：${result.error.message}`);
    const signal = require('node:os').constants.signals[result.signal];
    process.exit(signal ? 128 + signal : result.status || 1);
  }
  process.env.DEV_AGENTS_HEAVY_OWNER = String(process.pid);
}
