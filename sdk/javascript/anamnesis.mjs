/**
 * Минималистичный JavaScript SDK для HTTP API Anamnesis (contextd).
 *
 * ESM, без зависимостей, Node 18+ (глобальный fetch) или любой совместимый
 * fetchImpl. Все методы асинхронные и возвращают разобранный JSON (пустой
 * ответ — `{}`).
 *
 * @example
 * import { AnamnesisClient, AnamnesisError } from "./anamnesis.mjs";
 *
 * const client = new AnamnesisClient({
 *   baseUrl: "http://127.0.0.1:8090",
 *   token: process.env.CONTEXTD_TOKEN,
 * });
 * await client.remember("PF450 тянет одну карту ~180 Вт", {
 *   topic: "infra/power", kind: "constraint",
 * });
 * console.log(await client.context(800));
 *
 * Аутентификация: `X-Context-Token: <token>` и `Authorization: Bearer <token>`
 * (отправляются только при непустом токене). Токен хранится в приватных
 * полях, не попадает в `String(client)`, `JSON.stringify(client)` и ошибки.
 * `Content-Type: application/json` ставится только у запросов с телом.
 *
 * Ошибки HTTP: `AnamnesisError` с `status` (число), `detail` (сообщение
 * сервера, например FastAPI `detail`), `payload` (разобранное тело) и
 * `message` вида `"HTTP 404: no such fact"`. Сетевые ошибки и таймаут:
 * `status === null`, `message` начинается с `"network error:"` /
 * `"request failed:"` или содержит `"timed out"`.
 *
 * Имена методов — camelCase; для совместимости с Python добавлены
 * snake_case-алиасы (`graph_search`, `code_index`, `remember_bulk`, ...).
 */

export const DEFAULT_TIMEOUT_MS = 30000;

const STATUS_TEXT = {
  400: "Bad Request",
  401: "Unauthorized",
  403: "Forbidden",
  404: "Not Found",
  405: "Method Not Allowed",
  408: "Request Timeout",
  409: "Conflict",
  413: "Payload Too Large",
  422: "Unprocessable Entity",
  429: "Too Many Requests",
  500: "Internal Server Error",
  502: "Bad Gateway",
  503: "Service Unavailable",
  504: "Gateway Timeout",
};

/**
 * Ошибка запроса к Anamnesis.
 *
 * @property {number | null} status HTTP-статус или null для сети/таймаута.
 * @property {string} detail Сообщение сервера без префикса `HTTP N:`.
 * @property {string} message Полный текст (`"HTTP N: detail"` или detail).
 * @property {any} payload Разобранное тело ответа или строка (до 4000 симв.),
 *   либо null. Токен вычищен.
 */
export class AnamnesisError extends Error {
  constructor(status, detail, payload = null) {
    const normalizedStatus = status === undefined ? null : status;
    const rawDetail = detail === undefined || detail === null ? "" : String(detail);
    const text = normalizedStatus === null
      ? rawDetail
      : `HTTP ${normalizedStatus}: ${rawDetail}`;
    super(text);
    this.name = "AnamnesisError";
    this.status = normalizedStatus;
    this.detail = rawDetail;
    this.payload = payload;
  }
}

function encodeScalar(value) {
  if (value === true) return "true";
  if (value === false) return "false";
  return String(value);
}

/** Собрать query string: null/undefined пропускаются, bool -> true/false. */
function encodeQuery(params) {
  if (!params || typeof params !== "object") return "";
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined) continue;
    if (Array.isArray(value)) {
      for (const item of value) {
        if (item === null || item === undefined) continue;
        search.append(key, encodeScalar(item));
      }
    } else {
      search.append(key, encodeScalar(value));
    }
  }
  return search.toString();
}

function parseJsonMaybe(text) {
  const trimmed = String(text ?? "").trim();
  if (!trimmed) return { ok: true, value: null };
  try {
    return { ok: true, value: JSON.parse(trimmed) };
  } catch {
    return { ok: false, value: undefined };
  }
}

function shorten(text, limit = 500) {
  const value = String(text).trim();
  if (value.length <= limit) return value;
  return value.slice(0, Math.max(0, limit - 1)).trimEnd() + "…";
}

function extractErrorMessage(status, payload, rawText, statusText) {
  let detail;
  if (payload && typeof payload === "object" && !Array.isArray(payload)) {
    for (const key of ["detail", "error", "message"]) {
      if (payload[key] !== null && payload[key] !== undefined) {
        detail = payload[key];
        break;
      }
    }
  }
  if (detail !== undefined) {
    let message;
    if (typeof detail === "string") {
      message = detail.trim();
    } else {
      try {
        message = JSON.stringify(detail);
      } catch {
        message = String(detail);
      }
      message = String(message ?? "").trim();
    }
    if (message) return shorten(message, 1000);
  }
  const text = String(rawText ?? "").trim();
  if (text) return shorten(text, 500);
  return statusText || STATUS_TEXT[status] || "request failed";
}

/** Рекурсивно заменить секрет на `***` в строках, ключах, массивах и объектах. */
function scrub(value, secret) {
  if (!secret) return value;
  if (typeof value === "string") return value.split(secret).join("***");
  if (Array.isArray(value)) return value.map((item) => scrub(item, secret));
  if (value && typeof value === "object") {
    const out = {};
    for (const [key, item] of Object.entries(value)) {
      out[scrub(key, secret)] = scrub(item, secret);
    }
    return out;
  }
  return value;
}

/**
 * Клиент HTTP API Anamnesis.
 *
 * Конструктор:
 *   new AnamnesisClient({ baseUrl, token = "", timeoutMs = 30000,
 *                         fetchImpl = globalThis.fetch })
 *   new AnamnesisClient(baseUrl, token = "", { timeoutMs, fetchImpl } = {})
 */
export class AnamnesisClient {
  #baseUrl;
  #token;
  #timeoutMs;
  #fetchImpl;

  constructor(baseUrlOrOptions, token = "", options = {}) {
    let config;
    if (typeof baseUrlOrOptions === "string") {
      let tokenValue = token;
      let opts = options && typeof options === "object" ? options : {};
      if (tokenValue && typeof tokenValue === "object") {
        // Допускаем и форму (baseUrl, { token, timeoutMs, fetchImpl }).
        opts = { ...tokenValue, ...opts };
        tokenValue = opts.token;
      }
      config = {
        ...opts,
        baseUrl: baseUrlOrOptions,
        token: tokenValue === null || tokenValue === undefined ? "" : tokenValue,
      };
    } else if (baseUrlOrOptions && typeof baseUrlOrOptions === "object") {
      config = { ...baseUrlOrOptions };
    } else {
      throw new TypeError("AnamnesisClient: baseUrl is required");
    }
    const {
      baseUrl,
      token: configToken = "",
      timeoutMs: rawTimeoutMs = DEFAULT_TIMEOUT_MS,
      fetchImpl = globalThis.fetch,
    } = config;
    if (typeof baseUrl !== "string" || baseUrl.trim() === "") {
      throw new TypeError("AnamnesisClient: baseUrl must be a non-empty string");
    }
    if (typeof fetchImpl !== "function") {
      throw new TypeError("AnamnesisClient: fetchImpl must be a function (Node 18+ fetch or a mock)");
    }
    const timeoutMs = rawTimeoutMs === null || rawTimeoutMs === undefined
      ? DEFAULT_TIMEOUT_MS
      : rawTimeoutMs;
    if (typeof timeoutMs !== "number" || !Number.isFinite(timeoutMs) || timeoutMs < 0) {
      throw new TypeError("AnamnesisClient: timeoutMs must be a non-negative number");
    }
    this.#baseUrl = baseUrl.trim().replace(/\/+$/, "");
    this.#token = configToken === null || configToken === undefined ? "" : String(configToken);
    this.#timeoutMs = timeoutMs;
    this.#fetchImpl = fetchImpl;
  }

  get baseUrl() {
    return this.#baseUrl;
  }

  get timeoutMs() {
    return this.#timeoutMs;
  }

  /** Строковое представление без токена. */
  toString() {
    return `AnamnesisClient(baseUrl=${JSON.stringify(this.#baseUrl)}, token=${this.#token ? "***" : "''"}, timeoutMs=${this.#timeoutMs})`;
  }

  /** Для JSON.stringify(client) — только безопасные поля. */
  toJSON() {
    return { baseUrl: this.#baseUrl, timeoutMs: this.#timeoutMs };
  }

  // --- служебное ---------------------------------------------------------

  #scrub(value) {
    return scrub(value, this.#token);
  }

  #headers(hasBody) {
    const headers = { Accept: "application/json" };
    if (this.#token) {
      headers.Authorization = `Bearer ${this.#token}`;
      headers["X-Context-Token"] = this.#token;
    }
    if (hasBody) headers["Content-Type"] = "application/json";
    return headers;
  }

  #buildUrl(path, params) {
    const query = encodeQuery(params);
    if (!query) return this.#baseUrl + path;
    return this.#baseUrl + path + (path.includes("?") ? "&" : "?") + query;
  }

  #networkError(error) {
    if (error instanceof AnamnesisError) return error;
    const name = error && error.name ? String(error.name) : typeof error;
    const text = error && error.message !== undefined && error.message !== null
      ? String(error.message).trim()
      : String(error ?? "").trim();
    const networkLike = error instanceof TypeError || name === "TypeError"
      || name === "AbortError" || name === "TimeoutError"
      || /fetch failed|network|ECONN|ENOTFOUND|ETIMEDOUT|EAI_AGAIN|socket/i.test(text);
    let message = `${networkLike ? "network error" : "request failed"}: ${name}`;
    if (text) message += `: ${text}`;
    return new AnamnesisError(null, this.#scrub(message));
  }

  async #request(method, path, { params = null, body } = {}) {
    const url = this.#buildUrl(path, params);
    const hasBody = body !== undefined && body !== null;
    const headers = this.#headers(hasBody);
    let payloadText;
    if (hasBody) {
      try {
        payloadText = JSON.stringify(body);
      } catch (error) {
        throw new AnamnesisError(
          null,
          this.#scrub(`cannot encode request body as JSON: ${error && error.message ? error.message : error}`),
        );
      }
      if (payloadText === undefined) {
        throw new AnamnesisError(null, "cannot encode request body as JSON: unsupported value");
      }
    }

    const timeoutMessage = `request timed out after ${this.#timeoutMs}ms`;
    const controller = new AbortController();
    let timer = null;
    let timedOut = false;
    let response;
    let rawText = "";

    // Операцию и таймаут гоняем через Promise.race: таймаут сработает, даже
    // если fetchImpl игнорирует AbortSignal (например, простой mock).
    const operation = (async () => {
      const result = await this.#fetchImpl(url, {
        method,
        headers,
        body: payloadText,
        signal: controller.signal,
      });
      let text;
      if (result && typeof result.text === "function") {
        text = await result.text();
      } else if (result && typeof result.json === "function") {
        text = JSON.stringify(await result.json());
      } else if (result === null || result === undefined) {
        throw new TypeError("fetch returned no response");
      } else {
        text = "";
      }
      return { result, text };
    })();

    try {
      let outcome;
      if (this.#timeoutMs > 0) {
        const timeout = new Promise((_resolve, reject) => {
          timer = setTimeout(() => {
            timedOut = true;
            controller.abort();
            reject(new AnamnesisError(null, this.#scrub(timeoutMessage)));
          }, this.#timeoutMs);
        });
        outcome = await Promise.race([operation, timeout]);
      } else {
        outcome = await operation;
      }
      response = outcome.result;
      rawText = outcome.text;
    } catch (error) {
      if (timedOut) throw new AnamnesisError(null, this.#scrub(timeoutMessage));
      if (error instanceof AnamnesisError) throw error;
      throw this.#networkError(error);
    } finally {
      if (timer !== null) clearTimeout(timer);
    }

    if (!response || typeof response !== "object") {
      throw new AnamnesisError(null, "invalid response from fetch implementation");
    }
    const status = Number(response.status);
    if (!Number.isInteger(status) || status < 100 || status > 599) {
      throw new AnamnesisError(null, "invalid HTTP status in response");
    }
    rawText = rawText === undefined || rawText === null ? "" : String(rawText);
    const parsed = parseJsonMaybe(rawText);
    const trimmed = rawText.trim();

    if (status < 200 || status >= 300) {
      let payload;
      if (parsed.ok && parsed.value !== null) payload = parsed.value;
      else payload = trimmed ? trimmed.slice(0, 4000) : null;
      const message = extractErrorMessage(
        status,
        parsed.ok ? parsed.value : null,
        rawText,
        response.statusText,
      );
      throw new AnamnesisError(
        status,
        this.#scrub(message) || STATUS_TEXT[status] || "request failed",
        this.#scrub(payload),
      );
    }
    if (!trimmed) return {};
    if (!parsed.ok) {
      throw new AnamnesisError(
        null,
        "invalid JSON response from server",
        this.#scrub(rawText.slice(0, 500)),
      );
    }
    return parsed.value;
  }

  // --- память ------------------------------------------------------------

  /** GET /health — публичная проверка состояния. */
  async health() {
    return this.#request("GET", "/health");
  }

  /**
   * POST /remember.
   * remember(text, { topic, kind, tags, source, pinned, ...extra })
   * или remember({ text, topic, ... }) — остальные поля уходят как есть.
   */
  async remember(text, options = {}) {
    let value = text;
    let bodyOptions = options && typeof options === "object" ? options : {};
    if (value && typeof value === "object" && !Array.isArray(value)) {
      bodyOptions = value;
      value = value.text;
    }
    const {
      text: _ignoredText,
      topic = "general",
      kind = "fact",
      tags = "",
      source = "sdk",
      pinned = false,
      ...extra
    } = bodyOptions;
    const body = { text: value, topic, kind, tags, source, pinned };
    for (const [key, extraValue] of Object.entries(extra)) {
      if (extraValue !== null && extraValue !== undefined) body[key] = extraValue;
    }
    return this.#request("POST", "/remember", { body });
  }

  /** POST /remember_bulk: items — массив объектов в формате RememberIn. */
  async rememberBulk(items) {
    if (!Array.isArray(items) || items.some(
      (item) => item === null || typeof item !== "object" || Array.isArray(item),
    )) {
      throw new TypeError("rememberBulk: items must be an array of objects, e.g. [{ text: '...' }]");
    }
    return this.#request("POST", "/remember_bulk", {
      body: { items: items.map((item) => ({ ...item })) },
    });
  }

  /**
   * GET /recall. recall(query, { limit, budget, ...params })
   * или recall({ q, limit, ... }).
   */
  async recall(query = "", params = {}) {
    let q = query;
    let extra = params && typeof params === "object" ? params : {};
    if (q !== null && typeof q === "object") {
      extra = q;
      q = extra.q ?? extra.query ?? "";
    }
    const search = { q, ...extra };
    delete search.query;
    return this.#request("GET", "/recall", { params: search });
  }

  /** GET /context — полный ответ словарём. */
  async contextResponse(budget = 800) {
    return this.#request("GET", "/context", { params: { budget } });
  }

  /** GET /context — только строка `context`. */
  async context(budget = 800) {
    const data = await this.contextResponse(budget);
    const value = data && typeof data === "object" ? data.context : "";
    if (value === null || value === undefined) return "";
    return typeof value === "string" ? value : String(value);
  }

  /**
   * DELETE /forget. forget(id), forget(null, topic), forget({ id, topic })
   * или forget({ topic }).
   */
  async forget(idOrOptions = null, topicMaybe = null) {
    let id = idOrOptions;
    let topic = topicMaybe;
    if (idOrOptions !== null && typeof idOrOptions === "object") {
      id = idOrOptions.id ?? null;
      topic = idOrOptions.topic ?? null;
    }
    return this.#request("DELETE", "/forget", { params: { id, topic } });
  }

  /** GET /stats. */
  async stats() {
    return this.#request("GET", "/stats");
  }

  // --- граф --------------------------------------------------------------

  /** GET /graph/search?q=&limit=[&kind=]. */
  async graphSearch(query, limit = 20, kind = null) {
    let search;
    if (limit !== null && typeof limit === "object") {
      search = { q: query, ...limit };
    } else {
      search = { q: query, limit, kind };
    }
    return this.#request("GET", "/graph/search", { params: search });
  }

  /** GET /graph/node/{id}. */
  async graphNode(nodeId) {
    return this.#request("GET", `/graph/node/${encodeURIComponent(String(nodeId))}`);
  }

  /** GET /graph/neighbors. Второй аргумент — hops или объект опций. */
  async graphNeighbors(nodeId, hops = 1, limit = 50, directed = false, relation = null) {
    let options = { hops, limit, directed, relation };
    if (hops !== null && typeof hops === "object") {
      options = {
        hops: 1, limit: 50, directed: false, relation: null, ...hops,
      };
    }
    return this.#request("GET", "/graph/neighbors", {
      params: {
        id: nodeId,
        hops: options.hops,
        limit: options.limit,
        directed: Boolean(options.directed),
        relation: options.relation,
      },
    });
  }

  /** GET /graph/path. Третий аргумент — maxHops или объект опций. */
  async graphPath(src, dst, maxHops = 4, directed = false, relation = null) {
    let options = { maxHops, directed, relation };
    if (maxHops !== null && typeof maxHops === "object") {
      options = {
        maxHops: 4, directed: false, relation: null, ...maxHops,
      };
      if (maxHops.max_hops !== undefined && maxHops.maxHops === undefined) {
        options.maxHops = maxHops.max_hops;
      }
    }
    return this.#request("GET", "/graph/path", {
      params: {
        src,
        dst,
        max_hops: options.maxHops,
        directed: Boolean(options.directed),
        relation: options.relation,
      },
    });
  }

  /** GET /graph/facts. Второй аргумент — limit или объект опций. */
  async graphFacts(nodeId, limit = 50, includeInvalid = null) {
    let options = { limit, includeInvalid };
    if (limit !== null && typeof limit === "object") {
      options = {
        limit: 50, includeInvalid: null, ...limit,
      };
      if (limit.include_invalid !== undefined && limit.includeInvalid === null) {
        options.includeInvalid = limit.include_invalid;
      }
    }
    return this.#request("GET", "/graph/facts", {
      params: {
        id: nodeId,
        limit: options.limit,
        include_invalid: options.includeInvalid,
      },
    });
  }

  /** GET /graph/stats. */
  async graphStats() {
    return this.#request("GET", "/graph/stats");
  }

  /** GET /conflicts?status=&limit=; status: null — без фильтра. */
  async conflicts(status = "open", limit = 20) {
    if (status !== null && typeof status === "object") {
      const options = status;
      status = options.status === undefined ? "open" : options.status;
      limit = options.limit === undefined ? limit : options.limit;
    }
    return this.#request("GET", "/conflicts", { params: { status, limit } });
  }

  // --- код ---------------------------------------------------------------

  /** POST /code/index: files — массив { path, text }. */
  async codeIndex(repo, files, prune = false, force = false) {
    if (!Array.isArray(files) || files.some(
      (item) => item === null || typeof item !== "object" || Array.isArray(item),
    )) {
      throw new TypeError("codeIndex: files must be an array of objects, e.g. [{ path: 'a.py', text: '...' }]");
    }
    const body = {
      repo,
      files: files.map((item) => ({ ...item })),
      prune: Boolean(prune),
    };
    // force — необязательное поле: не шлём его, когда оно false.
    if (force) body.force = true;
    return this.#request("POST", "/code/index", { body });
  }

  /** GET /code/repos. */
  async codeRepos() {
    return this.#request("GET", "/code/repos");
  }

  /** GET /code/status. */
  async codeStatus() {
    return this.#request("GET", "/code/status");
  }

  /** GET /code/outline?repo=&path=. */
  async codeOutline(repo, path = null) {
    return this.#request("GET", "/code/outline", { params: { repo, path } });
  }

  /** GET /code/search?repo=&q=&kind=&limit=. Третий аргумент — kind или объект. */
  async codeSearch(repo, query, kind = null, limit = 20) {
    let options = { kind, limit };
    if (kind !== null && typeof kind === "object") {
      options = { kind: null, limit: 20, ...kind };
    }
    return this.#request("GET", "/code/search", {
      params: {
        repo, q: query, kind: options.kind, limit: options.limit,
      },
    });
  }

  /** GET /code/definition?repo=&name=&path=&limit=. Третий аргумент — path или объект. */
  async codeDefinition(repo, name, path = null, limit = 10) {
    let options = { path, limit };
    if (path !== null && typeof path === "object") {
      options = { path: null, limit: 10, ...path };
    }
    return this.#request("GET", "/code/definition", {
      params: {
        repo, name, path: options.path, limit: options.limit,
      },
    });
  }

  /**
   * GET /code/references?repo=&symbol_id=&name=&path=&limit=.
   * Позиционно: codeReferences(repo, name, symbolId, path, limit).
   * Или объектом: codeReferences(repo, { name, symbolId, path, limit }).
   */
  async codeReferences(repo, nameOrOptions = null, symbolId = null, path = null, limit = 50) {
    let options;
    if (nameOrOptions !== null && typeof nameOrOptions === "object") {
      options = {
        name: nameOrOptions.name ?? null,
        symbolId: nameOrOptions.symbolId ?? nameOrOptions.symbol_id ?? null,
        path: nameOrOptions.path ?? null,
        limit: nameOrOptions.limit ?? 50,
      };
    } else {
      options = {
        name: nameOrOptions, symbolId, path, limit,
      };
    }
    return this.#request("GET", "/code/references", {
      params: {
        repo,
        symbol_id: options.symbolId,
        name: options.name,
        path: options.path,
        limit: options.limit,
      },
    });
  }

  /** GET /code/callgraph. Третий аргумент — path или объект опций. */
  async codeCallgraph(repo, symbol, pathOrOptions = null, direction = "both", depth = 2) {
    let options = { path: pathOrOptions, direction, depth };
    if (pathOrOptions !== null && typeof pathOrOptions === "object") {
      options = {
        path: null, direction: "both", depth: 2, ...pathOrOptions,
      };
    }
    return this.#request("GET", "/code/callgraph", {
      params: {
        repo,
        symbol,
        path: options.path,
        direction: options.direction,
        depth: options.depth,
      },
    });
  }

  /** GET /code/impact. Третий аргумент — path или объект опций. */
  async codeImpact(repo, symbol, pathOrOptions = null, depth = 2, limit = 100) {
    let options = { path: pathOrOptions, depth, limit };
    if (pathOrOptions !== null && typeof pathOrOptions === "object") {
      options = {
        path: null, depth: 2, limit: 100, ...pathOrOptions,
      };
    }
    return this.#request("GET", "/code/impact", {
      params: {
        repo,
        symbol,
        path: options.path,
        depth: options.depth,
        limit: options.limit,
      },
    });
  }

  /** GET /code/context?repo=&q=&budget=. */
  async codeContext(repo, query, budget = 800) {
    return this.#request("GET", "/code/context", {
      params: { repo, q: query, budget },
    });
  }

  /** DELETE /code/repo?name=. */
  async codeDeleteRepo(name) {
    return this.#request("DELETE", "/code/repo", { params: { name } });
  }

  // --- платформа ---------------------------------------------------------

  /** GET /platform/whoami. */
  async whoami() {
    return this.#request("GET", "/platform/whoami");
  }

  /** GET /platform/tenants. */
  async listTenants() {
    return this.#request("GET", "/platform/tenants");
  }

  /** POST /platform/tenants { slug, name? }. */
  async createTenant(slug, name = "") {
    const body = { slug };
    if (name !== null && name !== undefined && name !== "") body.name = name;
    return this.#request("POST", "/platform/tenants", { body });
  }

  /** PATCH /platform/tenants/{slug} { name?, status? }. */
  async updateTenant(slug, fields = {}) {
    const body = {};
    for (const [key, value] of Object.entries(fields && typeof fields === "object" ? fields : {})) {
      if (value !== null && value !== undefined) body[key] = value;
    }
    return this.#request(
      "PATCH",
      `/platform/tenants/${encodeURIComponent(String(slug))}`,
      { body },
    );
  }

  /**
   * POST /platform/tokens.
   * createToken({ tenant, name, role = "editor", scopes, expiresAt })
   * или позиционно: createToken(tenant, name, role, scopes, expiresAt).
   *
   * В ответе приходит `token` — сервер показывает его один раз; не логируйте
   * и не печатайте результат целиком.
   */
  async createToken(tenantOrOptions = null, name = "", role = "editor", scopes = null, expiresAt = null) {
    let options;
    if (tenantOrOptions !== null && typeof tenantOrOptions === "object") {
      options = {
        tenant: null,
        name: "",
        role: "editor",
        scopes: null,
        expiresAt: null,
        ...tenantOrOptions,
      };
      if (tenantOrOptions.expires_at !== undefined && tenantOrOptions.expiresAt === undefined) {
        options.expiresAt = tenantOrOptions.expires_at;
      }
    } else {
      options = {
        tenant: tenantOrOptions, name, role, scopes, expiresAt,
      };
    }
    const body = {};
    if (options.tenant !== null && options.tenant !== undefined) body.tenant = options.tenant;
    if (options.name) body.name = options.name;
    if (options.role !== null && options.role !== undefined) body.role = options.role;
    if (options.scopes !== null && options.scopes !== undefined) {
      body.scopes = Array.isArray(options.scopes) ? [...options.scopes] : options.scopes;
    }
    if (options.expiresAt !== null && options.expiresAt !== undefined) {
      body.expires_at = options.expiresAt;
    }
    return this.#request("POST", "/platform/tokens", { body });
  }

  /**
   * GET /platform/tokens?tenant=&include_revoked=.
   * listTokens({ tenant, includeRevoked }) или listTokens(tenant, includeRevoked).
   */
  async listTokens(tenantOrOptions = null, includeRevoked = false) {
    let options;
    if (tenantOrOptions !== null && typeof tenantOrOptions === "object") {
      options = {
        tenant: null,
        includeRevoked: false,
        ...tenantOrOptions,
      };
      if (tenantOrOptions.includeRevoked === undefined && tenantOrOptions.include_revoked !== undefined) {
        options.includeRevoked = tenantOrOptions.include_revoked;
      }
    } else {
      options = { tenant: tenantOrOptions, includeRevoked };
    }
    return this.#request("GET", "/platform/tokens", {
      params: {
        tenant: options.tenant,
        include_revoked: Boolean(options.includeRevoked),
      },
    });
  }

  /** DELETE /platform/tokens/{id}. */
  async revokeToken(tokenId) {
    return this.#request("DELETE", `/platform/tokens/${encodeURIComponent(String(tokenId))}`);
  }
}

// snake_case-алиасы, совпадающие с именами методов Python SDK.
const SNAKE_ALIASES = {
  remember_bulk: "rememberBulk",
  context_response: "contextResponse",
  graph_search: "graphSearch",
  graph_node: "graphNode",
  graph_neighbors: "graphNeighbors",
  graph_path: "graphPath",
  graph_facts: "graphFacts",
  graph_stats: "graphStats",
  code_index: "codeIndex",
  code_repos: "codeRepos",
  code_status: "codeStatus",
  code_outline: "codeOutline",
  code_search: "codeSearch",
  code_definition: "codeDefinition",
  code_references: "codeReferences",
  code_callgraph: "codeCallgraph",
  code_impact: "codeImpact",
  code_context: "codeContext",
  code_delete_repo: "codeDeleteRepo",
  list_tenants: "listTenants",
  create_tenant: "createTenant",
  update_tenant: "updateTenant",
  create_token: "createToken",
  list_tokens: "listTokens",
  revoke_token: "revokeToken",
};

for (const [snake, camel] of Object.entries(SNAKE_ALIASES)) {
  Object.defineProperty(AnamnesisClient.prototype, snake, {
    value: AnamnesisClient.prototype[camel],
    writable: true,
    configurable: true,
    enumerable: false,
  });
}

// Дополнительные написания, которые встречаются у пользователей.
for (const [alias, target] of Object.entries({
  codeCallGraph: "codeCallgraph",
  whoAmI: "whoami",
})) {
  Object.defineProperty(AnamnesisClient.prototype, alias, {
    value: AnamnesisClient.prototype[target],
    writable: true,
    configurable: true,
    enumerable: false,
  });
}
