/**
 * Минималистичный JavaScript SDK для HTTP API Anamnesis.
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
 *   token: process.env.ANAMNESIS_TOKEN,
 * });
 * await client.remember("PSU450 тянет одну карту ~180 Вт", {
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

export const VERSION = "0.2.0";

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

/**
 * Собрать query string: null/undefined пропускаются, bool -> true/false.
 * Вложенный plain object раскладывается в `key.subkey=...`, а скалярное
 * значение кодируется через JSON: metadata={env:"prod", n:5, flag:true}
 * даёт metadata.env=%22prod%22&metadata.n=5&metadata.flag=true. Так сервер
 * сохраняет тип значения (строка "true" не путается с boolean true).
 */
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
    } else if (typeof value === "object") {
      for (const [subkey, subvalue] of Object.entries(value)) {
        if (subvalue === undefined) continue;
        if (subvalue !== null && typeof subvalue === "object") {
          throw new TypeError(`query parameter ${key}.${subkey} must be a scalar`);
        }
        if (typeof subvalue === "number" && !Number.isFinite(subvalue)) {
          throw new TypeError(`query parameter ${key}.${subkey} must be a finite number`);
        }
        const encoded = subvalue === null ? "null" : JSON.stringify(subvalue);
        search.append(`${key}.${subkey}`, encoded);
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
  #team;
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
      team: configTeam = "",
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
    if (configTeam !== null && configTeam !== undefined && typeof configTeam !== "string") {
      throw new TypeError("AnamnesisClient: team must be a string");
    }
    this.#baseUrl = baseUrl.trim().replace(/\/+$/, "");
    this.#token = configToken === null || configToken === undefined ? "" : String(configToken);
    this.#team = configTeam === null || configTeam === undefined
      ? ""
      : configTeam.trim().toLowerCase();
    this.#timeoutMs = timeoutMs;
    this.#fetchImpl = fetchImpl;
  }

  get baseUrl() {
    return this.#baseUrl;
  }

  get timeoutMs() {
    return this.#timeoutMs;
  }

  /** Slug выбранной общей команды (X-Context-Team); пусто — личное пространство. */
  get team() {
    return this.#team;
  }

  /** Строковое представление без токена. */
  toString() {
    return `AnamnesisClient(baseUrl=${JSON.stringify(this.#baseUrl)}, token=${this.#token ? "***" : "''"}, timeoutMs=${this.#timeoutMs}, team=${JSON.stringify(this.#team)})`;
  }

  /** Для JSON.stringify(client) — только безопасные поля. */
  toJSON() {
    const out = { baseUrl: this.#baseUrl, timeoutMs: this.#timeoutMs };
    if (this.#team) out.team = this.#team;
    return out;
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
    if (this.#team) headers["X-Context-Team"] = this.#team;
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

  /**
   * Сырой ответ (tar/zip/git-экспорт). Возвращает Uint8Array и lower-case
   * заголовки; ошибки разбираются так же, как в #request.
   */
  async #requestRaw(method, path, { params = null, body } = {}) {
    const url = this.#buildUrl(path, params);
    const hasBody = body !== undefined && body !== null;
    const headers = this.#headers(hasBody);
    const payloadText = hasBody ? JSON.stringify(body) : undefined;
    const timeoutMessage = `request timed out after ${this.#timeoutMs}ms`;
    const controller = new AbortController();
    let timer = null;
    let timedOut = false;
    const operation = (async () => {
      const result = await this.#fetchImpl(url, {
        method, headers, body: payloadText, signal: controller.signal,
      });
      if (!result || typeof result !== "object") {
        throw new TypeError("fetch returned no response");
      }
      let bytes;
      if (typeof result.arrayBuffer === "function") {
        bytes = new Uint8Array(await result.arrayBuffer());
      } else if (typeof result.text === "function") {
        bytes = new TextEncoder().encode(await result.text());
      } else if (typeof result.json === "function") {
        bytes = new TextEncoder().encode(JSON.stringify(await result.json()));
      } else {
        bytes = new Uint8Array();
      }
      const responseHeaders = {};
      if (result.headers && typeof result.headers.forEach === "function") {
        result.headers.forEach((value, key) => {
          responseHeaders[String(key).toLowerCase()] = String(value);
        });
      } else if (result.headers && typeof result.headers === "object") {
        for (const [key, value] of Object.entries(result.headers)) {
          responseHeaders[key.toLowerCase()] = String(value);
        }
      }
      return { result, bytes, responseHeaders };
    })();
    let outcome;
    try {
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
    } catch (error) {
      if (timedOut) throw new AnamnesisError(null, this.#scrub(timeoutMessage));
      if (error instanceof AnamnesisError) throw error;
      throw this.#networkError(error);
    } finally {
      if (timer !== null) clearTimeout(timer);
    }
    const { result, bytes, responseHeaders } = outcome;
    const status = Number(result.status);
    if (!Number.isInteger(status) || status < 100 || status > 599) {
      throw new AnamnesisError(null, "invalid HTTP status in response");
    }
    if (status < 200 || status >= 300) {
      const text = new TextDecoder().decode(bytes);
      const parsed = parseJsonMaybe(text);
      const message = extractErrorMessage(
        status, parsed.ok ? parsed.value : null, text, result.statusText);
      throw new AnamnesisError(
        status,
        this.#scrub(message) || STATUS_TEXT[status] || "request failed",
        this.#scrub(parsed.ok ? parsed.value : (text.trim().slice(0, 4000) || null)),
      );
    }
    return { data: bytes, headers: responseHeaders, status };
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
   * GET /policy/extraction — эффективная политика извлечения текущего store.
   * Доступна любому read-токену; store задаётся тенантом токена и заголовком
   * X-Context-Team. Без политики `applied` = false, `policy` = null.
   */
  async getExtractionPolicy() {
    return this.#request("GET", "/policy/extraction");
  }

  /**
   * GET /recall. recall(query, { limit, budget, agent_id, episode_id, kind,
   * tags, source, created_from, occurred_from, metadata, ...params })
   * или recall({ q, limit, ... }). `metadata: { env: "prod", n: 5 }`
   * раскладывается в metadata.env=... с JSON-типами.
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

  /**
   * POST /feedback: feedback(id, verdict = "useful") или
   * feedback({ id, verdict }). verdict — "useful"|"wrong". Оценка меняет
   * ранжирование recall множителем 0.5…1.5; id и verdict проверяет сервер.
   */
  async feedback(idOrOptions, verdict = "useful") {
    let body;
    if (idOrOptions !== null && typeof idOrOptions === "object") {
      body = { ...idOrOptions };
    } else {
      body = { id: idOrOptions, verdict };
    }
    return this.#request("POST", "/feedback", { body });
  }

  /**
   * GET /memories: страница фактов и те же фильтры, что у recall.
   * Возвращает { ok, count, items, next_cursor }; для следующей страницы
   * передайте cursor: page.next_cursor. Пустой next_cursor — конец списка.
   */
  async memories(options = {}) {
    return this.#request("GET", "/memories", { params: options });
  }

  /**
   * GET /fact/{id}/history. factHistory(id, contextLines = 2)
   * или factHistory(id, { context_lines, ...params }).
   */
  async factHistory(factId, contextLines = 2) {
    const params = contextLines !== null && typeof contextLines === "object"
      ? { ...contextLines }
      : { context_lines: contextLines };
    return this.#request("GET", `/fact/${encodeURIComponent(String(factId))}/history`, { params });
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
   * или forget({ topic }). Для scoped-удаления: forget({ agent_id, episode_id })
   * (можно вместе с id/topic); dry_run: true только посчитает совпадения.
   * Нужен хотя бы один из id/topic/agent_id/episode_id.
   */
  async forget(idOrOptions = null, topicMaybe = null) {
    let params;
    if (idOrOptions !== null && typeof idOrOptions === "object") {
      params = { ...idOrOptions };
    } else {
      params = { id: idOrOptions, topic: topicMaybe };
    }
    return this.#request("DELETE", "/forget", { params });
  }

  /**
   * POST /expire: проставить срок следам (по умолчанию сухой прогон делает
   * сервер). options: { kinds, days, limit, dry_run, agent_id, episode_id }.
   */
  async expire(options = {}) {
    return this.#request("POST", "/expire", { params: options });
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

  // --- профиль и таймлайн ------------------------------------------------

  /** GET /profile/slot?topic=&sub_topic=. */
  async profileSlotGet(topic, subTopic) {
    return this.#request("GET", "/profile/slot", {
      params: { topic, sub_topic: subTopic },
    });
  }

  /**
   * POST /profile/slot — upsert значения слота.
   * options: { kind?, confidence?, source?, sourceFactId? / source_fact_id? }.
   */
  async profileSlotSet(topic, subTopic, value, options = {}) {
    const body = { topic, sub_topic: subTopic, value };
    const opts = options && typeof options === "object" ? options : {};
    if (opts.kind !== undefined) body.kind = opts.kind;
    if (opts.confidence !== undefined) body.confidence = opts.confidence;
    if (opts.source !== undefined) body.source = opts.source;
    const sourceFactId = opts.sourceFactId !== undefined ? opts.sourceFactId : opts.source_fact_id;
    if (sourceFactId !== undefined) body.source_fact_id = sourceFactId;
    return this.#request("POST", "/profile/slot", { body });
  }

  /** DELETE /profile/slot?topic=&sub_topic=. */
  async profileSlotDelete(topic, subTopic) {
    return this.#request("DELETE", "/profile/slot", {
      params: { topic, sub_topic: subTopic },
    });
  }

  /**
   * GET /profile — список слотов.
   * options: { topic?, topicPrefix? / topic_prefix?, kind?, limit?, cursor?, order? }.
   */
  async profileList(options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {
      limit: opts.limit === undefined ? 200 : opts.limit,
      order: opts.order || "asc",
    };
    if (opts.topic) params.topic = opts.topic;
    const prefix = opts.topicPrefix !== undefined ? opts.topicPrefix : opts.topic_prefix;
    if (prefix) params.topic_prefix = prefix;
    if (opts.kind) params.kind = opts.kind;
    if (opts.cursor) params.cursor = opts.cursor;
    return this.#request("GET", "/profile", { params });
  }

  async profileGet(options = {}) {
    return this.profileList(options);
  }

  /** DELETE /profile?topic= или ?all=true. */
  async profileClear(topic = "", all = false) {
    const params = {};
    if (topic) params.topic = topic;
    if (all) params.all = "true";
    return this.#request("DELETE", "/profile", { params });
  }

  /**
   * POST /timeline. Принимает объект события в camelCase или snake_case:
   * { occurredAt/occurred_at, title, detail?, granularity?, source?, topic?,
   *   factIds/fact_ids?, dedupeKey/dedupe_key? }.
   */
  async timelineAdd(event = {}) {
    const e = event && typeof event === "object" ? event : {};
    const occurred = e.occurredAt !== undefined ? e.occurredAt : e.occurred_at;
    if (!occurred) throw new TypeError("timelineAdd: occurredAt/occurred_at is required");
    if (!e.title) throw new TypeError("timelineAdd: title is required");
    const body = { occurred_at: occurred, title: e.title, detail: e.detail || "" };
    if (e.granularity !== undefined) body.granularity = e.granularity;
    if (e.source !== undefined) body.source = e.source;
    if (e.topic !== undefined) body.topic = e.topic;
    const factIds = e.factIds !== undefined ? e.factIds : e.fact_ids;
    if (factIds !== undefined) body.fact_ids = factIds;
    const dedupe = e.dedupeKey !== undefined ? e.dedupeKey : e.dedupe_key;
    if (dedupe !== undefined) body.dedupe_key = dedupe;
    return this.#request("POST", "/timeline", { body });
  }

  /**
   * GET /timeline. options: { from?/from_, to?, q?, source?, topic?,
   * topicPrefix?, factId?, limit?, cursor?, order? }.
   */
  async timelineList(options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {
      limit: opts.limit === undefined ? 50 : opts.limit,
      order: opts.order || "desc",
    };
    const from = opts.from !== undefined ? opts.from : opts.from_;
    if (from) params.from = from;
    for (const [key, value] of [["to", opts.to], ["q", opts.q],
      ["source", opts.source], ["topic", opts.topic], ["cursor", opts.cursor]]) {
      if (value !== undefined && value !== null && value !== "") params[key] = value;
    }
    const prefix = opts.topicPrefix !== undefined ? opts.topicPrefix : opts.topic_prefix;
    if (prefix) params.topic_prefix = prefix;
    const factId = opts.factId !== undefined ? opts.factId : opts.fact_id;
    if (factId !== undefined && factId !== null) params.fact_id = factId;
    return this.#request("GET", "/timeline", { params });
  }

  /** GET /timeline/event?id=. */
  async timelineGet(id) {
    return this.#request("GET", "/timeline/event", { params: { id } });
  }

  /** PATCH /timeline/event?id= — только переданные поля. */
  async timelineUpdate(id, fields = {}) {
    const f = fields && typeof fields === "object" ? fields : {};
    const body = {};
    const put = (key, value) => { if (value !== undefined) body[key] = value; };
    if (f.occurredAt !== undefined) put("occurred_at", f.occurredAt);
    if (f.occurred_at !== undefined) put("occurred_at", f.occurred_at);
    for (const key of ["granularity", "title", "detail", "source", "topic"]) {
      if (f[key] !== undefined) put(key, f[key]);
    }
    const factIds = f.factIds !== undefined ? f.factIds : f.fact_ids;
    if (factIds !== undefined) put("fact_ids", factIds);
    const dedupe = f.dedupeKey !== undefined ? f.dedupeKey : f.dedupe_key;
    if (dedupe !== undefined) put("dedupe_key", dedupe);
    return this.#request("PATCH", "/timeline/event", { params: { id }, body });
  }

  /** DELETE /timeline/event?id=. */
  async timelineDelete(id) {
    return this.#request("DELETE", "/timeline/event", { params: { id } });
  }

  // --- MemFS -------------------------------------------------------------

  /** GET /memfs/tree. options: { prefix?, include?, limit?, offset? }. */
  async memfsTree(options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    return this.#request("GET", "/memfs/tree", {
      params: {
        prefix: opts.prefix || "",
        include: opts.include || "docs,service",
        limit: opts.limit === undefined ? 500 : opts.limit,
        offset: opts.offset === undefined ? 0 : opts.offset,
      },
    });
  }

  /** GET /memfs/file?path=&rev=. */
  async memfsRead(path, rev = null) {
    const params = { path };
    if (rev !== null && rev !== undefined) params.rev = rev;
    return this.#request("GET", "/memfs/file", { params });
  }

  /** PUT /memfs/file. options: { baseRev/base_rev?, force?, message? }. */
  async memfsWrite(path, content, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const body = { content, force: Boolean(opts.force) };
    const baseRev = opts.baseRev !== undefined ? opts.baseRev : opts.base_rev;
    if (baseRev !== undefined && baseRev !== null) body.base_rev = baseRev;
    if (opts.message !== undefined && opts.message !== null) body.message = opts.message;
    return this.#request("PUT", "/memfs/file", { params: { path }, body });
  }

  /** DELETE /memfs/file. options: { baseRev/base_rev?, force?, message? }. */
  async memfsDelete(path, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = { path, force: Boolean(opts.force), message: opts.message || "" };
    const baseRev = opts.baseRev !== undefined ? opts.baseRev : opts.base_rev;
    if (baseRev !== undefined && baseRev !== null) params.base_rev = baseRev;
    return this.#request("DELETE", "/memfs/file", { params });
  }

  /** GET /memfs/history. options: { limit?, offset? }. */
  async memfsHistory(path, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    return this.#request("GET", "/memfs/history", {
      params: {
        path,
        limit: opts.limit === undefined ? 50 : opts.limit,
        offset: opts.offset === undefined ? 0 : opts.offset,
      },
    });
  }

  /** GET /memfs/diff. options: { fromRev/from_rev?, toRev/to_rev?, contextLines? }. */
  async memfsDiff(path, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const fromRev = opts.fromRev !== undefined ? opts.fromRev : opts.from_rev;
    const toRev = opts.toRev !== undefined ? opts.toRev : opts.to_rev;
    const contextLines = opts.contextLines !== undefined ? opts.contextLines : opts.context_lines;
    return this.#request("GET", "/memfs/diff", {
      params: {
        path,
        from_rev: fromRev === undefined ? 0 : fromRev,
        to_rev: toRev === undefined ? 0 : toRev,
        context_lines: contextLines === undefined ? 3 : contextLines,
      },
    });
  }

  /** POST /memfs/rollback. options: { baseRev/base_rev?, force?, message? }. */
  async memfsRollback(path, toRev, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const body = { to_rev: toRev, force: Boolean(opts.force) };
    const baseRev = opts.baseRev !== undefined ? opts.baseRev : opts.base_rev;
    if (baseRev !== undefined && baseRev !== null) body.base_rev = baseRev;
    if (opts.message !== undefined && opts.message !== null) body.message = opts.message;
    return this.#request("POST", "/memfs/rollback", { params: { path }, body });
  }

  /** GET /memfs/search. options: { path?, limit? }. */
  async memfsSearch(q, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    return this.#request("GET", "/memfs/search", {
      params: {
        q,
        path: opts.path || "",
        limit: opts.limit === undefined ? 20 : opts.limit,
      },
    });
  }

  /**
   * GET /memfs/export.
   * format="json" → JSON-ответ сервера.
   * Бинарные форматы → { data: Uint8Array, content_type, filename, commit, tree_hash }.
   */
  async memfsExport(format = "json", scope = "docs") {
    if (format === "json") {
      return this.#request("GET", "/memfs/export", {
        params: { format, scope },
      });
    }
    const { data, headers } = await this.#requestRaw("GET", "/memfs/export", {
      params: { format, scope },
    });
    const disposition = headers["content-disposition"] || "";
    let filename = "";
    if (disposition.includes("filename=")) {
      filename = disposition.split("filename=")[1].trim().replace(/^"|"$/g, "");
    }
    return {
      data,
      content_type: headers["content-type"] || "",
      filename,
      commit: headers["x-memfs-commit"] || null,
      tree_hash: headers["x-memfs-tree-hash"] || null,
    };
  }

  /**
   * POST /memfs/import.
   * memfsImport([{ path, content }], { mode?, baseCommit?, force?, dryRun?, message? })
   * или memfsImport({ files, mode, baseCommit, base_commit, dryRun, dry_run, ... }).
   */
  async memfsImport(filesOrOptions, options = {}) {
    let files;
    let opts;
    if (Array.isArray(filesOrOptions)) {
      files = filesOrOptions;
      opts = options && typeof options === "object" ? options : {};
    } else {
      opts = filesOrOptions && typeof filesOrOptions === "object" ? filesOrOptions : {};
      files = opts.files || [];
    }
    const body = {
      files,
      mode: opts.mode || "merge",
      force: Boolean(opts.force),
      dry_run: Boolean(opts.dryRun !== undefined ? opts.dryRun : opts.dry_run),
    };
    const baseCommit = opts.baseCommit !== undefined ? opts.baseCommit : opts.base_commit;
    if (baseCommit !== undefined && baseCommit !== null) body.base_commit = baseCommit;
    if (opts.message !== undefined && opts.message !== null) body.message = opts.message;
    return this.#request("POST", "/memfs/import", { body });
  }

  // --- платформа ---------------------------------------------------------

  /** GET /platform/whoami. */
  async whoami() {
    return this.#request("GET", "/platform/whoami");
  }

  /**
   * GET /platform/policy — текущая политика области (нужен admin).
   * getPlatformPolicy({ scope, id }) или getPlatformPolicy(scope, id).
   * Пустые scope/id означают область текущего store.
   */
  async getPlatformPolicy(scopeOrOptions = "", id = "") {
    const options = scopeOrOptions !== null && typeof scopeOrOptions === "object"
      ? scopeOrOptions
      : { scope: scopeOrOptions, id };
    const params = {};
    if (options.scope) params.scope = options.scope;
    if (options.id) params.id = options.id;
    return this.#request("GET", "/platform/policy", { params });
  }

  /**
   * GET /platform/policy/versions — история версий политики, новые сначала.
   * listPlatformPolicyVersions({ scope, id, limit }).
   */
  async listPlatformPolicyVersions(options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {};
    if (opts.scope) params.scope = opts.scope;
    if (opts.id) params.id = opts.id;
    if (opts.limit !== undefined && opts.limit !== null) params.limit = opts.limit;
    return this.#request("GET", "/platform/policy/versions", { params });
  }

  /**
   * PUT /platform/policy — создать новую версию политики области.
   * putPlatformPolicy(policy, { scope, id, expectedVersion })
   * (также принимается expected_version). Старые версии остаются в истории.
   */
  async putPlatformPolicy(policy, options = {}) {
    if (!policy || typeof policy !== "object" || Array.isArray(policy)) {
      throw new TypeError("putPlatformPolicy: policy must be an object");
    }
    const opts = options && typeof options === "object" ? options : {};
    const body = { policy };
    if (opts.scope) body.scope = opts.scope;
    if (opts.id) body.id = opts.id;
    const expected = opts.expectedVersion !== undefined
      ? opts.expectedVersion : opts.expected_version;
    if (expected !== undefined && expected !== null) body.expected_version = expected;
    return this.#request("PUT", "/platform/policy", { body });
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
  async createToken(tenantOrOptions = null, name = "", role = "editor", scopes = null, expiresAt = null, profile = null) {
    let options;
    if (tenantOrOptions !== null && typeof tenantOrOptions === "object") {
      options = {
        tenant: null,
        profile: null,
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
        tenant: tenantOrOptions, profile, name, role, scopes, expiresAt,
      };
    }
    const body = {};
    if (options.tenant !== null && options.tenant !== undefined) body.tenant = options.tenant;
    if (options.profile !== null && options.profile !== undefined && options.profile !== "") {
      body.profile = options.profile;
    }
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

  /** GET /platform/teams. */
  async listTeams() {
    return this.#request("GET", "/platform/teams");
  }

  /** POST /platform/teams { slug, name? }. */
  async createTeam(slug, name = "") {
    const body = { slug };
    if (name !== null && name !== undefined && name !== "") body.name = name;
    return this.#request("POST", "/platform/teams", { body });
  }

  /** GET /platform/teams/{slug}. */
  async getTeam(slug) {
    return this.#request("GET", `/platform/teams/${encodeURIComponent(String(slug))}`);
  }

  /** PATCH /platform/teams/{slug} { name?, status? }. */
  async updateTeam(slug, fields = {}) {
    const body = {};
    for (const [key, value] of Object.entries(fields && typeof fields === "object" ? fields : {})) {
      if (value !== null && value !== undefined) body[key] = value;
    }
    return this.#request(
      "PATCH",
      `/platform/teams/${encodeURIComponent(String(slug))}`,
      { body },
    );
  }

  /** GET /platform/profiles. */
  async listProfiles() {
    return this.#request("GET", "/platform/profiles");
  }

  /** POST /platform/profiles { slug, name?, team?, role? }. */
  async createProfile(slug, name = "", team = null, role = "editor") {
    const body = { slug };
    if (name !== null && name !== undefined && name !== "") body.name = name;
    if (team !== null && team !== undefined && team !== "") {
      body.team = team;
      body.role = role;
    }
    return this.#request("POST", "/platform/profiles", { body });
  }

  /** PATCH /platform/profiles/{slug} { name?, status? }. */
  async updateProfile(slug, fields = {}) {
    const body = {};
    for (const [key, value] of Object.entries(fields && typeof fields === "object" ? fields : {})) {
      if (value !== null && value !== undefined) body[key] = value;
    }
    return this.#request(
      "PATCH",
      `/platform/profiles/${encodeURIComponent(String(slug))}`,
      { body },
    );
  }

  /** GET /platform/teams/{team}/members. */
  async listTeamMembers(team) {
    return this.#request(
      "GET", `/platform/teams/${encodeURIComponent(String(team))}/members`);
  }

  /** POST /platform/teams/{team}/members { profile, role }. */
  async addTeamMember(team, profile, role = "reader") {
    return this.#request(
      "POST", `/platform/teams/${encodeURIComponent(String(team))}/members`,
      { body: { profile, role } });
  }

  /** PATCH /platform/teams/{team}/members/{profile} { role }. */
  async updateTeamMember(team, profile, role) {
    return this.#request(
      "PATCH",
      `/platform/teams/${encodeURIComponent(String(team))}/members/${encodeURIComponent(String(profile))}`,
      { body: { role } });
  }

  /** DELETE /platform/teams/{team}/members/{profile}. */
  async removeTeamMember(team, profile) {
    return this.#request(
      "DELETE",
      `/platform/teams/${encodeURIComponent(String(team))}/members/${encodeURIComponent(String(profile))}`);
  }

  // --- задачи, сессии и журнал процесса (этап 4) ---------------------------

  /** GET /work/stats — сводка проектов, задач, сессий и событий. */
  async workStats() {
    return this.#request("GET", "/work/stats");
  }

  /** GET /work/projects. options: { status?, includeArchived?, limit?, offset? }. */
  async workProjects(options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {
      limit: opts.limit === undefined ? 50 : opts.limit,
      offset: opts.offset === undefined ? 0 : opts.offset,
    };
    if (opts.status) params.status = opts.status;
    const archived = opts.includeArchived !== undefined
      ? opts.includeArchived : opts.include_archived;
    if (archived) params.include_archived = true;
    return this.#request("GET", "/work/projects", { params });
  }

  /** POST /work/projects { key, name?, description? }. */
  async workProjectCreate(key, name = "", description = "") {
    const body = { key };
    if (name) body.name = name;
    if (description) body.description = description;
    return this.#request("POST", "/work/projects", { body });
  }

  /** GET /work/projects/{key}. */
  async workProject(key) {
    return this.#request(
      "GET", `/work/projects/${encodeURIComponent(String(key))}`);
  }

  /** PATCH /work/projects/{key} — только переданные поля. */
  async workProjectUpdate(key, fields = {}) {
    const f = fields && typeof fields === "object" ? fields : {};
    const body = {};
    for (const name of ["name", "description", "status"]) {
      if (f[name] !== undefined && f[name] !== null) body[name] = f[name];
    }
    return this.#request(
      "PATCH", `/work/projects/${encodeURIComponent(String(key))}`, { body });
  }

  /** DELETE /work/projects/{key} — архивировать проект. */
  async workProjectArchive(key) {
    return this.#request(
      "DELETE", `/work/projects/${encodeURIComponent(String(key))}`);
  }

  /** GET /work/projects/{key}/events. options: { kind?, actorId?, limit?, beforeId?, order? }. */
  async workProjectEvents(key, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {
      limit: opts.limit === undefined ? 100 : opts.limit,
      order: opts.order || "desc",
    };
    if (opts.kind) params.kind = opts.kind;
    const actorId = opts.actorId !== undefined ? opts.actorId : opts.actor_id;
    if (actorId) params.actor_id = actorId;
    const beforeId = opts.beforeId !== undefined ? opts.beforeId : opts.before_id;
    if (beforeId !== undefined && beforeId !== null) params.before_id = beforeId;
    return this.#request(
      "GET", `/work/projects/${encodeURIComponent(String(key))}/events`,
      { params });
  }

  /**
   * GET /work/ready — готовые задачи по убыванию приоритета.
   * options: { project?, kind?, assigneeAgent?, agentId?, ownerProfileSlug?,
   * episodeId?, parentId?, limit?, offset? }.
   */
  async workReady(options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {
      limit: opts.limit === undefined ? 50 : opts.limit,
      offset: opts.offset === undefined ? 0 : opts.offset,
    };
    for (const name of ["project", "kind"]) {
      if (opts[name]) params[name] = opts[name];
    }
    for (const [camel, snake] of [
      ["assigneeAgent", "assignee_agent"], ["agentId", "agent_id"],
      ["ownerProfileSlug", "owner_profile_slug"], ["episodeId", "episode_id"],
    ]) {
      const value = opts[camel] !== undefined ? opts[camel] : opts[snake];
      if (value) params[snake] = value;
    }
    const parentId = opts.parentId !== undefined ? opts.parentId : opts.parent_id;
    if (parentId !== undefined && parentId !== null) params.parent_id = parentId;
    return this.#request("GET", "/work/ready", { params });
  }

  /**
   * GET /work/tasks. options: { project?, projectId?, status?, kind?, ready?,
   * blocked?, assigneeAgent?, agentId?, ownerProfileSlug?, episodeId?,
   * parentId?, includeArchived?, limit?, offset?, order? }.
   */
  async workTasks(options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {
      limit: opts.limit === undefined ? 50 : opts.limit,
      offset: opts.offset === undefined ? 0 : opts.offset,
      order: opts.order || "id",
    };
    for (const name of ["project", "status", "kind"]) {
      if (opts[name]) params[name] = opts[name];
    }
    for (const name of ["ready", "blocked"]) {
      if (opts[name] !== undefined && opts[name] !== null) params[name] = opts[name];
    }
    for (const [camel, snake] of [
      ["assigneeAgent", "assignee_agent"], ["agentId", "agent_id"],
      ["ownerProfileSlug", "owner_profile_slug"], ["episodeId", "episode_id"],
    ]) {
      const value = opts[camel] !== undefined ? opts[camel] : opts[snake];
      if (value) params[snake] = value;
    }
    for (const [camel, snake] of [
      ["parentId", "parent_id"], ["projectId", "project_id"],
    ]) {
      const value = opts[camel] !== undefined ? opts[camel] : opts[snake];
      if (value !== undefined && value !== null) params[snake] = value;
    }
    const archived = opts.includeArchived !== undefined
      ? opts.includeArchived : opts.include_archived;
    if (archived) params.include_archived = true;
    return this.#request("GET", "/work/tasks", { params });
  }

  /**
   * POST /work/tasks — создать задачу.
   * input: { title (required), project?, projectId?, parentId?, kind?,
   * description?, acceptance?, status?, priority?, stage?, ownerProfileSlug?,
   * assigneeAgent?, progressCurrent?, progressTotal? } (snake_case тоже).
   */
  async workTaskCreate(input = {}) {
    const opts = input && typeof input === "object" ? input : {};
    if (!opts.title) throw new TypeError("workTaskCreate: title is required");
    const body = { title: opts.title };
    for (const name of ["project", "kind", "description", "acceptance",
      "status", "priority", "stage"]) {
      if (opts[name] !== undefined && opts[name] !== null) body[name] = opts[name];
    }
    for (const [camel, snake] of [
      ["projectId", "project_id"], ["parentId", "parent_id"],
      ["ownerProfileSlug", "owner_profile_slug"],
      ["assigneeAgent", "assignee_agent"],
      ["progressCurrent", "progress_current"],
      ["progressTotal", "progress_total"],
    ]) {
      const value = opts[camel] !== undefined ? opts[camel] : opts[snake];
      if (value !== undefined && value !== null) body[snake] = value;
    }
    return this.#request("POST", "/work/tasks", { body });
  }

  /** GET /work/tasks/{id} — задача, сессии, факты и зависимости. */
  async workTask(taskId) {
    return this.#request(
      "GET", `/work/tasks/${encodeURIComponent(String(taskId))}`);
  }

  /**
   * PATCH /work/tasks/{id} — только переданные поля.
   * fields: { title?, description?, acceptance?, kind?, status?, priority?,
   * stage?, ownerProfileSlug?, assigneeAgent?, parentId? (null очищает),
   * progressCurrent?, progressTotal?, version? } (snake_case тоже).
   */
  async workTaskUpdate(taskId, fields = {}) {
    const f = fields && typeof fields === "object" ? fields : {};
    const body = {};
    for (const name of ["kind", "title", "description", "acceptance",
      "status", "priority", "stage", "version"]) {
      if (f[name] !== undefined) body[name] = f[name];
    }
    for (const [camel, snake] of [
      ["parentId", "parent_id"], ["ownerProfileSlug", "owner_profile_slug"],
      ["assigneeAgent", "assignee_agent"],
      ["progressCurrent", "progress_current"],
      ["progressTotal", "progress_total"],
    ]) {
      const value = f[camel] !== undefined ? f[camel] : f[snake];
      if (value !== undefined) body[snake] = value;
    }
    return this.#request(
      "PATCH", `/work/tasks/${encodeURIComponent(String(taskId))}`, { body });
  }

  /** DELETE /work/tasks/{id} — архивировать задачу. */
  async workTaskArchive(taskId, version = null) {
    const params = version !== null && version !== undefined ? { version } : null;
    return this.#request(
      "DELETE", `/work/tasks/${encodeURIComponent(String(taskId))}`, { params });
  }

  /** POST /work/tasks/{id}/restore — вернуть задачу из архива. */
  async workTaskRestore(taskId, version = null) {
    const options = version !== null && version !== undefined
      ? { body: { version } } : {};
    return this.#request(
      "POST", `/work/tasks/${encodeURIComponent(String(taskId))}/restore`,
      options);
  }

  /**
   * POST /work/tasks/{id}/claim — взять или продлить lease.
   * options: { agent?, ttlSeconds?/ttl_seconds?, force?, version? }.
   */
  async workClaim(taskId, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const body = { agent: opts.agent || "", force: Boolean(opts.force) };
    const ttl = opts.ttlSeconds !== undefined ? opts.ttlSeconds : opts.ttl_seconds;
    if (ttl !== undefined && ttl !== null) body.ttl_seconds = ttl;
    if (opts.version !== undefined && opts.version !== null) {
      body.version = opts.version;
    }
    return this.#request(
      "POST", `/work/tasks/${encodeURIComponent(String(taskId))}/claim`,
      { body });
  }

  /**
   * POST /work/tasks/{id}/release — освободить lease.
   * options: { agent?, force?, version? }.
   */
  async workRelease(taskId, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const body = { agent: opts.agent || "", force: Boolean(opts.force) };
    if (opts.version !== undefined && opts.version !== null) {
      body.version = opts.version;
    }
    return this.#request(
      "POST", `/work/tasks/${encodeURIComponent(String(taskId))}/release`,
      { body });
  }

  /**
   * GET /work/events. options: { taskId?, project?, projectId?, episodeId?,
   * kind?, actorId?, limit?, beforeId?, order? }.
   */
  async workEvents(options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {
      limit: opts.limit === undefined ? 100 : opts.limit,
      order: opts.order || "desc",
    };
    for (const [camel, snake] of [
      ["taskId", "task_id"], ["projectId", "project_id"],
    ]) {
      const value = opts[camel] !== undefined ? opts[camel] : opts[snake];
      if (value !== undefined && value !== null) params[snake] = value;
    }
    for (const name of ["project", "kind"]) {
      if (opts[name]) params[name] = opts[name];
    }
    for (const [camel, snake] of [
      ["episodeId", "episode_id"], ["actorId", "actor_id"],
    ]) {
      const value = opts[camel] !== undefined ? opts[camel] : opts[snake];
      if (value) params[snake] = value;
    }
    const beforeId = opts.beforeId !== undefined ? opts.beforeId : opts.before_id;
    if (beforeId !== undefined && beforeId !== null) params.before_id = beforeId;
    return this.#request("GET", "/work/events", { params });
  }

  /** GET /work/events/{id} — одно событие журнала. */
  async workEvent(eventId) {
    return this.#request(
      "GET", `/work/events/${encodeURIComponent(String(eventId))}`);
  }

  /** GET /work/tasks/{id}/events. options: { kind?, actorId?, limit?, beforeId?, order? }. */
  async workTaskEvents(taskId, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {
      limit: opts.limit === undefined ? 100 : opts.limit,
      order: opts.order || "desc",
    };
    if (opts.kind) params.kind = opts.kind;
    const actorId = opts.actorId !== undefined ? opts.actorId : opts.actor_id;
    if (actorId) params.actor_id = actorId;
    const beforeId = opts.beforeId !== undefined ? opts.beforeId : opts.before_id;
    if (beforeId !== undefined && beforeId !== null) params.before_id = beforeId;
    return this.#request(
      "GET", `/work/tasks/${encodeURIComponent(String(taskId))}/events`,
      { params });
  }

  /**
   * POST /work/tasks/{id}/events — добавить событие в журнал.
   * Вызов: workTaskEventAdd(taskId, kind, { body?, data?, episodeId?, version? })
   * или workTaskEventAdd(taskId, { kind, ... }).
   */
  async workTaskEventAdd(taskId, kindOrEvent, options = {}) {
    const opts = typeof kindOrEvent === "string"
      ? { ...(options && typeof options === "object" ? options : {}), kind: kindOrEvent }
      : (kindOrEvent && typeof kindOrEvent === "object" ? kindOrEvent : {});
    if (!opts.kind) throw new TypeError("workTaskEventAdd: kind is required");
    const body = { kind: opts.kind };
    if (opts.body !== undefined && opts.body !== null && opts.body !== "") {
      body.body = String(opts.body);
    }
    if (opts.data !== undefined && opts.data !== null) body.data = opts.data;
    const episodeId = opts.episodeId !== undefined ? opts.episodeId : opts.episode_id;
    if (episodeId) body.episode_id = episodeId;
    if (opts.version !== undefined && opts.version !== null) {
      body.version = opts.version;
    }
    return this.#request(
      "POST", `/work/tasks/${encodeURIComponent(String(taskId))}/events`,
      { body });
  }

  /**
   * Чекпоинт задачи (kind=checkpoint|progress).
   * options: { kind?, body?, data?, episodeId?, version? }.
   */
  async workCheckpoint(taskId, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    return this.workTaskEventAdd(taskId, {
      kind: opts.kind || "checkpoint",
      body: opts.body,
      data: opts.data,
      episodeId: opts.episodeId !== undefined ? opts.episodeId : opts.episode_id,
      version: opts.version,
    });
  }

  /** GET /work/tasks/{id}/dependencies — рёбра зависимостей. */
  async workDependencies(taskId) {
    return this.#request(
      "GET", `/work/tasks/${encodeURIComponent(String(taskId))}/dependencies`);
  }

  /** POST /work/tasks/{id}/dependencies — добавить связь. */
  async workDependencyAdd(taskId, dependsOn, relation = "blocks") {
    return this.#request(
      "POST", `/work/tasks/${encodeURIComponent(String(taskId))}/dependencies`,
      { body: { depends_on: dependsOn, relation } });
  }

  /** DELETE /work/tasks/{id}/dependencies/{dependsOnId}?relation=. */
  async workDependencyRemove(taskId, dependsOnId, relation = "blocks") {
    return this.#request(
      "DELETE",
      `/work/tasks/${encodeURIComponent(String(taskId))}/dependencies/${encodeURIComponent(String(dependsOnId))}`,
      { params: { relation } });
  }

  /** GET /work/tasks/{id}/sessions — сессии задачи. */
  async workTaskSessions(taskId) {
    return this.#request(
      "GET", `/work/tasks/${encodeURIComponent(String(taskId))}/sessions`);
  }

  /**
   * POST /work/tasks/{id}/sessions — связать сессию с задачей.
   * options: { role?, agentId?, title?, version? }.
   */
  async workLinkSession(taskId, episodeId, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const body = { episode_id: episodeId, role: opts.role || "primary" };
    const agentId = opts.agentId !== undefined ? opts.agentId : opts.agent_id;
    if (agentId) body.agent_id = agentId;
    if (opts.title) body.title = opts.title;
    if (opts.version !== undefined && opts.version !== null) {
      body.version = opts.version;
    }
    return this.#request(
      "POST", `/work/tasks/${encodeURIComponent(String(taskId))}/sessions`,
      { body });
  }

  /** DELETE /work/tasks/{id}/sessions/{episodeId}. */
  async workUnlinkSession(taskId, episodeId, version = null) {
    const params = version !== null && version !== undefined ? { version } : null;
    return this.#request(
      "DELETE",
      `/work/tasks/${encodeURIComponent(String(taskId))}/sessions/${encodeURIComponent(String(episodeId))}`,
      { params });
  }

  /** GET /work/tasks/{id}/facts — связанные факты. */
  async workTaskFacts(taskId) {
    return this.#request(
      "GET", `/work/tasks/${encodeURIComponent(String(taskId))}/facts`);
  }

  /** POST /work/tasks/{id}/facts — связать факт с задачей. */
  async workTaskFactLink(taskId, factId) {
    return this.#request(
      "POST", `/work/tasks/${encodeURIComponent(String(taskId))}/facts`,
      { body: { fact_id: factId } });
  }

  /** DELETE /work/tasks/{id}/facts/{factId}. */
  async workTaskFactUnlink(taskId, factId) {
    return this.#request(
      "DELETE",
      `/work/tasks/${encodeURIComponent(String(taskId))}/facts/${encodeURIComponent(String(factId))}`);
  }

  /** GET /work/sessions. options: { agentId?, status?, limit?, offset? }. */
  async workSessions(options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const params = {
      limit: opts.limit === undefined ? 50 : opts.limit,
      offset: opts.offset === undefined ? 0 : opts.offset,
    };
    const agentId = opts.agentId !== undefined ? opts.agentId : opts.agent_id;
    if (agentId) params.agent_id = agentId;
    if (opts.status) params.status = opts.status;
    return this.#request("GET", "/work/sessions", { params });
  }

  /** POST /work/sessions — создать карточку сессии. options: { agentId?, title?, status? }. */
  async workSessionCreate(episodeId, options = {}) {
    const opts = options && typeof options === "object" ? options : {};
    const body = { episode_id: episodeId, status: opts.status || "active" };
    const agentId = opts.agentId !== undefined ? opts.agentId : opts.agent_id;
    if (agentId) body.agent_id = agentId;
    if (opts.title) body.title = opts.title;
    return this.#request("POST", "/work/sessions", { body });
  }

  /** GET /work/sessions/{episodeId}. */
  async workSession(episodeId) {
    return this.#request(
      "GET", `/work/sessions/${encodeURIComponent(String(episodeId))}`);
  }

  /** PATCH /work/sessions/{episodeId} — agentId, title, status. */
  async workSessionUpdate(episodeId, fields = {}) {
    const f = fields && typeof fields === "object" ? fields : {};
    const body = {};
    const agentId = f.agentId !== undefined ? f.agentId : f.agent_id;
    if (agentId !== undefined && agentId !== null) body.agent_id = agentId;
    for (const name of ["title", "status"]) {
      if (f[name] !== undefined && f[name] !== null) body[name] = f[name];
    }
    return this.#request(
      "PATCH", `/work/sessions/${encodeURIComponent(String(episodeId))}`,
      { body });
  }

  /** GET /work/events/{id}/facts — факты, связанные с событием. */
  async workEventFacts(eventId) {
    return this.#request(
      "GET", `/work/events/${encodeURIComponent(String(eventId))}/facts`);
  }

  /** POST /work/events/{id}/facts — связать факт с событием. */
  async workEventFactLink(eventId, factId) {
    return this.#request(
      "POST", `/work/events/${encodeURIComponent(String(eventId))}/facts`,
      { body: { fact_id: factId } });
  }

  /** DELETE /work/events/{id}/facts/{factId}. */
  async workEventFactUnlink(eventId, factId) {
    return this.#request(
      "DELETE",
      `/work/events/${encodeURIComponent(String(eventId))}/facts/${encodeURIComponent(String(factId))}`);
  }
}

// snake_case-алиасы, совпадающие с именами методов Python SDK.
const SNAKE_ALIASES = {
  remember_bulk: "rememberBulk",
  get_extraction_policy: "getExtractionPolicy",
  fact_history: "factHistory",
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
  profile_slot_get: "profileSlotGet",
  profile_slot_set: "profileSlotSet",
  profile_slot_delete: "profileSlotDelete",
  profile_list: "profileList",
  profile_get: "profileGet",
  profile_clear: "profileClear",
  timeline_add: "timelineAdd",
  timeline_list: "timelineList",
  timeline_get: "timelineGet",
  timeline_update: "timelineUpdate",
  timeline_delete: "timelineDelete",
  memfs_tree: "memfsTree",
  memfs_read: "memfsRead",
  memfs_write: "memfsWrite",
  memfs_delete: "memfsDelete",
  memfs_history: "memfsHistory",
  memfs_diff: "memfsDiff",
  memfs_rollback: "memfsRollback",
  memfs_search: "memfsSearch",
  memfs_export: "memfsExport",
  memfs_import: "memfsImport",
  list_tenants: "listTenants",
  get_platform_policy: "getPlatformPolicy",
  list_platform_policy_versions: "listPlatformPolicyVersions",
  put_platform_policy: "putPlatformPolicy",
  create_tenant: "createTenant",
  update_tenant: "updateTenant",
  create_token: "createToken",
  list_tokens: "listTokens",
  revoke_token: "revokeToken",
  list_teams: "listTeams",
  create_team: "createTeam",
  get_team: "getTeam",
  update_team: "updateTeam",
  list_profiles: "listProfiles",
  create_profile: "createProfile",
  update_profile: "updateProfile",
  list_team_members: "listTeamMembers",
  add_team_member: "addTeamMember",
  update_team_member: "updateTeamMember",
  remove_team_member: "removeTeamMember",
  work_stats: "workStats",
  work_projects: "workProjects",
  work_project_create: "workProjectCreate",
  work_project: "workProject",
  work_project_update: "workProjectUpdate",
  work_project_archive: "workProjectArchive",
  work_project_events: "workProjectEvents",
  work_ready: "workReady",
  work_tasks: "workTasks",
  work_task_create: "workTaskCreate",
  work_task: "workTask",
  work_task_update: "workTaskUpdate",
  work_task_archive: "workTaskArchive",
  work_task_restore: "workTaskRestore",
  work_claim: "workClaim",
  work_release: "workRelease",
  work_events: "workEvents",
  work_event: "workEvent",
  work_task_events: "workTaskEvents",
  work_task_event_add: "workTaskEventAdd",
  work_checkpoint: "workCheckpoint",
  work_dependencies: "workDependencies",
  work_dependency_add: "workDependencyAdd",
  work_dependency_remove: "workDependencyRemove",
  work_task_sessions: "workTaskSessions",
  work_link_session: "workLinkSession",
  work_unlink_session: "workUnlinkSession",
  work_task_facts: "workTaskFacts",
  work_task_fact_link: "workTaskFactLink",
  work_task_fact_unlink: "workTaskFactUnlink",
  work_sessions: "workSessions",
  work_session_create: "workSessionCreate",
  work_session: "workSession",
  work_session_update: "workSessionUpdate",
  work_event_facts: "workEventFacts",
  work_event_fact_link: "workEventFactLink",
  work_event_fact_unlink: "workEventFactUnlink",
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
