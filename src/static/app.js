// Dashboard enhancements
document.addEventListener("DOMContentLoaded", () => {
  // Clipboard write with a fallback for non-secure origins: `navigator.clipboard`
  // only exists on https or localhost, and a user can reach this dashboard over a
  // LAN address, where the API is undefined rather than merely denied.
  async function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (_) {
        /* fall through to the textarea path */
      }
    }
    const scratch = document.createElement("textarea");
    scratch.value = text;
    scratch.setAttribute("readonly", "");
    scratch.style.position = "fixed";
    scratch.style.top = "-1000px";
    scratch.style.opacity = "0";
    document.body.appendChild(scratch);
    scratch.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {
      ok = false;
    }
    document.body.removeChild(scratch);
    return ok;
  }

  document.querySelectorAll(".copy-key-btn").forEach((btn) => {
    const icon = btn.querySelector(".copy-key-icon");
    const original = icon ? icon.src : "";
    btn.addEventListener("click", async () => {
      const cell = btn.closest(".key-cell");
      const code = cell && cell.querySelector(".key-value");
      const key = code && (code.dataset.full || code.textContent || "").trim();
      if (!key) return;
      const ok = await copyText(key);
      btn.title = ok ? "Copied" : "Copy failed";
      btn.setAttribute("aria-label", btn.title);
      if (icon) icon.src = ok ? "/static/icons/check-svgrepo-com.svg" : original;
      setTimeout(() => {
        if (icon) icon.src = original;
        btn.title = "Copy key";
        btn.setAttribute("aria-label", "Copy key");
      }, 1400);
    });
  });

  document.querySelectorAll(".toggle-key-btn").forEach((btn) => {
    const icon = btn.querySelector(".toggle-key-icon");
    btn.addEventListener("click", () => {
      const cell = btn.closest(".key-cell");
      const code = cell && cell.querySelector(".key-value");
      if (!code) return;
      // A blurred key cannot be read or copied; revealing it restores both.
      const hidden = code.classList.contains("blurred");
      if (hidden) {
        code.classList.remove("blurred");
        code.dataset.visible = "true";
        if (icon) icon.src = "/static/icons/eye-slash-svgrepo-com.svg";
        btn.setAttribute("aria-label", "Hide key");
        btn.title = "Hide key";
      } else {
        code.classList.add("blurred");
        code.dataset.visible = "false";
        if (icon) icon.src = "/static/icons/eye-svgrepo-com.svg";
        btn.setAttribute("aria-label", "Show key");
        btn.title = "Show key";
      }
    });
  });


  // Minimal JSON highlighter for the dashboard's code blocks (keys, strings,
  // numbers and literals get IDE colours; textContent is preserved for copying).
  function esc(t) {
    return t.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function highlightJson(el) {
    const src = el.textContent;
    const re = /"(?:\\.|[^"\\])*"|\b(?:true|false|null)\b|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g;
    let html = '';
    let last = 0;
    let m;
    while ((m = re.exec(src)) !== null) {
      html += esc(src.slice(last, m.index));
      const tok = m[0];
      if (tok.charAt(0) === '"') {
        // A quoted token is a key when only whitespace and a colon follow it.
        const isKey = /^\s*:/.test(src.slice(m.index + tok.length));
        html += '<span class="' + (isKey ? 'tok-key' : 'tok-string') + '">' + esc(tok) + '</span>';
      } else if (tok === 'true' || tok === 'false' || tok === 'null') {
        html += '<span class="tok-literal">' + tok + '</span>';
      } else {
        html += '<span class="tok-number">' + tok + '</span>';
      }
      last = m.index + tok.length;
    }
    html += esc(src.slice(last));
    el.innerHTML = html;
  }

  document.querySelectorAll('code[data-lang="json"]').forEach(highlightJson);

  function fmtTheos(v) {
    const n = Number(v);
    return isFinite(n) ? n.toFixed(2) : String(v);
  }

  function fmtWhen(iso) {
    const d = new Date(iso);
    return isNaN(d.getTime()) ? String(iso) : d.toLocaleString();
  }

  function fmtCredits(data) {
    if (!data) return 'No data';
    if (!data.ok) {
      const err = data.error || ('HTTP ' + (data.status || '?'));
      return err;
    }
    // Live Theos quota from upstream /theos (balance/granted/refresh_at).
    if (data.balance != null) {
      let text = fmtTheos(data.balance) + ' Theos left';
      if (data.granted != null) text += ' / ' + fmtTheos(data.granted) + ' granted';
      if (data.refresh_at) text += ' \u00b7 refresh ' + fmtWhen(data.refresh_at);
      return text;
    }
    const c = data.credits || {};
    if (c.total_chat_credits_dollar != null) return '$' + c.total_chat_credits_dollar + ' left';
    if (c.free_chat_credits_dollar != null || c.purchased_chat_credits_dollar != null) {
      const free = c.free_chat_credits_dollar != null ? ('$' + c.free_chat_credits_dollar) : '?';
      const paid = c.purchased_chat_credits_dollar != null ? ('$' + c.purchased_chat_credits_dollar) : '?';
      return free + ' free / ' + paid + ' paid';
    }
    if (c.total_chat_credits != null) return String(c.total_chat_credits) + ' credits';
    try { return JSON.stringify(c); } catch (_) { return 'ok'; }
  }

  async function checkCredits(btn) {
    const keyId = btn.dataset.keyId;
    const resultEl = document.querySelector('.credits-result[data-key-id="' + keyId + '"]');
    if (!keyId || !resultEl) return;
    btn.disabled = true;
    const oldText = btn.textContent;
    btn.textContent = '...';
    resultEl.textContent = 'Checking...';
    resultEl.classList.remove('credits-ok', 'credits-err');
    try {
      const resp = await fetch('/admin/api/keys/' + encodeURIComponent(keyId) + '/credits', { credentials: 'same-origin' });
      const data = await resp.json().catch(() => ({ ok: false, error: 'invalid_json', status: resp.status }));
      if (!resp.ok && data && data.ok === undefined) data.ok = false;
      resultEl.textContent = fmtCredits(data);
      resultEl.classList.add(data.ok ? 'credits-ok' : 'credits-err');
      resultEl.title = JSON.stringify(data, null, 2);
    } catch (e) {
      resultEl.textContent = 'request failed';
      resultEl.classList.add('credits-err');
      resultEl.title = String(e);
    } finally {
      btn.disabled = false;
      btn.textContent = oldText;
    }
  }

  document.querySelectorAll('.check-credits-btn').forEach((btn) => {
    btn.addEventListener('click', () => checkCredits(btn));
  });

  // Awakening timer: the server owns the deadline, this only counts down to it. When
  // the clock reaches zero (or a manual pass runs) the state is re-read once.
  const awakenBar = document.getElementById('awaken-bar');
  if (awakenBar) {
    const awakenClock = document.getElementById('awaken-clock');
    const awakenMeta = document.getElementById('awaken-meta');
    const awakenNow = document.getElementById('awaken-now');
    let nextRunAt = awakenBar.dataset.nextRun ? Number(awakenBar.dataset.nextRun) * 1000 : null;
    let awakenRunning = awakenBar.dataset.running === '1';
    let awakenSyncing = false;

    const two = (value) => String(value).padStart(2, '0');
    const formatLeft = (msLeft) => {
      const total = Math.max(0, Math.round(msLeft / 1000));
      const hours = Math.floor(total / 3600);
      const minutes = Math.floor((total % 3600) / 60);
      const seconds = total % 60;
      return hours ? hours + ':' + two(minutes) + ':' + two(seconds) : minutes + ':' + two(seconds);
    };

    const applyState = (state) => {
      if (!state) return;
      awakenRunning = Boolean(state.running);
      nextRunAt = state.next_run_at ? Number(state.next_run_at) * 1000 : null;
      awakenBar.dataset.running = awakenRunning ? '1' : '0';
      awakenBar.dataset.nextRun = state.next_run_at ? String(state.next_run_at) : '';
      awakenBar.classList.toggle('is-running', awakenRunning);
      if (awakenBar.dataset.enabled === '0') {
        awakenClock.textContent = 'off';
      } else {
        awakenClock.textContent = state.clock || formatLeft((nextRunAt || Date.now()) - Date.now());
      }
      if (awakenMeta) {
        awakenMeta.textContent = state.summary || '';
        if (state.detail) awakenMeta.title = state.detail;
      }
    };

    const summaryText = (state) => {
      if (!state.enabled) return 'disabled';
      if (state.running) return 'awakening now';
      const last = state.last;
      if (!last) return 'starting';
      const failed = last.failed ? ' · ' + last.failed + ' failed' : '';
      return last.booted + '/' + last.keys + ' keys awake' + failed + ' · pass #' + state.passes;
    };

    const resync = async () => {
      if (awakenSyncing) return;
      awakenSyncing = true;
      try {
        const resp = await fetch('/admin/api/awaken', { credentials: 'same-origin' });
        const state = await resp.json();
        state.summary = summaryText(state);
        applyState(state);
      } catch (_) {
        /* keep counting locally; the next tick retries */
      } finally {
        awakenSyncing = false;
      }
    };

    const tick = () => {
      if (awakenBar.dataset.enabled === '0') {
        awakenClock.textContent = 'off';
        return;
      }
      if (awakenRunning) {
        awakenClock.textContent = 'running';
        return;
      }
      if (nextRunAt === null) {
        awakenClock.textContent = '--:--';
        return;
      }
      const left = nextRunAt - Date.now();
      awakenClock.textContent = formatLeft(left);
      if (left <= 0) resync();
    };

    if (awakenNow) {
      awakenNow.addEventListener('click', async () => {
        awakenNow.disabled = true;
        awakenRunning = true;
        awakenBar.classList.add('is-running');
        awakenClock.textContent = 'running';
        try {
          const resp = await fetch('/admin/api/awaken', { method: 'POST', credentials: 'same-origin' });
          const state = await resp.json();
          state.summary = summaryText(state);
          applyState(state);
        } catch (_) {
          resync();
        } finally {
          awakenNow.disabled = false;
        }
      });
    }

    awakenBar.dataset.running = awakenRunning ? '1' : '0';
    resync();
    window.setInterval(tick, 250);
  }

  // "Provision": replay the desktop app's sign-in handshake for one key, then show what
  // the upstream actually does with an image for that session.
  function fmtSession(data) {
    if (!data) return 'No data';
    if (data.vision === true) return 'vision: images';
    if (data.vision === false) return 'vision: placeholder';
    if (data.reason === 'attest_helper_missing') return 'helper missing';
    return data.vision === null ? 'inconclusive' : '—';
  }

  async function provisionSession(btn) {
    const keyId = btn.dataset.keyId;
    const resultEl = document.querySelector('.session-result[data-key-id="' + keyId + '"]');
    if (!keyId || !resultEl) return;
    btn.disabled = true;
    const oldText = btn.textContent;
    btn.textContent = '...';
    resultEl.textContent = 'provisioning...';
    resultEl.classList.remove('credits-ok', 'credits-err');
    try {
      const resp = await fetch('/admin/api/keys/' + encodeURIComponent(keyId) + '/session', {
        method: 'POST',
        credentials: 'same-origin',
      });
      const data = await resp.json().catch(() => ({ ok: false, error: 'invalid_json', status: resp.status }));
      resultEl.textContent = fmtSession(data);
      resultEl.classList.add(data.vision === true ? 'credits-ok' : 'credits-err');
      resultEl.title = (data.steps || [])
        .map((s) => s.step + ': ' + (s.status === 'ok' ? 'ok' : 'failed') + ' (' + s.detail + ')')
        .join(' | ') || JSON.stringify(data, null, 2);
    } catch (e) {
      resultEl.textContent = 'request failed';
      resultEl.classList.add('credits-err');
      resultEl.title = String(e);
    } finally {
      btn.disabled = false;
      btn.textContent = oldText;
    }
  }

  document.querySelectorAll('.provision-btn').forEach((btn) => {
    btn.addEventListener('click', () => provisionSession(btn));
  });

  // Click-to-zoom for the instruction screenshots: the full-size copy fades in
  // over a backdrop that fades to near-black. Click anywhere or press Esc to close.
  const viewer = document.getElementById('shot-viewer');
  if (viewer) {
    const viewImg = viewer.querySelector('img');
    let lastFocus = null;

    const openViewer = (src, alt) => {
      if (!src) return;
      viewImg.src = src;
      viewImg.alt = alt || '';
      lastFocus = document.activeElement;
      viewer.classList.add('is-open');
      viewer.setAttribute('aria-hidden', 'false');
      document.body.classList.add('no-scroll');
      viewer.focus();
    };

    const closeViewer = () => {
      if (!viewer.classList.contains('is-open')) return;
      viewer.classList.remove('is-open');
      viewer.setAttribute('aria-hidden', 'true');
      document.body.classList.remove('no-scroll');
      if (lastFocus && typeof lastFocus.focus === 'function') lastFocus.focus();
      lastFocus = null;
    };

    document.querySelectorAll('.shot img').forEach((img) => {
      img.tabIndex = 0;
      img.setAttribute('role', 'button');
      img.setAttribute('aria-label', 'Open full-size screenshot');
      img.addEventListener('click', () => openViewer(img.currentSrc || img.src, img.alt));
      img.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter' || ev.key === ' ' || ev.key === 'Spacebar') {
          ev.preventDefault();
          openViewer(img.currentSrc || img.src, img.alt);
        }
      });
    });

    viewer.addEventListener('click', closeViewer);
    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape') closeViewer();
    });
  }

  // LLM models browser: fetch /v1/models, hide the button, list every model in
  // an animated accordion that reveals all of the upstream's fields.
  const fetchModelsBtn = document.getElementById('fetch-models-btn');
  const modelsList = document.getElementById('models-list');
  const modelsStatus = document.getElementById('models-status');

  function setModelsStatus(text, isError) {
    if (!modelsStatus) return;
    modelsStatus.textContent = text || '';
    modelsStatus.classList.toggle('models-status-error', !!isError);
  }

  function showModelSkeleton(count) {
    if (!modelsList) return;
    modelsList.innerHTML = '';
    for (let i = 0; i < count; i += 1) {
      const bar = document.createElement('div');
      bar.className = 'model-skeleton';
      modelsList.appendChild(bar);
    }
  }

  function formatFieldValue(value) {
    if (value === null || value === undefined) return String(value);
    if (typeof value === 'object') {
      try { return JSON.stringify(value); } catch (_) { return String(value); }
    }
    return String(value);
  }

  function renderModelFields(model) {
    const dl = document.createElement('dl');
    dl.className = 'model-meta';
    const keys = Object.keys(model).sort((a, b) => {
      if (a === 'id') return -1;
      if (b === 'id') return 1;
      return a.localeCompare(b);
    });
    keys.forEach((key) => {
      const row = document.createElement('div');
      row.className = 'model-field';
      const dt = document.createElement('dt');
      dt.textContent = key;
      const dd = document.createElement('dd');
      const text = formatFieldValue(model[key]);
      if (typeof model[key] === 'object' || text.length > 48) {
        const code = document.createElement('code');
        code.textContent = text;
        dd.appendChild(code);
      } else {
        dd.textContent = text;
      }
      row.append(dt, dd);
      dl.appendChild(row);
    });
    return dl;
  }

  // Brand icons pulled from openrouter.ai/images/icons and stored in
  // static/icons/. Anything unmatched falls back to a monogram tile.
  const MODEL_ICON_RULES = [
    [/claude|anthropic/, 'anthropic.svg'],
    [/gpt|chatgpt|\bo[134]\b|davinci|text-embedding|whisper|dall-e|sora/, 'openai.svg'],
    [/gemini/, 'google-gemini.svg'],
    [/gemma|palm\b|bard/, 'google-ai-studio.svg'],
    [/vertex/, 'google-vertex.svg'],
    [/azure/, 'azure.svg'],
    [/phi-|microsoft/, 'microsoft.svg'],
    [/nova/, 'amazon-nova.png'],
    [/titan|amazon|bedrock/, 'bedrock.svg'],
    [/coreweave/, 'coreweave.svg'],
    [/sonar|perplexity/, 'perplexity.svg'],
    [/mercury|inception/, 'inception.svg'],
    [/cloudflare|workers-ai/, 'cloudflare.svg'],
    [/mixtral|mistral|codestral|pixtral|devstral/, 'mistral.png'],
    [/llama|\bmeta\b|\bmuse\b/, 'meta.png'],
    [/qwq|qwen/, 'qwen.png'],
    [/kimi|moonshot/, 'moonshot.png'],
    [/command[- ]?r|\baya\b|cohere/, 'cohere.png'],
    [/deepseek/, 'deepseek.png'],
    [/together/, 'together.png'],
    [/grok|\bx-?ai\b/, 'xai.png'],
    [/nemotron|nvidia/, 'nvidia.png'],
    [/groq/, 'groq.png'],
    [/hunyuan|tencent/, 'tencent.png'],
    [/liquid/, 'liquid.png'],
    [/kwaipilot/, 'kwaipilot.png'],
    [/z\.?ai|zhipu|glm|chatglm/, 'zai.png'],
    [/xiaomi|\bmi-?mo\b/, 'xiaomi.png'],
    [/minimax|abab/, 'minimax.png'],
    [/upstage|\bsolar\b/, 'upstage.png'],
    [/deepai/, 'deepai.svg'],
  ];

  function modelMonogram(model) {
    const source = String(model.name || model.owned_by || model.id || '?').trim();
    return (source.charAt(0) || '?').toUpperCase();
  }

  function firstIconMatch(text) {
    for (let i = 0; i < MODEL_ICON_RULES.length; i += 1) {
      if (MODEL_ICON_RULES[i][0].test(text)) return MODEL_ICON_RULES[i][1];
    }
    return null;
  }

  function modelIconFile(model) {
    const owner = String(model.owned_by || '').toLowerCase();
    const name = String(model.name || '').toLowerCase();
    const id = String(model.id || '').toLowerCase();
    // Amazon's Nova has its own mark, but the model is often filed under `amazon`.
    if (/\bnova\b/.test(name + ' ' + id)) return 'amazon-nova.png';
    // Prefer the vendor (`owned_by`) so a host like Together or Groq serving a
    // Llama model still gets its own logo, then fall back to the model name.
    // DeepAI reports itself as the owner of every model, so it never wins the
    // vendor pass; the DeepAI rule is last and only catches DeepAI's own models.
    const vendor = owner === 'deepai' ? '' : owner;
    return firstIconMatch(vendor) || firstIconMatch(owner + ' ' + name + ' ' + id);
  }

  function renderModelLogo(model) {
    const wrap = document.createElement('span');
    wrap.className = 'model-logo';
    wrap.setAttribute('aria-hidden', 'true');
    const file = modelIconFile(model);
    if (!file) {
      wrap.classList.add('model-logo-fallback');
      wrap.textContent = modelMonogram(model);
      return wrap;
    }
    wrap.classList.add('model-logo-img');
    const img = document.createElement('img');
    img.src = '/static/icons/' + file;
    img.alt = '';
    img.loading = 'lazy';
    img.addEventListener('error', () => {
      wrap.classList.remove('model-logo-img');
      wrap.classList.add('model-logo-fallback');
      wrap.textContent = modelMonogram(model);
    });
    wrap.appendChild(img);
    return wrap;
  }

  function renderModel(model, index) {
    const item = document.createElement('article');
    item.className = 'model';
    item.style.setProperty('--i', String(index));

    const head = document.createElement('button');
    head.type = 'button';
    head.className = 'model-head';
    head.setAttribute('aria-expanded', 'false');

    const name = document.createElement('span');
    name.className = 'model-name';
    name.textContent = model.name || model.id || 'model ' + (index + 1);

    const sub = document.createElement('span');
    sub.className = 'model-sub';
    sub.textContent = [model.owned_by, model.object].filter(Boolean).join(' · ');

    const chevron = document.createElement('span');
    chevron.className = 'model-chevron';
    chevron.setAttribute('aria-hidden', 'true');

    head.append(renderModelLogo(model), name, sub, chevron);

    const body = document.createElement('div');
    body.className = 'model-body';
    const inner = document.createElement('div');
    inner.className = 'model-body-inner';
    inner.appendChild(renderModelFields(model));
    body.appendChild(inner);

    head.addEventListener('click', () => {
      const open = item.classList.toggle('is-open');
      head.setAttribute('aria-expanded', String(open));
    });

    item.append(head, body);
    return item;
  }

  function catalogueModels(payload) {
    const list = Array.isArray(payload)
      ? payload
      : (payload && (payload.data || payload.models || payload.items || payload.results)) || [];
    return list.filter((m) => m && typeof m === 'object');
  }

  function renderModels(payload) {
    if (!modelsList) return 0;
    const models = catalogueModels(payload);
    modelsList.innerHTML = '';
    models.forEach((model, index) => modelsList.appendChild(renderModel(model, index)));
    if (!models.length) {
      const empty = document.createElement('p');
      empty.className = 'models-empty';
      empty.textContent = 'The endpoint answered, but no models were listed.';
      modelsList.appendChild(empty);
    }
    return models.length;
  }

  async function loadModels() {
    if (!fetchModelsBtn) return;
    fetchModelsBtn.hidden = true;
    showModelSkeleton(4);
    setModelsStatus('Fetching latest models…');
    try {
      const resp = await fetch('/v1/models?refresh=1', {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        const detail = (data && data.error && (data.error.message || data.error.code))
          || (data && (data.message || data.code))
          || ('HTTP ' + resp.status);
        throw new Error(detail);
      }
      const count = renderModels(data);
      setModelsStatus(count + (count === 1 ? ' model' : ' models') + ' fetched');
    } catch (err) {
      if (modelsList) modelsList.innerHTML = '';
      setModelsStatus('Could not load models: ' + (err && err.message ? err.message : 'request failed'), true);
      fetchModelsBtn.hidden = false;
    }
  }

  if (fetchModelsBtn) {
    fetchModelsBtn.addEventListener('click', loadModels);
  }

  // "Open models.json" expands the complete file inside the Pi harness card.
  // Every open re-fetches /v1/models, so the panel lists whatever the proxy
  // serves right now, and the JSON is colour-coded as it is written out.
  const openModelsJsonBtn = document.getElementById('open-models-json');
  const modelsJsonPanel = document.getElementById('models-json-panel');
  const modelsJsonCode = document.getElementById('models-json-code');
  const copyModelsJsonBtn = document.getElementById('copy-models-json');

  const JSON_TOKENS = /("(?:\\.|[^"\\])*")(\s*:)?|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|\b(true|false|null)\b|([{}\[\],:])/g;

  function paintJsonCode(text, isError) {
    if (!modelsJsonCode) return;
    modelsJsonCode.textContent = '';
    modelsJsonCode.classList.toggle('json-error', !!isError);
    if (typeof text !== 'string' || !text) return;
    const frag = document.createDocumentFragment();
    const pushText = (value) => {
      if (value) frag.appendChild(document.createTextNode(value));
    };
    const pushToken = (value, cls) => {
      const span = document.createElement('span');
      span.className = cls;
      span.textContent = value;
      frag.appendChild(span);
    };
    JSON_TOKENS.lastIndex = 0;
    let last = 0;
    let match = JSON_TOKENS.exec(text);
    while (match) {
      const raw = match[0];
      pushText(text.slice(last, match.index));
      const quoted = match[1];
      const colon = match[2];
      if (quoted) {
        // A quoted run followed by a colon is an object key; both get coloured.
        pushToken(quoted, colon ? 'tok-key' : 'tok-string');
        if (colon) {
          const punctuation = colon.trim();
          pushText(colon.slice(0, colon.length - punctuation.length));
          pushToken(punctuation, 'tok-punct');
        }
      } else if (match[3]) {
        pushToken(raw, 'tok-number');
      } else if (match[4]) {
        pushToken(raw, raw === 'null' ? 'tok-null' : 'tok-bool');
      } else {
        pushToken(raw, 'tok-punct');
      }
      last = match.index + raw.length;
      match = JSON_TOKENS.exec(text);
    }
    pushText(text.slice(last));
    modelsJsonCode.appendChild(frag);
  }

  function piModelEntry(model) {
    const entry = { id: String(model.id) };
    if (model.name && model.name !== model.id) entry.name = String(model.name);
    if (typeof model.reasoning === 'boolean') entry.reasoning = model.reasoning;
    if (Array.isArray(model.input) && model.input.length) entry.input = model.input.map(String);
    ['contextWindow', 'maxTokens'].forEach((key) => {
      const value = Number(model[key]);
      if (Number.isFinite(value) && value > 0) entry[key] = value;
    });
    return entry;
  }

  function modelsJsonDocument(baseUrl, models) {
    return JSON.stringify({
      providers: {
        deepai: {
          name: 'DeepAI',
          baseUrl: baseUrl,
          api: 'openai-completions',
          apiKey: 'deepai',
          models: models.map(piModelEntry),
        },
      },
    }, null, 2);
  }

  function setModelsJsonOpen(open) {
    if (!modelsJsonPanel || !openModelsJsonBtn) return;
    modelsJsonPanel.hidden = !open;
    openModelsJsonBtn.setAttribute('aria-expanded', String(open));
    openModelsJsonBtn.textContent = open ? 'Hide models.json' : 'Open models.json';
  }

  async function loadModelsJson() {
    const card = document.getElementById('pi-card');
    const baseUrl = card ? card.getAttribute('data-proxy-base') : '';
    if (!baseUrl || !modelsJsonPanel) return;
    paintJsonCode('Fetching latest models…');
    setModelsJsonOpen(true);
    try {
      const resp = await fetch('/v1/models?refresh=1', {
        credentials: 'same-origin',
        headers: { Accept: 'application/json' },
      });
      const data = await resp.json().catch(() => null);
      if (!resp.ok) {
        const detail = (data && data.error && (data.error.message || data.error.code))
          || (data && (data.message || data.code))
          || ('HTTP ' + resp.status);
        throw new Error(detail);
      }
      const models = catalogueModels(data);
      if (!models.length) throw new Error('the endpoint listed no models');
      paintJsonCode(modelsJsonDocument(baseUrl, models));
    } catch (err) {
      paintJsonCode('Could not build models.json: '
        + (err && err.message ? err.message : 'request failed'), true);
    }
  }

  if (openModelsJsonBtn && modelsJsonPanel) {
    openModelsJsonBtn.addEventListener('click', () => {
      if (!modelsJsonPanel.hidden) {
        setModelsJsonOpen(false);
        return;
      }
      loadModelsJson();
    });
  }

  if (copyModelsJsonBtn && modelsJsonCode) {
    copyModelsJsonBtn.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(modelsJsonCode.textContent || '');
        copyModelsJsonBtn.textContent = 'Copied';
      } catch (_) {
        copyModelsJsonBtn.textContent = 'Copy failed';
      }
      setTimeout(() => { copyModelsJsonBtn.textContent = 'Copy'; }, 1200);
    });
  }

});
