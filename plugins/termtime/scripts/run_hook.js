'use strict';

/**
 * Portable AGY lifecycle hook runner for Termtime (SessionStart / Stop).
 *
 * Discovers a working Python 3 interpreter across Windows, macOS, and Linux
 * without hardcoded machine paths, forwards stdin to scripts/session_hook.py,
 * and always emits strict protojson `{}` on stdout with exit code 0 (fail-open).
 */

const fs = require('fs');
const path = require('path');
const { spawnSync } = require('child_process');

const HOOK_SCRIPT = path.join(__dirname, 'session_hook.py');

function readStdinSafe() {
  if (process.stdin.isTTY) {
    return '';
  }
  try {
    return fs.readFileSync(0, 'utf8');
  } catch (_) {
    return '';
  }
}

function candidatePythons() {
  const out = [];
  const envPy = (process.env.TERMTIME_PYTHON || '').trim();
  if (envPy) {
    out.push([envPy, []]);
  }
  if (process.platform === 'win32') {
    out.push(['python', []]);
    out.push(['py', ['-3']]);
    out.push(['python3', []]);
  } else {
    out.push(['python3', []]);
    out.push(['python', []]);
  }
  return out;
}

function run() {
  const input = readStdinSafe();
  const env = Object.assign({}, process.env, { PYTHONUTF8: '1' });
  const deadline = Date.now() + 4500;

  for (const [cmd, prefix] of candidatePythons()) {
    const remaining = deadline - Date.now();
    if (remaining < 100) {
      break;
    }
    try {
      const res = spawnSync(cmd, [...prefix, HOOK_SCRIPT], {
        input,
        encoding: 'utf8',
        timeout: remaining,
        env,
        windowsHide: true,
      });
      if (!res.error && res.status === 0) {
        const text = (res.stdout || '').trim();
        if (text) {
          try {
            const parsed = JSON.parse(text);
            if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
              process.stdout.write(`${JSON.stringify(parsed)}\n`);
              return;
            }
          } catch (_) {
            // fall through to strict fail-open {}
          }
        }
        process.stdout.write('{}\n');
        return;
      }
    } catch (_) {
      // try next interpreter
    }
  }

  process.stdout.write('{}\n');
}

try {
  run();
} catch (_) {
  process.stdout.write('{}\n');
}
process.exit(0);
