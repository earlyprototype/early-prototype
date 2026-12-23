'use strict';

const vscode = require('vscode');
const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');
const http = require('http');
const { execFile, execFileSync, spawn } = require('child_process');

const HOME = os.homedir();
const STATE_DIR = (process.env.AGY_SESSIONS_STATE_DIR || '').trim()
  || path.join(HOME, '.gemini', 'agy-sessions');
const UI_STATE_FILE = path.join(STATE_DIR, 'ui_server.json');
const BRIDGE_DIR = path.join(STATE_DIR, 'bridge');
const WINDOWS_DIR = path.join(BRIDGE_DIR, 'windows');
const REQUESTS_DIR = path.join(BRIDGE_DIR, 'requests');
const RESPONSES_DIR = path.join(BRIDGE_DIR, 'responses');
const PLUGIN_POINTER_FILE = path.join(STATE_DIR, 'plugin_path.txt');

function resolveScriptPath() {
  const candidates = [];
  if (process.env.TERMTIME_SCRIPT) {
    candidates.push(process.env.TERMTIME_SCRIPT);
  }
  try {
    if (fs.existsSync(PLUGIN_POINTER_FILE)) {
      const pointed = fs.readFileSync(PLUGIN_POINTER_FILE, 'utf8').trim();
      if (pointed) candidates.push(pointed);
    }
  } catch (_) {
    // ignore pointer read errors
  }
  candidates.push(
    path.join(HOME, '.gemini', 'config', 'plugins', 'termtime', 'scripts', 'agy_sessions.py'),
    path.join(HOME, '.gemini', 'config', 'plugins', 'agy-sessions', 'scripts', 'agy_sessions.py'),
    path.join(__dirname, '..', 'scripts', 'agy_sessions.py')
  );
  for (const cand of candidates) {
    try {
      if (cand && fs.existsSync(cand)) {
        return cand;
      }
    } catch (_) {
      // try next candidate
    }
  }
  return candidates[candidates.length - 1];
}

let cachedPythonCmd = null;

function resolvePythonCmd() {
  if (cachedPythonCmd) return cachedPythonCmd;
  const candidates = [];
  if (process.env.TERMTIME_PYTHON) {
    candidates.push({ cmd: process.env.TERMTIME_PYTHON, prefixArgs: [] });
  }
  if (process.platform === 'win32') {
    candidates.push({ cmd: 'python', prefixArgs: [] });
    candidates.push({ cmd: 'py', prefixArgs: ['-3'] });
  } else {
    candidates.push({ cmd: 'python3', prefixArgs: [] });
    candidates.push({ cmd: 'python', prefixArgs: [] });
  }
  for (const cand of candidates) {
    try {
      execFileSync(
        cand.cmd,
        [...cand.prefixArgs, '-c', 'import sys; assert sys.version_info >= (3, 10)'],
        { timeout: 3000, stdio: 'ignore', windowsHide: true }
      );
      cachedPythonCmd = cand;
      return cachedPythonCmd;
    } catch (_) {
      // try next interpreter
    }
  }
  return { cmd: process.platform === 'win32' ? 'python' : 'python3', prefixArgs: [] };
}

function ensureDirs() {
  for (const dir of [STATE_DIR, BRIDGE_DIR, WINDOWS_DIR, REQUESTS_DIR, RESPONSES_DIR]) {
    try {
      fs.mkdirSync(dir, { recursive: true });
    } catch (_) {
      // ignore
    }
  }
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function withTimeout(promise, ms, fallback) {
  return Promise.race([
    promise.catch(() => fallback),
    sleep(ms).then(() => fallback),
  ]);
}

function runCli(args, timeoutMs = 20000, opts = {}) {
  return new Promise((resolve, reject) => {
    const py = resolvePythonCmd();
    const scriptPath = resolveScriptPath();
    const env = Object.assign({}, process.env, { PYTHONUTF8: '1' });
    execFile(
      py.cmd,
      [...py.prefixArgs, scriptPath, ...args],
      {
        env,
        timeout: timeoutMs,
        maxBuffer: 8 * 1024 * 1024,
        windowsHide: true,
      },
      (err, stdout, stderr) => {
        if (err) {
          if (opts.allowNonZeroJson && stdout && stdout.trim().startsWith('{')) {
            try {
              JSON.parse(stdout);
              resolve({ stdout, stderr: stderr || '', err });
              return;
            } catch (_) {
              // fall through and reject
            }
          }
          reject(new Error((stderr || stdout || err.message || 'CLI failed').trim()));
          return;
        }
        resolve({ stdout: stdout || '', stderr: stderr || '', err: null });
      }
    );
  });
}

function waitForShellReady(term, fallbackMs = 1500) {
  return new Promise(resolve => {
    if (term.shellIntegration) {
      setTimeout(resolve, 120);
      return;
    }
    let done = false;
    let disp = null;
    const finish = () => {
      if (done) return;
      done = true;
      if (disp) {
        try { disp.dispose(); } catch (_) {}
      }
      setTimeout(resolve, 120);
    };
    const timer = setTimeout(finish, fallbackMs);
    if (typeof vscode.window.onDidChangeTerminalShellIntegration === 'function') {
      disp = vscode.window.onDidChangeTerminalShellIntegration(ev => {
        if (ev && ev.terminal === term) {
          clearTimeout(timer);
          finish();
        }
      });
    }
  });
}

function getWorkspaceFolders() {
  const folders = vscode.workspace.workspaceFolders || [];
  return folders.map(f => f.uri.fsPath).filter(Boolean);
}

function normKey(p) {
  if (!p) return '';
  try {
    return path.normalize(p).toLowerCase();
  } catch (_) {
    return String(p).toLowerCase();
  }
}

function activate(context) {
  ensureDirs();

  const windowId = `win-${process.pid}-${crypto.randomBytes(4).toString('hex')}`;
  const heartbeatFile = path.join(WINDOWS_DIR, `${windowId}.json`);
  let disposed = false;
  let syncInFlight = false;
  let syncDebounceTimer = null;
  let processingRequests = false;
  let fsWatcher = null;
  let uiServerChild = null;

  function probeUiHealth(port) {
    return new Promise(resolve => {
      if (!port) return resolve(false);
      const req = http.get(
        { host: '127.0.0.1', port: Number(port), path: '/api/health', timeout: 1000 },
        res => {
          res.resume();
          resolve(res.statusCode === 200);
        }
      );
      req.on('error', () => resolve(false));
      req.on('timeout', () => {
        try { req.destroy(); } catch (_) {}
        resolve(false);
      });
    });
  }

  async function ensureUiServerRunning(preferredPort = 0) {
    try {
      if (fs.existsSync(UI_STATE_FILE)) {
        const info = JSON.parse(fs.readFileSync(UI_STATE_FILE, 'utf8'));
        if (info && info.port && (await probeUiHealth(info.port))) {
          return { ok: true, url: `http://127.0.0.1:${info.port}/`, port: info.port, reused: true };
        }
      }
    } catch (_) {}

    const py = resolvePythonCmd();
    const scriptPath = resolveScriptPath();
    const args = [...py.prefixArgs, scriptPath, 'ui-serve'];
    if (preferredPort) args.push('--port', String(preferredPort));
    const env = Object.assign({}, process.env, { PYTHONUTF8: '1' });

    const child = spawn(py.cmd, args, {
      env,
      stdio: 'ignore',
      windowsHide: true,
    });
    uiServerChild = child;
    child.on('exit', () => {
      if (uiServerChild === child) uiServerChild = null;
    });

    const deadline = Date.now() + 6000;
    while (Date.now() < deadline) {
      await sleep(150);
      try {
        if (fs.existsSync(UI_STATE_FILE)) {
          const info = JSON.parse(fs.readFileSync(UI_STATE_FILE, 'utf8'));
          if (info && info.port && (await probeUiHealth(info.port))) {
            return { ok: true, url: `http://127.0.0.1:${info.port}/`, port: info.port, reused: false };
          }
        }
      } catch (_) {}
    }
    return { ok: false, errors: ['UI server did not start in time.'] };
  }

  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBar.text = '$(layers) AGY Sessions';
  statusBar.tooltip = 'Track and reload parallel AGY terminal sessions';
  statusBar.command = 'agySessions.menu';
  statusBar.show();
  context.subscriptions.push(statusBar);

  async function writeHeartbeat() {
    if (disposed) return;
    try {
      ensureDirs();
      const terms = [];
      for (const t of vscode.window.terminals) {
        const tpid = await withTimeout(t.processId, 250, 0);
        terms.push({
          name: t.name || '',
          processId: tpid || 0,
        });
      }
      const payload = {
        windowId,
        pid: process.pid,
        ppid: process.ppid,
        workspaceFolders: getWorkspaceFolders(),
        focused: Boolean(vscode.window.state && vscode.window.state.focused),
        updatedAt: new Date().toISOString(),
        terminals: terms,
      };
      const tmp = `${heartbeatFile}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(payload, null, 2), 'utf8');
      fs.renameSync(tmp, heartbeatFile);
    } catch (_) {
      // ignore transient fs errors
    }
  }

  function triggerBackgroundSync(delayMs = 2000) {
    if (disposed) return;
    if (syncDebounceTimer) clearTimeout(syncDebounceTimer);
    syncDebounceTimer = setTimeout(async () => {
      if (disposed || syncInFlight) return;
      syncInFlight = true;
      try {
        await runCli(['sync', '--quiet'], 15000);
      } catch (_) {
        // ignore
      } finally {
        syncInFlight = false;
      }
    }, delayMs);
  }

  // Crash-recovery checkpointing is event-driven: every terminal open/close
  // resets this one-shot timer, and only a desk left stable for
  // STABILITY_MS promotes its tabs to the auto-latest profile. The timer
  // fires once and then stays idle until the next terminal event.
  const STABILITY_MS = 120000;
  let stabilityTimer = null;

  function scheduleStabilitySync(delayMs = STABILITY_MS) {
    if (disposed) return;
    if (stabilityTimer) clearTimeout(stabilityTimer);
    stabilityTimer = setTimeout(async () => {
      stabilityTimer = null;
      if (disposed) return;
      if (syncInFlight) {
        scheduleStabilitySync(5000);
        return;
      }
      syncInFlight = true;
      try {
        await runCli(['sync', '--quiet', '--promote'], 15000);
      } catch (_) {
        // ignore
      } finally {
        syncInFlight = false;
      }
    }, delayMs);
  }

  async function launchSessionsInCursor(sessions, opts = {}) {
    const staggerMs = Math.max(100, Number(opts.staggerMs || 350));
    const preserveFocus = Boolean(opts.preserveFocus);
    const defaultCwd = getWorkspaceFolders()[0] || undefined;

    const opened = [];
    const errors = [];
    const pendingSends = [];

    for (let i = 0; i < sessions.length; i++) {
      const s = sessions[i];
      try {
        let cwd = s.cwd && fs.existsSync(s.cwd) ? s.cwd : defaultCwd;
        const tabName = s.tabName || s.title || 'AGY';
        const command = s.command || `agy --resume "${s.conversationId}"`;

        const term = vscode.window.createTerminal({
          name: tabName,
          cwd,
          iconPath: new vscode.ThemeIcon('terminal'),
        });
        const isLast = i === sessions.length - 1;
        term.show(preserveFocus || !isLast);

        // Wait for shell integration (or fallback) before sending command so PSReadLine never drops keys
        pendingSends.push(
          waitForShellReady(term, 1500)
            .then(() => {
              term.sendText(command, true);
              opened.push({
                conversationId: s.conversationId,
                title: s.title || tabName,
                tabName,
                cwd: cwd || '',
              });
            })
            .catch(err => {
              errors.push(`Failed to launch ${s.title || s.conversationId}: ${err.message}`);
            })
        );
      } catch (err) {
        errors.push(`Failed to open ${s.title || s.conversationId}: ${err.message}`);
      }

      if (i < sessions.length - 1) {
        await sleep(staggerMs);
      }
    }

    await Promise.all(pendingSends);

    if (opened.length > 0) {
      vscode.window.setStatusBarMessage(
        `AGY Sessions: opened ${opened.length} terminal(s)`,
        5000
      );
      writeHeartbeat();
      triggerBackgroundSync(3500);
    }

    return { opened, errors };
  }

  async function processRequestQueue() {
    if (disposed || processingRequests) return;
    processingRequests = true;
    try {
      ensureDirs();
      const files = fs
        .readdirSync(REQUESTS_DIR)
        .filter(f => f.startsWith('req-') && f.endsWith('.json'))
        .sort();

      for (const file of files) {
        const fullPath = path.join(REQUESTS_DIR, file);
        let reqData = null;
        try {
          reqData = JSON.parse(fs.readFileSync(fullPath, 'utf8'));
        } catch (_) {
          continue;
        }

        const targetWin = reqData.targetWindowId || '';
        if (targetWin && targetWin !== windowId) {
          continue;
        }

        if (!targetWin) {
          const myFolders = getWorkspaceFolders().map(normKey);
          const targetWs = normKey(reqData.targetWorkspace || '');
          const wsMatch = targetWs && myFolders.includes(targetWs);
          const focused = Boolean(vscode.window.state && vscode.window.state.focused);
          if (!wsMatch && !focused) {
            // Yield briefly so a matching or focused window can claim it first
            const ageMs = Date.now() - Date.parse(reqData.createdAt || 0);
            if (ageMs < 700) continue;
          }
        }

        // Atomic claim via rename
        const claimPath = path.join(REQUESTS_DIR, `${file}.processing.${windowId}`);
        try {
          fs.renameSync(fullPath, claimPath);
        } catch (_) {
          // Already claimed by another window
          continue;
        }

        try {
          let respPayload;
          if (reqData.action === 'startUi') {
            const uiRes = await ensureUiServerRunning(reqData.port || 0);
            respPayload = {
              requestId: reqData.requestId,
              windowId,
              completedAt: new Date().toISOString(),
              ok: Boolean(uiRes.ok),
              url: uiRes.url || '',
              port: uiRes.port || 0,
              reused: Boolean(uiRes.reused),
              errors: uiRes.errors || [],
            };
          } else {
            const result = await launchSessionsInCursor(reqData.sessions || [], {
              staggerMs: reqData.staggerMs || 350,
              preserveFocus: Boolean(reqData.preserveFocus),
            });
            respPayload = {
              requestId: reqData.requestId,
              windowId,
              completedAt: new Date().toISOString(),
              opened: result.opened,
              skipped: [],
              errors: result.errors,
            };
          }
          const respTmp = path.join(RESPONSES_DIR, `${reqData.requestId}.tmp`);
          const respFinal = path.join(RESPONSES_DIR, `${reqData.requestId}.json`);
          fs.writeFileSync(respTmp, JSON.stringify(respPayload, null, 2), 'utf8');
          fs.renameSync(respTmp, respFinal);
        } catch (err) {
          const respFinal = path.join(RESPONSES_DIR, `${reqData.requestId}.json`);
          try {
            fs.writeFileSync(
              respFinal,
              JSON.stringify({
                requestId: reqData.requestId,
                windowId,
                completedAt: new Date().toISOString(),
                opened: [],
                skipped: [],
                errors: [err.message],
              }),
              'utf8'
            );
          } catch (_) {}
        } finally {
          try {
            fs.unlinkSync(claimPath);
          } catch (_) {}
        }
      }
    } catch (_) {
      // ignore
    } finally {
      processingRequests = false;
    }
  }

  async function fetchState() {
    const { stdout } = await runCli(['status', '--json'], 20000);
    return JSON.parse(stdout);
  }

  async function cmdReloadLast() {
    try {
      const state = await fetchState();
      const sessions = state.cursorSessions || [];
      const target =
        sessions.find(s => !s.isCurrentCursor && s.reloadableCount > 0) ||
        sessions.find(s => s.reloadableCount > 0);
      if (!target) {
        vscode.window.showInformationMessage('AGY Sessions: All recorded sessions are already live.');
        return;
      }
      const toLaunch = (target.items || [])
        .filter(it => !it.isLive)
        .map(it => ({
          conversationId: it.id,
          title: it.title,
          tabName: it.tabName || it.title,
          cwd: it.cwd,
          command: it.command || `agy --resume "${it.id}"`,
        }));
      await launchSessionsInCursor(toLaunch);
    } catch (err) {
      vscode.window.showErrorMessage(`AGY Sessions reload failed: ${err.message}`);
    }
  }

  async function cmdPickAndReload() {
    try {
      const state = await fetchState();
      const sessions = state.cursorSessions || [];
      const defaultSess =
        sessions.find(s => !s.isCurrentCursor && s.reloadableCount > 0) ||
        sessions.find(s => s.reloadableCount > 0) ||
        sessions[0];

      const seen = new Set();
      const picks = [];

      if (defaultSess) {
        for (const it of defaultSess.items || []) {
          if (seen.has(it.id)) continue;
          seen.add(it.id);
          picks.push({
            label: `${it.isLive ? '$(pass-filled)' : '$(terminal)'} ${it.title}`,
            description: `${it.workspaceName} (${it.shortId})`,
            detail: it.isLive
              ? `Already live - from Session #${defaultSess.index} (${defaultSess.label})`
              : `Ready to reload - from Session #${defaultSess.index} (${defaultSess.label})`,
            picked: !it.isLive,
            item: it,
          });
        }
      }

      for (const s of sessions) {
        if (defaultSess && s.id === defaultSess.id) continue;
        for (const it of s.items || []) {
          if (seen.has(it.id)) continue;
          seen.add(it.id);
          picks.push({
            label: `${it.isLive ? '$(pass-filled)' : '$(history)'} ${it.title}`,
            description: `${it.workspaceName} (${it.shortId})`,
            detail: `From Session #${s.index} (${s.label})`,
            picked: false,
            item: it,
          });
        }
      }

      for (const it of (state.recent || []).slice(0, 30)) {
        if (seen.has(it.id)) continue;
        seen.add(it.id);
        picks.push({
          label: `$(comment-discussion) ${it.title}`,
          description: `${it.workspaceName} (${it.shortId})`,
          detail: `Recent conversation (${it.modifiedLocal || ''})`,
          picked: false,
          item: it,
        });
      }

      if (!picks.length) {
        vscode.window.showInformationMessage('AGY Sessions: No saved conversations found.');
        return;
      }

      const chosen = await vscode.window.showQuickPick(picks, {
        canPickMany: true,
        placeHolder: 'Select AGY sessions to open in Cursor terminals (pre-selected = previous session)',
        matchOnDescription: true,
        matchOnDetail: true,
      });

      if (!chosen || !chosen.length) return;
      const toLaunch = chosen.map(p => ({
        conversationId: p.item.id,
        title: p.item.title,
        tabName: p.item.tabName || p.item.title,
        cwd: p.item.cwd,
        command: p.item.command || `agy --resume "${p.item.id}"`,
      }));
      await launchSessionsInCursor(toLaunch);
    } catch (err) {
      vscode.window.showErrorMessage(`AGY Sessions picker failed: ${err.message}`);
    }
  }

  async function cmdLoadSet() {
    try {
      const state = await fetchState();
      const sets = state.savedSets || [];
      if (!sets.length) {
        vscode.window.showInformationMessage(
          'AGY Sessions: No saved sets yet. Use "Save Open Sessions as Named Set" first.'
        );
        return;
      }
      const pick = await vscode.window.showQuickPick(
        sets.map(st => ({
          label: `$(bookmark) ${st.name}`,
          description: `${st.totalCount} tabs (${st.reloadableCount} ready, ${st.liveCount} live)`,
          detail: (st.items || []).map(i => i.title).join(', '),
          setData: st,
        })),
        { placeHolder: 'Choose a saved AGY session set to load' }
      );
      if (!pick) return;
      const toLaunch = (pick.setData.items || [])
        .filter(it => !it.isLive)
        .map(it => ({
          conversationId: it.id,
          title: it.title,
          tabName: it.tabName || it.title,
          cwd: it.cwd,
          command: it.command || `agy --resume "${it.id}"`,
        }));
      if (!toLaunch.length) {
        vscode.window.showInformationMessage(`Set "${pick.setData.name}" is already completely live.`);
        return;
      }
      await launchSessionsInCursor(toLaunch);
    } catch (err) {
      vscode.window.showErrorMessage(`AGY Sessions load set failed: ${err.message}`);
    }
  }

  async function cmdSnapshot() {
    try {
      await runCli(['snapshot'], 15000);
      vscode.window.showInformationMessage('AGY Sessions: Snapshotted currently open AGY sessions.');
    } catch (err) {
      vscode.window.showErrorMessage(`AGY Sessions snapshot failed: ${err.message}`);
    }
  }

  async function cmdSaveSet() {
    const name = await vscode.window.showInputBox({
      prompt: 'Name for this saved set of currently open AGY sessions',
      placeHolder: 'e.g. daily, lccl-core, research',
    });
    if (!name || !name.trim()) return;
    try {
      await runCli(['sets', 'save', name.trim()], 15000);
      vscode.window.showInformationMessage(`AGY Sessions: Saved live sessions as set "${name.trim()}".`);
    } catch (err) {
      vscode.window.showErrorMessage(`AGY Sessions save set failed: ${err.message}`);
    }
  }

  async function cmdOpenUi() {
    try {
      const uiRes = await ensureUiServerRunning(0);
      if (uiRes.ok && uiRes.url) {
        await vscode.env.openExternal(vscode.Uri.parse(uiRes.url));
      } else {
        vscode.window.showErrorMessage(`AGY Sessions UI launch failed: ${(uiRes.errors || []).join(', ')}`);
      }
    } catch (err) {
      vscode.window.showErrorMessage(`AGY Sessions UI launch failed: ${err.message}`);
    }
  }

  async function cmdReloadAutoLatest() {
    try {
      const { stdout } = await runCli(['reboot', '--json'], 60000, { allowNonZeroJson: true });
      const res = JSON.parse(stdout);
      const opened = (res.opened || []).length;
      const skipped = (res.skipped || []).length;
      const errors = res.errors || [];
      if (!res.ok && opened === 0) {
        vscode.window.showErrorMessage(
          `AGY Sessions reboot failed: ${errors.join(', ') || 'no crash-recovery profile found.'}`
        );
        return;
      }
      vscode.window.showInformationMessage(
        `AGY Sessions: rebooted "${res.profileName || 'auto-latest'}" ` +
        `(${opened} opened, ${skipped} already live).`
      );
      if (errors.length) {
        vscode.window.showWarningMessage(`AGY Sessions reboot notes: ${errors.join(', ')}`);
      }
      writeHeartbeat();
      triggerBackgroundSync(3500);
    } catch (err) {
      vscode.window.showErrorMessage(`AGY Sessions reboot failed: ${err.message}`);
    }
  }

  async function cmdShowBrief() {
    try {
      const { stdout } = await runCli(['brief'], 20000);
      const channel = vscode.window.createOutputChannel('AGY Sessions Brief');
      context.subscriptions.push(channel);
      channel.clear();
      channel.append(stdout && stdout.trim() ? stdout : '(no crash-recovery profile found)');
      channel.show(true);
    } catch (err) {
      vscode.window.showErrorMessage(`AGY Sessions brief failed: ${err.message}`);
    }
  }

  async function cmdMenu() {
    const action = await vscode.window.showQuickPick(
      [
        { label: '$(play-circle) Reload Previous Session (All)', id: 'reloadLast' },
        { label: '$(history) Reload Last Known Good (auto-latest)', id: 'reloadAutoLatest' },
        { label: '$(file-text) Show Crash Brief', id: 'showBrief' },
        { label: '$(checklist) Pick Sessions to Reload...', id: 'pick' },
        { label: '$(bookmark) Load Saved Set...', id: 'loadSet' },
        { label: '$(save) Snapshot Current Open Sessions', id: 'snapshot' },
        { label: '$(tag) Save Open Sessions as Named Set...', id: 'saveSet' },
        { label: '$(globe) Open Browser Session Launcher', id: 'ui' },
      ],
      { placeHolder: 'AGY Sessions for Cursor' }
    );
    if (!action) return;
    if (action.id === 'reloadLast') return cmdReloadLast();
    if (action.id === 'reloadAutoLatest') return cmdReloadAutoLatest();
    if (action.id === 'showBrief') return cmdShowBrief();
    if (action.id === 'pick') return cmdPickAndReload();
    if (action.id === 'loadSet') return cmdLoadSet();
    if (action.id === 'snapshot') return cmdSnapshot();
    if (action.id === 'saveSet') return cmdSaveSet();
    if (action.id === 'ui') return cmdOpenUi();
  }

  context.subscriptions.push(
    vscode.commands.registerCommand('agySessions.menu', cmdMenu),
    vscode.commands.registerCommand('agySessions.reloadLast', cmdReloadLast),
    vscode.commands.registerCommand('agySessions.reloadAutoLatest', cmdReloadAutoLatest),
    vscode.commands.registerCommand('agySessions.showBrief', cmdShowBrief),
    vscode.commands.registerCommand('agySessions.pickAndReload', cmdPickAndReload),
    vscode.commands.registerCommand('agySessions.loadSet', cmdLoadSet),
    vscode.commands.registerCommand('agySessions.snapshot', cmdSnapshot),
    vscode.commands.registerCommand('agySessions.saveSet', cmdSaveSet),
    vscode.commands.registerCommand('agySessions.openUi', cmdOpenUi),
    vscode.window.onDidOpenTerminal(() => {
      writeHeartbeat();
      triggerBackgroundSync(3000);
      scheduleStabilitySync();
    }),
    vscode.window.onDidCloseTerminal(() => {
      writeHeartbeat();
      triggerBackgroundSync(3000);
      scheduleStabilitySync();
    }),
    vscode.window.onDidChangeWindowState(() => {
      writeHeartbeat();
    }),
    vscode.workspace.onDidChangeWorkspaceFolders(() => {
      writeHeartbeat();
    })
  );

  // Start watcher + polling fallback for bridge requests
  try {
    fsWatcher = fs.watch(REQUESTS_DIR, () => {
      processRequestQueue();
    });
  } catch (_) {
    fsWatcher = null;
  }

  const reqInterval = setInterval(() => processRequestQueue(), 600);
  const hbInterval = setInterval(() => writeHeartbeat(), 60000);

  context.subscriptions.push({
    dispose() {
      disposed = true;
      clearInterval(reqInterval);
      clearInterval(hbInterval);
      if (syncDebounceTimer) clearTimeout(syncDebounceTimer);
      if (stabilityTimer) clearTimeout(stabilityTimer);
      if (fsWatcher) {
        try { fsWatcher.close(); } catch (_) {}
      }
      if (uiServerChild) {
        try { uiServerChild.kill(); } catch (_) {}
        uiServerChild = null;
      }
      try {
        fs.unlinkSync(heartbeatFile);
      } catch (_) {}
    },
  });

  writeHeartbeat();
  processRequestQueue();
  triggerBackgroundSync(3000);
  if (vscode.window.terminals && vscode.window.terminals.length > 0) {
    scheduleStabilitySync();
  }
}

function deactivate() {
  // Cleanup handled via context.subscriptions disposables
}

module.exports = { activate, deactivate };
