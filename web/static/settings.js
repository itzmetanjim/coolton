/*
 * The settings popup: everything coolton's Slack App Home does, from the web.
 * Sections on the left (Sign out at the bottom), the chosen one on the right. All of it
 * goes through /api/settings (web/settings.py), the same stores Slack uses.
 */
(function () {
  'use strict';

  let deps = null; // { apiJson, getMe, onPolicyChange }
  let data = null; // GET /api/settings
  let current = 'account';
  let lastFocus = null;

  const overlay = document.getElementById('settingsOverlay');
  const searchInput = document.getElementById('settingsSearch');
  const tabsEl = document.getElementById('settingsTabs');
  const panel = document.getElementById('settingsPanel');
  const closeBtn = document.getElementById('settingsClose');

  // Grouped like the App Home: you, how coolton answers you, what it's connected to, upkeep.
  const ICONS = {
    account: '<circle cx="12" cy="8" r="3.6"/><path d="M5 20c.8-3.5 3.6-5.5 7-5.5s6.2 2 7 5.5"/>',
    models: '<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9.5 9.5h5v5h-5z"/><path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"/>',
    instructions: '<path d="M14.5 4.5 19.5 9.5 9 20H4v-5z"/><path d="M12.5 6.5 17.5 11.5"/>',
    display: '<path d="M4 6h16M4 12h10M4 18h6"/><circle cx="18" cy="16" r="2.5"/>',
    connections: '<path d="M9 7V3.5M15 7V3.5"/><path d="M6.5 7h11v4a5.5 5.5 0 0 1-11 0z"/><path d="M12 16.5V21"/>',
    reminders: '<path d="M6.5 16.5V11a5.5 5.5 0 0 1 11 0v5.5l1.5 1.5H5z"/><path d="M10 20.5a2.2 2.2 0 0 0 4 0"/>',
    system: '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
  };
  const SECTIONS = [
    { id: 'account', label: 'Account', group: 0, keywords: 'profile policy consent opt in out channel' },
    { id: 'models', label: 'Models', group: 1, keywords: 'byok endpoint api key openai default text image model' },
    { id: 'instructions', label: 'Instructions', group: 1, keywords: 'custom instructions prompt personal' },
    { id: 'display', label: 'Display', group: 1, keywords: 'thinking trace steps compact detailed progress usage budget tokens limit sandbox minutes tips guide features' },
    { id: 'connections', label: 'Connections', group: 2, keywords: 'mcp server slack integration notion linear' },
    { id: 'reminders', label: 'Reminders', group: 2, keywords: 'reminder schedule due scheduled task cron recurring pause trigger reaction reply' },
    { id: 'system', label: 'System', group: 3, keywords: 'fallback cache provider test version commit' },
  ];

  function sectionIcon(id) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'icon');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.innerHTML = ICONS[id] || '';
    return svg;
  }

  // --- tiny DOM helpers ----------------------------------------------------------------------

  function h(tag, attrs, ...children) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k === 'text') el.textContent = v;
      else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
      else if (v === true) el.setAttribute(k, '');
      else el.setAttribute(k, v);
    }
    for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) el.append(c);
    return el;
  }

  function section(title, desc, ...body) {
    return h('div', { class: 'set-section' },
      h('h3', { class: 'set-title', text: title }),
      desc ? h('p', { class: 'set-desc', text: desc }) : null,
      ...body);
  }

  // A setting as a row: what it is (and a line on what it does) on the left, its control on the right.
  function line(label, desc, ...controls) {
    return h('div', { class: 'set-line' },
      h('div', { class: 'set-line-text' },
        h('div', { class: 'set-line-label', text: label }),
        desc ? h('div', { class: 'set-line-desc', text: desc }) : null),
      h('div', { class: 'set-line-control' }, ...controls));
  }

  function field(label, input, hint) {
    const id = `f-${Math.random().toString(36).slice(2, 9)}`;
    input.id = id;
    return h('div', { class: 'set-field' },
      h('label', { for: id, text: label }), input,
      hint ? h('p', { class: 'set-hint', text: hint }) : null);
  }

  // A request's error text: its own when the session expired, else `fallback`.
  function failure(err, fallback) {
    return err && err.sessionExpired ? err.message : fallback;
  }

  function message(el, text, kind) {
    el.textContent = text || '';
    el.className = `set-msg${kind ? ` set-msg--${kind}` : ''}`;
  }

  // Not deps.apiJson: that throws "<path> -> <status>", and the API's own detail is more useful.
  async function call(path, method, body) {
    const resp = await fetch(`/api/settings${path}`, {
      method, credentials: 'same-origin',
      headers: body ? { 'Content-Type': 'application/json' } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    let json = null;
    try { json = await resp.json(); } catch (e) { json = null; }
    if (resp.status === 401) {
      const err = new Error('Your session expired. Reload the page to sign in again.');
      err.sessionExpired = true;
      throw err;
    }
    if (!resp.ok) {
      const detail = json && json.detail;
      throw new Error(typeof detail === 'string' ? detail : `Something went wrong (${resp.status})`);
    }
    return json;
  }

  async function reload() {
    data = await call('', 'GET');
  }

  // --- sections ---------------------------------------------------------------------------------

  function renderAccount() {
    const me = deps.getMe() || {};
    const status = h('p', { class: 'set-msg', role: 'status' });
    const consented = data.policy.consented;
    const optOut = h('button', {
      type: 'button', class: 'btn btn-danger', text: 'Opt out',
      onclick: async () => {
        if (optOut.dataset.confirm !== '1') {
          optOut.dataset.confirm = '1';
          optOut.textContent = 'Opt out? coolton will ask again';
          return;
        }
        optOut.disabled = true;
        try {
          await call('/policy', 'POST', { opt_in: false });
          deps.onPolicyChange(false);
          await reload();
          render();
        } catch (err) { optOut.disabled = false; message(status, failure(err, "Couldn't opt you out."), 'err'); }
      },
    });
    const policyLine = consented
      ? line('Opted in', 'Opting out makes coolton ask again before it answers you.',
        h('span', { class: 'set-pill set-pill--ok', text: 'Opted in' }), optOut)
      : line('Not opted in', 'coolton answers you once you opt in. You can also join the #coolton channel.',
        h('button', { type: 'button', class: 'btn btn-primary', text: 'opt in and join channel', onclick: () => optIn(true, status) }),
        h('button', { type: 'button', class: 'btn', text: 'opt in without joining channel', onclick: () => optIn(false, status) }));
    return [
      section('Profile', null,
        h('div', { class: 'set-profile' },
          h('img', { src: me.avatar_url || '', alt: '' }),
          h('div', {},
            h('div', { class: 'set-profile-name', text: me.display_name || '' }),
            h('div', { class: 'set-profile-id', text: me.slack_id || '' })))),
      section('Coolton policy', null,
        policyLine,
        line('The policy', 'What coolton does with your requests, and what it won\'t do.',
          h('a', { href: data.policy.url, target: '_blank', rel: 'noopener noreferrer', text: 'Read it in Slack' })),
        status),
    ];
  }

  async function optIn(join, status) {
    message(status, 'Opting in…');
    try {
      await call('/policy', 'POST', { opt_in: true, join_channel: join });
      deps.onPolicyChange(true);
      await reload();
      render();
    } catch (err) { message(status, failure(err, "Couldn't opt you in. Try again."), 'err'); }
  }

  function endpointForm(ep, onDone) {
    const name = h('input', { value: ep ? ep.name : '', placeholder: 'e.g. My OpenAI, My Groq', autocomplete: 'off' });
    const baseUrl = h('input', { value: ep ? ep.base_url : '', placeholder: 'https://api.openai.com/v1', autocomplete: 'off' });
    const apiKey = h('input', { type: 'password', placeholder: ep ? 'Leave blank to keep the current key' : 'sk-...', autocomplete: 'new-password' });
    const model = h('input', { value: ep ? ep.model : '', placeholder: 'e.g. gpt-4o, llama-3.3-70b-versatile', autocomplete: 'off' });
    const status = h('p', { class: 'set-msg', role: 'status' });
    const save = h('button', { type: 'submit', class: 'btn btn-primary', text: ep ? 'Save endpoint' : 'Add endpoint' });
    const form = h('form', { class: 'set-form' },
      field('Name', name), field('API base URL', baseUrl), field(ep ? 'API key' : 'API key', apiKey),
      field('Model ID', model),
      h('div', { class: 'set-row' }, save,
        h('button', { type: 'button', class: 'btn', text: 'Cancel', onclick: () => onDone(false) })),
      status);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      save.disabled = true;
      message(status, 'Saving…');
      const body = { name: name.value, base_url: baseUrl.value, api_key: apiKey.value, model: model.value };
      try {
        await call(ep ? `/endpoints/${encodeURIComponent(ep.id)}` : '/endpoints', ep ? 'PATCH' : 'POST', body);
        onDone(true);
      } catch (err) {
        save.disabled = false;
        message(status, err.message, 'err');
      }
    });
    return form;
  }

  function renderModels() {
    const list = h('div', { class: 'set-list' });
    const addSlot = h('div');
    const addBtn = h('button', { type: 'button', class: 'btn', text: 'Add endpoint', onclick: () => showForm(addSlot, null) });
    const showForm = (slot, ep) => {
      if (slot === addSlot) addBtn.hidden = true;
      slot.replaceChildren(endpointForm(ep, async (saved) => {
        if (saved) { await reload(); render(); return; }
        slot.replaceChildren();
        addBtn.hidden = false;
      }));
    };
    if (!data.endpoints.length) list.append(h('p', { class: 'set-empty', text: 'No endpoints yet. coolton uses its own models.' }));
    for (const ep of data.endpoints) {
      const slot = h('div');
      const del = h('button', {
        type: 'button', class: 'btn btn-small btn-danger', text: 'Delete',
        onclick: async () => {
          if (del.dataset.confirm !== '1') { del.dataset.confirm = '1'; del.textContent = 'Delete?'; return; }
          del.disabled = true;
          try {
            await call(`/endpoints/${encodeURIComponent(ep.id)}`, 'DELETE');
          } catch (err) {
            del.disabled = false;
            del.dataset.confirm = '';
            del.textContent = failure(err, "Couldn't delete. Delete");
            return;
          }
          await reload();
          render();
        },
      });
      list.append(h('div', { class: 'set-item' },
        h('div', { class: 'set-item-main' },
          h('div', { class: 'set-item-title', text: ep.name }),
          h('div', { class: 'set-item-sub', text: `${ep.model} · ${ep.base_url}` })),
        h('div', { class: 'set-item-actions' },
          h('button', { type: 'button', class: 'btn btn-small', text: 'Edit', onclick: () => showForm(slot, ep) }),
          del)), slot);
    }

    const select = (kind, current, noneLabel) => {
      const status = h('span', { class: 'set-msg', role: 'status' });
      const sel = h('select', {},
        h('option', { value: '', text: noneLabel }),
        data.endpoints.map((ep) => h('option', { value: ep.id, text: `${ep.name} (${ep.model})`, selected: ep.id === current })));
      sel.addEventListener('change', async () => {
        try {
          await call('/defaults', 'PUT', { kind, endpoint_id: sel.value || null });
          data[`${kind}_endpoint_id`] = sel.value || null;
          message(status, 'Saved', 'ok');
        } catch (err) { message(status, failure(err, "Couldn't save"), 'err'); }
      });
      return h('div', { class: 'set-inline' }, sel, status);
    };

    return [
      section('Your endpoints (BYOK)',
        'Any OpenAI-compatible API. Keys are stored encrypted and only used for your own requests.',
        list,
        addSlot,
        addBtn),
      section('Defaults', null,
        line('Text model', 'What coolton answers you with.',
          select('text', data.text_endpoint_id, "coolton's own models (no BYOK)")),
        line('Image model', 'What coolton generates images with.',
          select('image', data.image_endpoint_id, 'Image generation off'))),
    ];
  }

  function renderInstructions() {
    const max = data.instructions_max || 3000;
    const area = h('textarea', { rows: '10', maxlength: String(max), placeholder: 'e.g. Answer briefly. I mostly write Python.' });
    area.value = data.instructions || '';
    const count = h('span', { class: 'set-hint' });
    const updateCount = () => { count.textContent = `${area.value.length} / ${max}`; };
    area.addEventListener('input', updateCount);
    updateCount();
    const status = h('p', { class: 'set-msg', role: 'status' });
    const save = async (text) => {
      try {
        await call('/instructions', 'PUT', { text });
        data.instructions = text;
        area.value = text;
        updateCount();
        message(status, text.trim() ? 'Saved' : 'Cleared', 'ok');
      } catch (err) { message(status, failure(err, "Couldn't save"), 'err'); }
    };
    return [section('Custom instructions',
      'coolton follows these in every conversation with you, on Slack and here.',
      area, h('div', { class: 'set-row' },
        h('button', { type: 'button', class: 'btn btn-primary', text: 'Save', onclick: () => save(area.value) }),
        h('button', { type: 'button', class: 'btn', text: 'Clear', onclick: () => save('') }),
        count),
      status)];
  }

  function renderDisplay() {
    const status = h('span', { class: 'set-msg', role: 'status' });
    const current = data.trace_style === 'compact' ? 'compact' : 'detailed';
    const sel = h('select', {},
      h('option', { value: 'detailed', text: 'Detailed', selected: current === 'detailed' }),
      h('option', { value: 'compact', text: 'Compact', selected: current === 'compact' }));
    sel.addEventListener('change', async () => {
      try {
        await call('/prefs', 'PUT', { trace_style: sel.value });
        data.trace_style = sel.value;
        if (deps.onTraceStyle) deps.onTraceStyle(sel.value);
        message(status, 'Saved', 'ok');
      } catch (err) { message(status, failure(err, "Couldn't save"), 'err'); }
    });
    const u = data.usage;
    const usage = u ? section('Usage today', null,
      line('Model tokens', u.limited ? `Resets at midnight UTC, in ${u.resets_in}. Turns on your own model don't count.` : 'You have no daily limit.',
        h('span', { text: u.token_budget ? `${u.tokens.toLocaleString()} of ${u.token_budget.toLocaleString()}` : u.tokens.toLocaleString() })),
      line('Sandbox minutes', 'Time a sandbox ran for your turns.',
        h('span', { text: u.sandbox_budget_minutes ? `${u.sandbox_minutes} of ${u.sandbox_budget_minutes}` : String(u.sandbox_minutes) }))) : null;
    const tipsStatus = h('span', { class: 'set-msg', role: 'status' });
    const tips = h('select', {},
      h('option', { value: 'on', text: 'On', selected: data.tips !== false }),
      h('option', { value: 'off', text: 'Off', selected: data.tips === false }));
    tips.addEventListener('change', async () => {
      try {
        await call('/prefs', 'PUT', { tips: tips.value === 'on' });
        data.tips = tips.value === 'on';
        message(tipsStatus, 'Saved', 'ok');
      } catch (err) { message(tipsStatus, failure(err, "Couldn't save"), 'err'); }
    });
    const guide = data.guide_url
      ? h('a', { href: data.guide_url, target: '_blank', rel: 'noopener noreferrer', text: 'Everything coolton can do' })
      : null;
    return [usage, section('Thinking trace', null,
      line('How turns show their work',
        'Detailed lists every step with what went in and came out. Compact groups them into a few named steps, one line per action. Applies here (past turns too) and in Slack from your next turn.',
        h('div', { class: 'set-inline' }, sel, status))),
    section('Usage tips', null,
      line('Tips under replies',
        "A short tip under coolton's replies in Slack about a feature you might not know, with a link to learn more.",
        h('div', { class: 'set-inline' }, tips, tipsStatus)),
      guide)];
  }

  function renderConnections() {
    const mcp = data.slack_mcp;
    const slackStatus = line('Slack MCP server', 'Lets coolton search and read Slack for you.',
      mcp.connected
        ? h('span', { class: 'set-pill set-pill--ok', text: 'Connected' })
        : h('span', { class: 'set-inline' }, h('span', { class: 'set-pill set-pill--err', text: 'Disconnected' }),
          mcp.install_url ? h('a', { href: mcp.install_url, target: '_blank', rel: 'noopener noreferrer', text: 'Connect' }) : null));

    const list = h('div', { class: 'set-list' });
    if (!data.mcp_servers.length) list.append(h('p', { class: 'set-empty', text: 'No MCP servers yet.' }));
    for (const server of data.mcp_servers) {
      const remove = h('button', {
        type: 'button', class: 'btn btn-small btn-danger', text: 'Remove',
        onclick: async () => {
          if (remove.dataset.confirm !== '1') { remove.dataset.confirm = '1'; remove.textContent = 'Remove?'; return; }
          remove.disabled = true;
          try {
            await call(`/mcp-servers/${encodeURIComponent(server.id)}`, 'DELETE');
          } catch (err) {
            remove.disabled = false;
            remove.dataset.confirm = '';
            remove.textContent = failure(err, "Couldn't remove. Remove");
            return;
          }
          await reload();
          render();
        },
      });
      list.append(h('div', { class: 'set-item' },
        h('div', { class: 'set-item-main' },
          h('div', { class: 'set-item-title', text: server.name }),
          h('div', { class: 'set-item-sub', text: `${server.url} · ${server.transport === 'sse' ? 'SSE' : 'Streamable HTTP'}` })),
        h('div', { class: 'set-item-actions' }, remove)));
    }

    const name = h('input', { placeholder: 'e.g. My Notion, My Linear', autocomplete: 'off' });
    const url = h('input', { placeholder: 'https://mcp.example.com/mcp', autocomplete: 'off' });
    const token = h('input', { type: 'password', placeholder: 'Optional', autocomplete: 'new-password' });
    const transport = h('select', {},
      h('option', { value: 'auto', text: 'Detect automatically' }),
      h('option', { value: 'http', text: 'Streamable HTTP' }),
      h('option', { value: 'sse', text: 'SSE' }));
    const headers = h('textarea', { rows: '3', placeholder: 'X-Api-Key: ...' });
    const status = h('p', { class: 'set-msg', role: 'status' });
    const add = h('button', { type: 'submit', class: 'btn btn-primary', text: 'Connect and add' });
    const form = h('form', { class: 'set-form' },
      field('Name', name), field('Server URL', url), field('Bearer token', token),
      field('Transport', transport), field('Extra headers', headers, 'One "Name: value" per line. Stored encrypted.'),
      h('div', { class: 'set-row' }, add), status);
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      add.disabled = true;
      message(status, 'Connecting…');
      try {
        await call('/mcp-servers', 'POST', {
          name: name.value, url: url.value, token: token.value, transport: transport.value, headers: headers.value,
        });
        await reload();
        render();
      } catch (err) {
        add.disabled = false;
        message(status, err.message, 'err');
      }
    });

    return [
      section('Slack', null, slackStatus),
      section('Your MCP servers',
        "coolton loads these servers' tools every time you message it. Any remote MCP server works, over Streamable HTTP or SSE; a local (stdio) one needs an HTTP bridge first.",
        list),
      section('Add an MCP server', 'coolton connects to it first and only saves it if it answers.', form),
    ];
  }

  function when(ts) {
    return new Date(ts * 1000).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  }

  // A button that runs `request`, then reloads the settings and redraws.
  function actionButton(label, cls, request, confirmText) {
    const btn = h('button', { type: 'button', class: `btn ${cls}`, text: label });
    btn.addEventListener('click', async () => {
      if (confirmText && !window.confirm(confirmText)) return;
      btn.disabled = true;
      try { await request(); await reload(); render(); } catch (err) { btn.disabled = false; window.alert(err.message || "Couldn't do that"); }
    });
    return btn;
  }

  function renderReminders() {
    const list = h('div', { class: 'set-list' });
    if (!data.reminders.length) list.append(h('p', { class: 'set-empty', text: 'No pending reminders. Ask coolton to set one.' }));
    for (const r of data.reminders) {
      list.append(h('div', { class: 'set-item' },
        h('div', { class: 'set-item-main' },
          h('div', { class: 'set-item-title', text: r.text }),
          h('div', { class: 'set-item-sub', text: `due ${when(r.due_at)}` })),
        actionButton('Cancel', 'btn-small', () => call(`/reminders/${encodeURIComponent(r.id)}`, 'DELETE'))));
    }
    const tasks = h('div', { class: 'set-list' });
    const scheduled = data.scheduled_tasks || [];
    if (!scheduled.length) tasks.append(h('p', { class: 'set-empty', text: 'No scheduled tasks. Ask coolton to do something on a schedule.' }));
    for (const t of scheduled) {
      const id = encodeURIComponent(t.id);
      let state = t.paused ? 'paused' : (t.next_run_at ? `next ${when(t.next_run_at)}` : 'active');
      if (t.quiet) state += ' · quiet';
      if (t.until) state += ` · until: ${t.until}`;
      tasks.append(h('div', { class: 'set-item' },
        h('div', { class: 'set-item-main' },
          h('div', { class: 'set-item-title', text: t.prompt }),
          h('div', { class: 'set-item-sub', text: `${t.cron} (${t.timezone}) · ${state}` }),
          t.consecutive_failures ? h('div', { class: 'set-item-sub', text: `${t.consecutive_failures} failed in a row: ${t.last_error || 'unknown error'}` }) : null),
        h('div', { class: 'set-inline' },
          actionButton('Run now', 'btn-small', () => call(`/scheduled-tasks/${id}/run`, 'POST')),
          actionButton(t.paused ? 'Resume' : 'Pause', 'btn-small', () => call(`/scheduled-tasks/${id}/${t.paused ? 'resume' : 'pause'}`, 'POST')),
          actionButton('Delete', 'btn-small btn-danger', () => call(`/scheduled-tasks/${id}`, 'DELETE'), 'Delete this scheduled task? It stops running, and this can\'t be undone.'))));
    }
    const triggerList = h('div', { class: 'set-list' });
    const triggers = data.triggers || [];
    if (!triggers.length) triggerList.append(h('p', { class: 'set-empty', text: 'No triggers. Ask coolton to do something when a message gets some replies or reactions.' }));
    for (const t of triggers) {
      triggerList.append(h('div', { class: 'set-item' },
        h('div', { class: 'set-item-main' },
          h('div', { class: 'set-item-title', text: t.prompt }),
          t.watch
            ? h('div', { class: 'set-item-sub' }, `on ${t.description} in `, h('a', { href: t.link, target: '_blank', rel: 'noopener noreferrer', text: 'this channel' }))
            : h('div', { class: 'set-item-sub' }, 'when ', h('a', { href: t.link, target: '_blank', rel: 'noopener noreferrer', text: 'this message' }), ` reaches ${t.description}`)),
        actionButton('Cancel', 'btn-small', () => call(`/triggers/${encodeURIComponent(t.id)}`, 'DELETE'))));
    }
    return [section('Reminders', 'One-off messages coolton sends you.', list),
      section('Scheduled tasks', 'Prompts coolton runs on a schedule, in the channel they were made in.', tasks),
      section('Triggers', 'Prompts coolton runs once when a message gets enough replies or reactions, or each time a channel watch matches.', triggerList)];
  }

  function renderSystem() {
    const status = h('p', { class: 'set-msg', role: 'status' });
    const clear = h('button', {
      type: 'button', class: 'btn btn-danger', text: 'Clear fallback cache',
      onclick: async () => {
        clear.disabled = true;
        try {
          await call('/fallback-cache/clear', 'POST');
          message(status, 'Cleared. Re-testing every provider in the background; it should be current within a minute or so.', 'ok');
        } catch (err) { message(status, failure(err, "Couldn't clear it"), 'err'); }
        clear.disabled = false;
      },
    });
    const parts = [];
    if (data.is_admin) {
      parts.push(section('Providers', null,
        line('AI fallback cache',
          'Every 30 minutes coolton re-tests every provider and updates which one to try first. Clearing re-tests now.',
          clear), status));

      const results = h('div', { class: 'set-list' });
      const testStatus = h('p', { class: 'set-msg', role: 'status' });
      const pick = h('select', {}, h('option', { value: '', text: 'All providers' }),
        data.providers.map((p) => h('option', { value: p.name, text: `${p.name} / ${p.model}` })));
      const run = h('button', {
        type: 'button', class: 'btn', text: 'Run test',
        onclick: async () => {
          run.disabled = true;
          results.replaceChildren();
          message(testStatus, 'Testing… this can take a minute.');
          try {
            const out = await call('/providers/test', 'POST', { provider: pick.value });
            message(testStatus, '');
            for (const r of out.results) {
              results.append(h('div', { class: `set-item set-test ${r.ok ? 'ok' : 'err'}` },
                h('div', { class: 'set-item-main' },
                  h('div', { class: 'set-item-title', text: `${r.ok ? '✓' : '✕'} ${r.display} · ${r.seconds}s` }),
                  h('pre', { class: 'set-item-sub', text: r.detail || '' }))));
            }
          } catch (err) { message(testStatus, err.message, 'err'); }
          run.disabled = false;
        },
      });
      parts.push(section('Provider tests', 'Maintainer only: real model calls to each provider, and the results update the fallback cache.',
        h('div', { class: 'set-inline' }, pick, run), testStatus, results));
    }
    const commit = data.commit || {};
    parts.push(section('About', null, line('Running commit', null,
      commit.url ? h('a', { href: commit.url, target: '_blank', rel: 'noopener noreferrer' }, h('code', { text: commit.hash })) : h('code', { text: commit.hash || '?' }))));
    return parts;
  }

  const RENDERERS = {
    account: renderAccount, models: renderModels, instructions: renderInstructions, display: renderDisplay,
    connections: renderConnections, reminders: renderReminders, system: renderSystem,
  };

  function matchingSections() {
    const q = (searchInput.value || '').trim().toLowerCase();
    if (!q) return SECTIONS;
    return SECTIONS.filter((s) => `${s.label} ${s.keywords}`.toLowerCase().includes(q));
  }

  function renderTabs() {
    const shown = matchingSections();
    const items = [];
    let group = null;
    for (const s of shown) {
      if (group !== null && s.group !== group) items.push(h('div', { class: 'settings-divider', role: 'presentation' }));
      group = s.group;
      const tab = h('button', {
        type: 'button', role: 'tab', class: `settings-tab${s.id === current ? ' active' : ''}`,
        'aria-selected': s.id === current ? 'true' : 'false',
        onclick: () => { current = s.id; render(); panel.focus(); },
      }, sectionIcon(s.id), h('span', { text: s.label }));
      items.push(tab);
    }
    if (!shown.length) items.push(h('p', { class: 'settings-noresult', text: 'No matching settings' }));
    tabsEl.replaceChildren(...items);
  }

  function render() {
    renderTabs();
    const title = SECTIONS.find((s) => s.id === current).label;
    panel.replaceChildren(h('h2', { class: 'settings-panel-title', text: title }), ...RENDERERS[current]().filter(Boolean));
  }

  searchInput.addEventListener('input', renderTabs);
  searchInput.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    const first = matchingSections()[0];
    if (first) { current = first.id; searchInput.value = ''; render(); panel.focus(); }
  });

  function onKey(e) {
    if (e.key === 'Escape') { e.preventDefault(); close(); return; }
    if (e.key !== 'Tab') return;
    const focusable = overlay.querySelectorAll('button, a[href], input, select, textarea, [tabindex]:not([tabindex="-1"])');
    const list = Array.from(focusable).filter((el) => !el.disabled && el.offsetParent !== null);
    if (!list.length) return;
    const first = list[0];
    const last = list[list.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  }

  async function open(section) {
    if (section) current = section;
    lastFocus = document.activeElement;
    searchInput.value = '';
    overlay.hidden = false;
    panel.replaceChildren(h('p', { class: 'set-desc', text: 'Loading…' }));
    document.addEventListener('keydown', onKey, true);
    closeBtn.focus();
    try {
      await reload();
      render();
    } catch (err) {
      panel.replaceChildren(h('p', { class: 'set-msg set-msg--err', text: "Couldn't load your settings. Try again." }));
    }
  }

  function close() {
    overlay.hidden = true;
    document.removeEventListener('keydown', onKey, true);
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }

  closeBtn.addEventListener('click', close);
  overlay.addEventListener('mousedown', (e) => { if (e.target === overlay) close(); });
  panel.tabIndex = -1;

  window.CooltonSettings = {
    init(d) { deps = d; },
    open,
    close,
  };
})();
