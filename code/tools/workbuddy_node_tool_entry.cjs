const { spawnSync } = require('node:child_process');
const { join } = require('node:path');

exports.launch = (tool, args = process.argv.slice(2)) => {
  const python = join(__dirname, '..', 'runtime', 'python.exe');
  const runner = join(__dirname, 'workbuddy_node_tools.py');
  const result = spawnSync(python, ['-I', runner, tool, ...args], { stdio: 'inherit', windowsHide: true });
  if (result.error) process.stderr.write('Pinned WorkBuddy Node tool launcher stopped.\n');
  process.exitCode = result.status ?? 1;
};

if (require.main === module) exports.launch(process.argv[2], process.argv.slice(3));
