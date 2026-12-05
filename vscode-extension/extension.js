const vscode = require('vscode');

const SECRET_KEY = 'llmMotherboard.apiKey';
const SETTINGS_SECTION = 'llmMotherboard';
const reachableOrigins = new Map();

// Every tunable value lives in the llmMotherboard.* settings; their defaults are
// declared only in package.json. Read on each use, so changes apply live.
function settings() {
  const config = vscode.workspace.getConfiguration(SETTINGS_SECTION);
  return {
    refreshIntervalMs: config.get('refreshIntervalSeconds') * 1000,
    chatTimeoutMs: config.get('chatTimeoutSeconds') * 1000,
    requestTimeoutMs: config.get('requestTimeoutSeconds') * 1000,
    clientName: config.get('clientName'),
    apiPath: config.get('apiPath'),
    loopbackHosts: new Set(config.get('loopbackHosts')),
    loopbackFallbackHosts: config.get('loopbackFallbackHosts'),
    defaultMaxInputTokens: config.get('defaultMaxInputTokens'),
    defaultMaxOutputTokens: config.get('defaultMaxOutputTokens'),
    imageMimeTypes: new Set(config.get('imageMimeTypes')),
    imageTokenEstimate: config.get('imageTokenEstimate'),
    modelPrefixes: config.get('modelPrefixes'),
    toolsEnabled: config.get('tools.enabled'),
    toolsLabel: config.get('tools.label'),
    toolsPath: config.get('tools.path'),
  };
}

class MotherboardProvider {
  constructor(context) {
    this.context = context;
    this.modelInformationSignature = undefined;
    this.modelInformationChanged = new vscode.EventEmitter();
    this.onDidChangeLanguageModelChatInformation = this.modelInformationChanged.event;
    this.startRefreshTimer();
  }

  // Polls the model catalog and the hub's tool list; 0 seconds disables polling.
  startRefreshTimer() {
    clearInterval(this.refreshTimer);
    this.refreshTimer = undefined;
    const interval = settings().refreshIntervalMs;
    if (!interval) return;
    this.refreshTimer = setInterval(() => {
      void this.refreshModelInformation();
      void this.mcpProvider?.refresh();
    }, interval);
  }

  async provideLanguageModelChatInformation(options, token) {
    const apiKey = await this.context.secrets.get(SECRET_KEY);
    if (!apiKey) return [];
    const connection = await getCurrentConnection(this.context, apiKey);
    if (!connection?.address) return [];

    const endpoint = normalizeEndpoint(connection.address);
    const availableModels = await fetchAvailableModels(endpoint, connection.hub, apiKey, token);
    const information = modelInformation(connection, availableModels);
    this.modelInformationSignature = modelInformationSignature(information);
    return information;
  }

  async refreshModelInformation() {
    const apiKey = await this.context.secrets.get(SECRET_KEY);
    if (!apiKey) return;
    const connection = await getCurrentConnection(this.context, apiKey);
    if (!connection?.address) return;
    const availableModels = await fetchAvailableModels(
      normalizeEndpoint(connection.address), connection.hub, apiKey,
    );
    const information = modelInformation(connection, availableModels);
    const signature = modelInformationSignature(information);
    if (signature !== this.modelInformationSignature) {
      this.modelInformationChanged.fire();
    }
    this.modelInformationSignature = signature;
  }

  async provideLanguageModelChatResponse(model, messages, options, progress, token) {
    const apiKey = await this.context.secrets.get(SECRET_KEY);
    const connection = apiKey
      ? await getCurrentConnection(this.context, apiKey)
      : undefined;
    if (!connection?.address || !apiKey) {
      throw new Error('Connect this provider from the LLM Motherboard Integrations page.');
    }
    const backendModel = decodeURIComponent(model.id.slice('backend:'.length));
    const endpoint = normalizeEndpoint(connection.address);

    const payload = {
      model: backendModel,
      messages: convertMessages(messages),
      stream: true,
    };
    if (options.tools?.length) {
      payload.tools = options.tools.map((tool) => ({
        type: 'function',
        function: {
          name: tool.name,
          description: tool.description,
          parameters: tool.inputSchema ?? {type: 'object'},
        },
      }));
      payload.tool_choice = options.toolMode === vscode.LanguageModelChatToolMode.Required
        ? 'required'
        : 'auto';
    }

    const {chatTimeoutMs, clientName} = settings();
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), chatTimeoutMs);
    const cancellation = token.onCancellationRequested(() => controller.abort());
    try {
      const response = await motherboardFetch(`${endpoint}/chat/completions`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${apiKey}`,
          'Content-Type': 'application/json',
          Accept: 'text/event-stream',
          'X-Motherboard-Client': clientName,
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
      if (!response.ok) {
        const detail = await response.text();
        throw new Error(`Motherboard returned HTTP ${response.status}${detail ? `: ${detail}` : ''}`);
      }
      if (!response.body) throw new Error('Motherboard returned an empty streaming response.');

      await readEventStream(response.body, (event) => {
        if (event?.error) throw new Error(event.error.message ?? 'Motherboard returned a streaming error.');
        const choice = event?.choices?.[0];
        const delta = choice?.delta;
        if (typeof delta?.content === 'string' && delta.content) {
          progress.report(new vscode.LanguageModelTextPart(delta.content));
        }
      }, (toolCalls) => emitToolCalls(toolCalls, progress));
    } catch (error) {
      if (token.isCancellationRequested) throw new vscode.CancellationError();
      throw error;
    } finally {
      clearTimeout(timeout);
      cancellation.dispose();
    }
  }

  async provideTokenCount(_model, text) {
    if (typeof text === 'string') return Math.ceil(text.length / 4);
    let characters = 0;
    let images = 0;
    const count = (part) => {
      const file = imageDataUrl(part) ? undefined : fileContentPart(part);
      if (imageDataUrl(part)) {
        images += 1;
      } else if (file?.type === 'text') {
        characters += file.text.length;
      } else if (file) {
        // Rough PDF estimate from size; base64 text itself is not what is billed.
        characters += Math.min(part.data.length, 400000);
      } else if (part instanceof vscode.LanguageModelTextPart) {
        characters += part.value.length;
      } else if (part instanceof vscode.LanguageModelToolResultPart) {
        part.content.forEach(count);
      } else if (!(vscode.LanguageModelDataPart && part instanceof vscode.LanguageModelDataPart)) {
        characters += JSON.stringify(part)?.length ?? 0;
      }
    };
    (text?.content ?? []).forEach(count);
    // Image bytes are not text; providers bill roughly a fixed amount per image.
    return Math.ceil(characters / 4) + images * settings().imageTokenEstimate;
  }

  dispose() {
    clearInterval(this.refreshTimer);
    this.modelInformationChanged.dispose();
  }
}

let activeProvider;

function providerQualifiedModel(metadata, prefixes) {
  const owner = typeof metadata.owned_by === 'string'
    ? metadata.owned_by.toLowerCase()
    : '';
  const prefix = prefixes[owner] ?? owner.replace(/[^a-z0-9._-]/g, '-');
  if (!prefix || metadata.id.includes('/')) return metadata.id;
  // Avoid repeating the prefix, e.g. claude/claude-sonnet → claude/sonnet.
  const modelName = metadata.id.startsWith(`${prefix}-`)
    ? metadata.id.slice(prefix.length + 1)
    : metadata.id;
  return `${prefix}/${modelName}`;
}

function modelInformation(_connection, availableModels) {
  const {modelPrefixes, defaultMaxInputTokens, defaultMaxOutputTokens} = settings();
  const directModels = availableModels.map((metadata) => ({
    id: `backend:${encodeURIComponent(metadata.id)}`,
    name: providerQualifiedModel(metadata, modelPrefixes),
    family: 'llm-motherboard',
    version: String(metadata.created ?? '1'),
    maxInputTokens: positiveNumber(metadata.context_length, defaultMaxInputTokens),
    maxOutputTokens: positiveNumber(metadata.max_output_tokens, defaultMaxOutputTokens),
    detail: 'Gateway model',
    tooltip: `Routes through LLM Motherboard to ${metadata.owned_by ?? 'the configured provider'} using model ${metadata.id}.`,
    capabilities: {toolCalling: true, imageInput: true},
  }));
  return directModels.sort((left, right) => left.id.localeCompare(right.id));
}

function modelInformationSignature(information) {
  return JSON.stringify(information
    .map(({id, name, maxInputTokens, maxOutputTokens}) => ({id, name, maxInputTokens, maxOutputTokens}))
    .sort((left, right) => left.id.localeCompare(right.id)));
}

// Every request goes through the motherboard (its API proxy), never straight to
// the gateway, so motherboard features such as shared skills always apply. This
// also migrates connections saved by older versions that pointed at the gateway.
function motherboardEndpoint(hub, fallback) {
  return hub ? `${hub}${settings().apiPath}` : normalizeEndpoint(fallback);
}

async function getCurrentConnection(context, apiKey) {
  const saved = context.globalState.get('llmMotherboard.connection');
  if (!saved?.address && !saved?.hub) return saved;
  return {...saved, address: motherboardEndpoint(saved.hub, saved.address)};
}

function emitToolCalls(toolCalls, progress) {
  for (const call of toolCalls.values()) {
    let input;
    try {
      input = call.arguments ? JSON.parse(call.arguments) : {};
    } catch {
      throw new Error(`Gateway returned invalid arguments for tool ${call.name}.`);
    }
    progress.report(new vscode.LanguageModelToolCallPart(call.id, call.name, input));
  }
}

async function readEventStream(body, onEvent, onComplete) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  const toolCalls = new Map();

  const processLine = (line) => {
    if (!line.startsWith('data:')) return false;
    const data = line.slice(5).trim();
    if (!data) return false;
    if (data !== '[DONE]') {
      const chunk = JSON.parse(data);
      for (const toolCall of chunk.choices?.[0]?.delta?.tool_calls ?? []) {
        const index = toolCall.index ?? 0;
        let call = toolCalls.get(index);
        if (!call) {
          call = {id: '', name: '', arguments: ''};
          toolCalls.set(index, call);
        }
        if (toolCall.id) call.id = toolCall.id;
        if (toolCall.function?.name) call.name += toolCall.function.name;
        if (toolCall.function?.arguments) call.arguments += toolCall.function.arguments;
      }
      onEvent(chunk);
    } else {
      onEvent(undefined);
    }
    return data === '[DONE]';
  };

  try {
    while (true) {
      const {done, value} = await reader.read();
      buffer += decoder.decode(value, {stream: !done});
      let newline;
      while ((newline = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, newline).replace(/\r$/, '');
        buffer = buffer.slice(newline + 1);
        if (processLine(line)) {
          onComplete(toolCalls);
          return;
        }
      }
      if (done) break;
    }
    if (buffer.trim()) processLine(buffer.trim());
    onComplete(toolCalls);
  } finally {
    reader.releaseLock();
  }
}


// VS Code delivers attached images as LanguageModelDataPart instances.
function imageDataUrl(part) {
  const DataPart = vscode.LanguageModelDataPart;
  if (!DataPart || !(part instanceof DataPart)) return undefined;
  const mimeType = String(part.mimeType || '').toLowerCase().split(';')[0].trim();
  if (!settings().imageMimeTypes.has(mimeType) || !part.data) return undefined;
  return `data:${mimeType};base64,${Buffer.from(part.data).toString('base64')}`;
}

// Non-image data parts: PDFs become OpenAI file parts and text-like data is
// inlined. Other binary types (and VS Code's internal JSON markers such as
// cache-control hints) are skipped.
function fileContentPart(part) {
  const DataPart = vscode.LanguageModelDataPart;
  if (!DataPart || !(part instanceof DataPart) || !part.data) return undefined;
  const mimeType = String(part.mimeType || '').toLowerCase().split(';')[0].trim();
  const bytes = Buffer.from(part.data);
  if (mimeType === 'application/pdf') {
    return {type: 'file', file: {filename: 'attachment.pdf', file_data: `data:application/pdf;base64,${bytes.toString('base64')}`}};
  }
  if (mimeType.startsWith('text/') || mimeType === 'application/xml' || mimeType === 'application/yaml') {
    return {type: 'text', text: bytes.toString('utf8')};
  }
  return undefined;
}

function convertMessages(messages) {
  const converted = [];
  for (const message of messages) {
    const role = message.role === vscode.LanguageModelChatMessageRole.User ? 'user' : 'assistant';
    const text = [];
    const images = [];
    const files = [];
    const toolCalls = [];
    const toolResults = [];
    const toolImages = [];
    for (const part of message.content) {
      const image = imageDataUrl(part);
      const file = image ? undefined : fileContentPart(part);
      if (image) {
        images.push(image);
      } else if (file?.type === 'text') {
        text.push(file.text);
      } else if (file) {
        files.push(file);
      } else if (part instanceof vscode.LanguageModelTextPart) {
        text.push(part.value);
      } else if (part instanceof vscode.LanguageModelToolCallPart) {
        toolCalls.push({
          id: part.callId,
          type: 'function',
          function: {name: part.name, arguments: JSON.stringify(part.input)},
        });
      } else if (part instanceof vscode.LanguageModelToolResultPart) {
        const resultText = [];
        for (const item of part.content) {
          const resultImage = imageDataUrl(item);
          if (resultImage) {
            toolImages.push(resultImage);
            resultText.push('[image attached below]');
          } else if (item instanceof vscode.LanguageModelTextPart) {
            resultText.push(item.value);
          } else if (!(vscode.LanguageModelDataPart && item instanceof vscode.LanguageModelDataPart)) {
            resultText.push(String(item));
          }
        }
        toolResults.push({
          role: 'tool',
          tool_call_id: part.callId,
          content: resultText.join(''),
        });
      }
    }
    // Images and files go in OpenAI content parts; only user messages may carry them.
    if (role === 'user' && (images.length || files.length)) {
      converted.push({
        role,
        content: [
          ...(text.length ? [{type: 'text', text: text.join('')}] : []),
          ...images.map((url) => ({type: 'image_url', image_url: {url}})),
          ...files,
        ],
      });
    } else if (text.length || toolCalls.length) {
      converted.push({
        role,
        content: text.join('') || null,
        ...(toolCalls.length ? {tool_calls: toolCalls} : {}),
      });
    }
    converted.push(...toolResults);
    // Tool messages are text-only, so images returned by tools follow as a user turn.
    if (toolImages.length) {
      converted.push({
        role: 'user',
        content: [
          {type: 'text', text: 'Images returned by the tool calls above:'},
          ...toolImages.map((url) => ({type: 'image_url', image_url: {url}})),
        ],
      });
    }
  }
  return converted;
}

async function receiveProviderPair(context, provider, uri) {
  let hub;
  let code;
  let apiKey;
  let configured = false;
  try {
    if (uri.authority !== 'llm-motherboard.llm-motherboard-vscode-provider' || uri.path !== '/connect') return;
    const parameters = new URLSearchParams(uri.query);
    hub = normalizeHub(parameters.get('hub'));
    code = parameters.get('code');
    if (!code || !/^[A-Za-z0-9_-]{32,64}$/.test(code)) throw new Error('Invalid pairing code. Start the connection again from the motherboard web app.');
    const choice = await vscode.window.showInformationMessage(
      `Allow ${hub} to configure the LLM Motherboard provider?`,
      {modal: true},
      'Connect',
    );
    if (choice !== 'Connect') return;

    const response = await motherboardFetch(`${hub}/setup/pair/redeem`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({code}),
      signal: AbortSignal.timeout(settings().requestTimeoutMs),
    });
    if (!response.ok) throw new Error(response.status === 410
      ? 'This connection request expired or was already used. Start again from the motherboard web app.'
      : `Motherboard pairing returned HTTP ${response.status}.`);
    const pair = await response.json();
    if (typeof pair.api_key !== 'string' || typeof pair.address !== 'string') {
      throw new Error('Motherboard returned an invalid provider configuration.');
    }
    apiKey = pair.api_key;
    const endpoint = motherboardEndpoint(hub, pair.address);
    await fetchAvailableModels(endpoint, hub, pair.api_key);

    await context.globalState.update('llmMotherboard.connection', {
      address: endpoint,
      hub,
    });
    await context.secrets.store(SECRET_KEY, pair.api_key);
    configured = true;
    provider.modelInformationChanged.fire();
    if (provider.mcpProvider) {
      provider.mcpProvider.version = undefined;
      provider.mcpProvider.changed.fire();
    }
    try {
      await reportPairStatus(hub, apiKey, code, 'connected');
    } catch {
      void vscode.window.showWarningMessage('Provider configured, but the motherboard page did not receive confirmation. Refresh Integrations to check again.');
    }
    void vscode.window.showInformationMessage('Connected live LLM Motherboard models.');
  } catch (error) {
    if (hub && code && apiKey && !configured) {
      try {
        await reportPairStatus(hub, apiKey, code, 'failed');
      } catch {
        // Keep the original setup error visible if the hub is unreachable.
      }
    }
    void vscode.window.showErrorMessage(`Could not connect VS Code: ${error.message}`);
  }
}

async function reportPairStatus(hub, apiKey, code, status) {
  const response = await motherboardFetch(`${hub}/setup/pair/status`, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${apiKey}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({code, status}),
    signal: AbortSignal.timeout(settings().requestTimeoutMs),
  });
  if (!response.ok) throw new Error(`Motherboard status update returned HTTP ${response.status}.`);
}

async function fetchModels(endpoint, apiKey, token) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), settings().requestTimeoutMs);
  const cancellation = token?.onCancellationRequested(() => controller.abort());
  try {
    const response = await motherboardFetch(`${endpoint}/models`, {
      headers: {Authorization: `Bearer ${apiKey}`},
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(`Motherboard returned HTTP ${response.status}.`);
    const body = await response.json();
    if (!Array.isArray(body.data)) throw new Error('Motherboard returned an invalid model catalog.');
    return [...new Map(body.data
      .filter((model) => model && typeof model.id === 'string')
      .map((model) => [model.id, model])).values()];
  } finally {
    clearTimeout(timeout);
    cancellation?.dispose();
  }
}

async function fetchAvailableModels(endpoint, hub, apiKey, token) {
  const gatewayModels = await fetchModels(endpoint, apiKey, token);
  if (!hub) return gatewayModels;
  const response = await motherboardFetch(`${hub}/setup`, {
    headers: {Authorization: `Bearer ${apiKey}`},
    cache: 'no-store',
    signal: AbortSignal.timeout(settings().requestTimeoutMs),
  });
  if (!response.ok) throw new Error(`Could not load LLM Motherboard model catalog: HTTP ${response.status}.`);
  const catalog = await response.json();
  const models = new Map(gatewayModels.map((model) => [model.id, model]));
  for (const id of catalog.models ?? []) {
    if (typeof id === 'string' && !models.has(id)) models.set(id, {id});
  }
  return [...models.values()];
}

function isLoopback(url, loopbackHosts) {
  return loopbackHosts.has(url.hostname);
}

async function motherboardFetch(target, init = {}) {
  const url = new URL(target);
  const mapped = reachableOrigins.get(url.origin);
  if (mapped) return fetch(`${mapped}${url.pathname}${url.search}`, init);
  try {
    return await fetch(target, init);
  } catch (error) {
    // Remote containers resolve loopback to themselves; the motherboard is
    // usually published on the Docker host, so try the configured fallbacks.
    const {loopbackHosts, loopbackFallbackHosts} = settings();
    if (!isLoopback(url, loopbackHosts) || init.signal?.aborted) throw error;
    for (const host of loopbackFallbackHosts) {
      const candidate = new URL(url.origin);
      candidate.hostname = host;
      let response;
      try {
        response = await fetch(`${candidate.origin}${url.pathname}${url.search}`, init);
      } catch {
        if (init.signal?.aborted) throw error;
        continue;
      }
      reachableOrigins.set(url.origin, candidate.origin);
      return response;
    }
    throw error;
  }
}

function normalizeEndpoint(value) {
  const trimmed = value.trim().replace(/\/+$/, '');
  if (!trimmed) return '';
  const url = new URL(trimmed);
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error('Use an HTTP(S) URL without embedded credentials, query, or fragment.');
  }
  const {apiPath} = settings();
  const pathname = url.pathname.replace(/\/+$/, '');
  return pathname.endsWith(apiPath)
    ? `${url.origin}${pathname}`
    : `${url.origin}${pathname}${apiPath}`;
}

function normalizeHub(value) {
  if (typeof value !== 'string') throw new Error('Missing motherboard URL in the connection request.');
  const url = new URL(value);
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
    throw new Error('Invalid motherboard URL in the connection request.');
  }
  return url.origin;
}

function positiveNumber(value, fallback) {
  return Number.isSafeInteger(value) && value > 0 ? value : fallback;
}

const EXTENSION_ID = 'llm-motherboard.llm-motherboard-vscode-provider';
const REMOTE_DEFAULTS_SETTING = 'defaultExtensionsIfInstalledLocally';

// Copilot Chat only uses models registered in its own extension host, so a remote
// window needs this provider in the remote. VS Code copies listed local extensions there.
async function enableRemoteCopies(context) {
  if (context.extension.extensionKind !== vscode.ExtensionKind.UI) return;
  const configuration = vscode.workspace.getConfiguration('remote');
  const current = configuration.inspect(REMOTE_DEFAULTS_SETTING)?.globalValue;
  const listed = Array.isArray(current)
    && current.some((id) => typeof id === 'string' && id.toLowerCase() === EXTENSION_ID);
  if (!listed) {
    try {
      await configuration.update(
        REMOTE_DEFAULTS_SETTING,
        [...(Array.isArray(current) ? current : []), EXTENSION_ID],
        vscode.ConfigurationTarget.Global,
      );
    } catch {
      return;
    }
  }
  if (!vscode.env.remoteName) return;
  const choice = await vscode.window.showInformationMessage(
    'LLM Motherboard is installed in this remote on the next window load. Reload to use it in Chat.',
    'Reload Window',
  );
  if (choice === 'Reload Window') await vscode.commands.executeCommand('workbench.action.reloadWindow');
}

// The hub's MCP server offers the same tools (components, integrations, board)
// that dashboard chats and agents get, so VS Code chats behave the same way.
// The extension knows nothing about individual tools: the hub defines them, and
// the server definition's version tracks the hub's live tool list, so VS Code
// reloads the tools whenever the hub changes them. New hub tools therefore never
// need an extension update.
class MotherboardMcpProvider {
  constructor(context) {
    this.context = context;
    this.version = undefined;
    this.changed = new vscode.EventEmitter();
    this.onDidChangeMcpServerDefinitions = this.changed.event;
  }

  async provideMcpServerDefinitions() {
    const connection = this.context.globalState.get('llmMotherboard.connection');
    const {toolsEnabled, toolsLabel, toolsPath} = settings();
    if (!toolsEnabled || !connection?.hub || !(await this.context.secrets.get(SECRET_KEY))) return [];
    if (this.version === undefined) this.version = await this.fetchVersion();
    return [new vscode.McpHttpServerDefinition(
      toolsLabel, vscode.Uri.parse(`${connection.hub}${toolsPath}`), {}, this.version,
    )];
  }

  // Called on the refresh timer and on settings changes: reload when the hub's
  // tool list (or a setting that shapes the server) changes.
  async refresh(force = false) {
    const version = await this.fetchVersion();
    if (!force && version === this.version) return;
    this.version = version;
    this.changed.fire();
  }

  // Hash of the hub's live tool list; undefined when tools are off or unpaired.
  async fetchVersion() {
    const connection = this.context.globalState.get('llmMotherboard.connection');
    const apiKey = await this.context.secrets.get(SECRET_KEY);
    const {toolsEnabled, toolsLabel, toolsPath, clientName, requestTimeoutMs} = settings();
    if (!toolsEnabled || !connection?.hub || !apiKey) return undefined;
    const response = await motherboardFetch(`${connection.hub}${toolsPath}`, {
      method: 'POST',
      headers: {Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json'},
      body: JSON.stringify({jsonrpc: '2.0', id: 1, method: 'tools/list'}),
      signal: AbortSignal.timeout(requestTimeoutMs),
    });
    if (!response.ok) throw new Error(`Motherboard tool list returned HTTP ${response.status}.`);
    const {tools} = (await response.json()).result;
    const canonical = JSON.stringify({
      settings: {toolsLabel, toolsPath, clientName},
      tools: tools
        .map(({name, description, inputSchema}) => ({name, description, inputSchema}))
        .sort((left, right) => left.name.localeCompare(right.name)),
    });
    return require('crypto').createHash('sha256').update(canonical).digest('hex').slice(0, 16);
  }

  async resolveMcpServerDefinition(server) {
    const apiKey = await this.context.secrets.get(SECRET_KEY);
    if (!apiKey) return undefined;
    const {clientName, requestTimeoutMs} = settings();
    // Probe once so loopback hubs resolve to an address this host can reach.
    const target = server.uri.toString();
    await motherboardFetch(target, {
      method: 'POST',
      headers: {Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json'},
      body: JSON.stringify({jsonrpc: '2.0', id: 0, method: 'ping'}),
      signal: AbortSignal.timeout(requestTimeoutMs),
    });
    const url = new URL(target);
    const origin = reachableOrigins.get(url.origin) ?? url.origin;
    server.uri = vscode.Uri.parse(`${origin}${url.pathname}`);
    server.headers = {Authorization: `Bearer ${apiKey}`, 'X-Motherboard-Client': clientName};
    return server;
  }

  dispose() {
    this.changed.dispose();
  }
}

function activate(context) {
  void enableRemoteCopies(context);
  activeProvider = new MotherboardProvider(context);
  const provider = activeProvider;
  const mcpProvider = new MotherboardMcpProvider(context);
  provider.mcpProvider = mcpProvider;
  context.subscriptions.push(
    provider,
    mcpProvider,
    vscode.lm.registerMcpServerDefinitionProvider('llm-motherboard.tools', mcpProvider),
    vscode.lm.registerLanguageModelChatProvider('llm-motherboard', provider),
    vscode.workspace.onDidChangeConfiguration((event) => {
      if (!event.affectsConfiguration(SETTINGS_SECTION)) return;
      if (event.affectsConfiguration(`${SETTINGS_SECTION}.refreshIntervalSeconds`)) provider.startRefreshTimer();
      // Loopback mappings depend on the fallback settings; rediscover them.
      reachableOrigins.clear();
      provider.modelInformationChanged.fire();
      void mcpProvider.refresh(true);
    }),
    vscode.window.registerUriHandler({handleUri: (uri) => receiveProviderPair(context, provider, uri)}),
    vscode.commands.registerCommand('llm-motherboard.configure', async () => {
      const connection = context.globalState.get('llmMotherboard.connection');
      if (!connection?.hub) {
        void vscode.window.showInformationMessage('Connect the provider from the motherboard web app Integrations page.');
        return;
      }
      await vscode.env.openExternal(vscode.Uri.parse(`${connection.hub}/#/integrations`));
    }),
  );
}

function deactivate() {
  activeProvider = undefined;
}

module.exports = {activate, deactivate};