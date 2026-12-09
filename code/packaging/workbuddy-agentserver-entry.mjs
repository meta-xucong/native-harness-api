import { runAgentHarnessNodeMain } from './package/lib/cli/node-main.mjs';

runAgentHarnessNodeMain(process.argv.slice(2), {
  packageVersion: '0.2.0-snapshot-de2aaa6c1aa9e269fdfa7f6c33b8ca1a7c4bf140',
  reportFailure() { process.stderr.write('WorkBuddy AgentServer stopped.\n'); },
});
