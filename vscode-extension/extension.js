const vscode = require('vscode');

const SECRET_KEY = 'llmMotherboard.apiKey';
const DEFAULT_MAX_INPUT_TOKENS = 128000;
const DEFAULT_MAX_OUTPUT_TOKENS = 8192;
const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]']);
// Remote containers resolve loopback to themselves; the motherboard is published on the Docker host.
const LOOPBACK_FALLBACK_HOSTS = ['host.docker.internal'];
const reachableOrigins = new Map();

class MotherboardProvider {
  constructor(context) {
    this.context = context;
    this.modelInformationSignature = undefined;
    this.modelInformationChanged = new vscode.EventEmitter();
    this.onDidChangeLanguageModelChatInformation = this.modelInformationChanged.event;
    this.refreshTimer = setInterval(() => {
      void this.refreshModelInformation();
    }, 30000);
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

    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10 * 60 * 1000);
    const cancellation = token.onCancellationRequested(() => controller.abort());
    try {
      const response = await motherboardFetch(`${endpoint}/chat/completions`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${apiKey}`,
          'Content-Type': 'application/json',
          Accept: 'text/event-stream',
          'X-Motherboard-Client': 'VS Code',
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
    return Math.ceil(characters / 4) + images * IMAGE_TOKEN_ESTIMATE;
  }

  dispose() {
    clearInterval(this.refreshTimer);
    this.modelInformationChanged.dispose();
  }
}

let activeProvider;

const MODEL_PROVIDER_PREFIXES = {
  'anthropic': 'claude',
  'google-antigravity-cli': 'agy',
  'github-copilot': 'copilot',
  'copilot': 'copilot',
};

function providerQualifiedModel(metadata) {
  const owner = typeof metadata.owned_by === 'string'
    ? metadata.owned_by.toLowerCase()
    : '';
  const prefix = MODEL_PROVIDER_PREFIXES[owner]
    ?? owner.replace(/[^a-z0-9._-]/g, '-');
  if (!prefix || metadata.id.includes('/')) return metadata.id;
  const modelName = prefix === 'claude' && metadata.id.startsWith('claude-')
    ? metadata.id.slice('claude-'.length)
    : metadata.id;
  return `${prefix}/${modelName}`;
}

function modelInformation(_connection, availableModels) {
  const directModels = availableModels.map((metadata) => ({
    id: `backend:${encodeURIComponent(metadata.id)}`,
    name: providerQualifiedModel(metadata),
    family: 'llm-motherboard',
    version: String(metadata.created ?? '1'),
    maxInputTokens: positiveNumber(metadata.context_length, DEFAULT_MAX_INPUT_TOKENS),
    maxOutputTokens: positiveNumber(metadata.max_output_tokens, DEFAULT_MAX_OUTPUT_TOKENS),
    detail: 'Gateway model',
    tooltip: `Routes through LLM Motherboard to ${metadata.owned_by ?? 'the configured provider'} using model ${metadata.id}.`,
    capabilities: {toolCalling: true, imageInput: true},
  }));
  return directModels.sort((left, right) => left.id.localeCompare(right.id));
}

function modelInformationSignature(information) {
  return JSON.stringify(information
    .map(({id, name}) => ({id, name}))
    .sort((left, right) => left.id.localeCompare(right.id)));
}

// Every request goes through the motherboard (its /v1 proxy), never straight to
// the gateway, so motherboard features such as shared skills always apply. This
// also migrates connections saved by older versions that pointed at the gateway.
function motherboardEndpoint(hub, fallback) {
  return hub ? `${hub}/v1` : normalizeEndpoint(fallback);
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

const IMAGE_MIME_TYPES = new Set(['image/png', 'image/jpeg', 'image/gif', 'image/webp']);
const IMAGE_TOKEN_ESTIMATE = 1000;

// VS Code delivers attached images as LanguageModelDataPart instances.
function imageDataUrl(part) {
  const DataPart = vscode.LanguageModelDataPart;
  if (!DataPart || !(part instanceof DataPart)) return undefined;
  const mimeType = String(part.mimeType || '').toLowerCase().split(';')[0].trim();
  if (!IMAGE_MIME_TYPES.has(mimeType) || !part.data) return undefined;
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
      signal: AbortSignal.timeout(15000),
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
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error(`Motherboard status update returned HTTP ${response.status}.`);
}

async function fetchModels(endpoint, apiKey, token) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 15000);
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
    signal: AbortSignal.timeout(10000),
  });
  if (!response.ok) throw new Error(`Could not load LLM Motherboard model catalog: HTTP ${response.status}.`);
  const catalog = await response.json();
  const models = new Map(gatewayModels.map((model) => [model.id, model]));
  for (const id of catalog.models ?? []) {
    if (typeof id === 'string' && !models.has(id)) models.set(id, {id});
  }
  return [...models.values()];
}

function isLoopback(url) {
  return LOOPBACK_HOSTS.has(url.hostname);
}

async function motherboardFetch(target, init = {}) {
  const url = new URL(target);
  const mapped = reachableOrigins.get(url.origin);
  if (mapped) return fetch(`${mapped}${url.pathname}${url.search}`, init);
  try {
    return await fetch(target, init);
  } catch (error) {
    if (!isLoopback(url) || init.signal?.aborted) throw error;
    for (const host of LOOPBACK_FALLBACK_HOSTS) {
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
  return url.pathname.replace(/\/+$/, '').endsWith('/v1')
    ? `${url.origin}${url.pathname.replace(/\/+$/, '')}`
    : `${url.origin}${url.pathname.replace(/\/+$/, '')}/v1`;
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

function activate(context) {
  void enableRemoteCopies(context);
  activeProvider = new MotherboardProvider(context);
  const provider = activeProvider;
  context.subscriptions.push(
    provider,
    vscode.lm.registerLanguageModelChatProvider('llm-motherboard', provider),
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