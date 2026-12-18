// Admit expensive Node CLI entrypoints before loading their implementation.
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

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
    const command = args.findIndex(arg => !arg.startsWith('-'));
    if (command < 0) return false;
    const verb = args[command];
    const script = ['run', 'run-script'].includes(verb) ? args[command + 1] || '' : verb;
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
  const result = spawnSync(process.env.DEV_AGENTS_RESOURCE_PYTHON, [
    process.env.DEV_AGENTS_RESOURCE_RUNNER, process.execPath, ...process.execArgv, ...process.argv.slice(1),
  ], {
    stdio: 'inherit',
    env: { ...process.env, DEV_AGENTS_RESOURCE_LABEL: path.basename(process.argv[1]) },
  });
  if (result.error) {
    console.error(`[dev-agents] 资源调度失败：${result.error.message}`);
    process.exit(1);
  }
  if (result.signal) {
    const signal = require('node:os').constants.signals[result.signal];
    process.exit(signal ? 128 + signal : 1);
  }
  process.exit(result.status ?? 1);
}
