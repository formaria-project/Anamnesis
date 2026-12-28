/**
 * Коннекторы Anamnesis для JavaScript (Node 18+, без зависимостей).
 *
 * Два независимых сценария:
 *
 *  - `CodeRepoConnector` — собрать исходники каталога и отправить их одним
 *    запросом `POST /code/index` (`client.codeIndex(...)`).
 *  - `MemoryDirectoryConnector` — разбить markdown/text-документы на чанки
 *    и записать их в память батчами через `client.rememberBulk(...)`.
 *
 * Правила безопасности (одинаковые у обоих коннекторов):
 *  - не обходятся каталоги `.git`, `node_modules`, `vendor`, `.venv`, `venv`,
 *    `dist`, `build`, `__pycache__`, `target`;
 *  - симлинки (на файлы и каталоги) пропускаются;
 *  - секретные пути пропускаются: `.env`, любые `.env.*` кроме `*.example` /
 *    `*.sample` / `*.template`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`
 *    (а также `id_ecdsa*`, `id_dsa*`), `credentials.json`, `secrets.json`,
 *    `.npmrc`, `.pypirc`, `.netrc`, `.git-credentials`, всё внутри `.ssh/`
 *    и `.aws/credentials`;
 *  - бинарные файлы (с байтом NUL) и нечитаемые файлы пропускаются;
 *  - текст декодируется как UTF-8 с заменой ошибочных байтов.
 *
 * Ограничения:
 *  - `CodeRepoConnector.sync()` отправляет ровно один запрос. Если
 *    подходящих файлов больше `maxFiles`, `collect()`/`sync()` бросают Error
 *    до обращения к сети — индекс не меняется. Для больших деревьев есть
 *    явный `syncBatched(client, prune = false)`; с `prune=true` и несколькими
 *    батчами он отказывается работать (ранний батч удалил бы из индекса
 *    файлы, которые ещё не отправлены).
 *  - `MemoryDirectoryConnector` режет текст без перекрытия: по абзацам,
 *    длинный абзац — по строкам, слишком длинную строку — жёстко по
 *    `maxChars`. Длина считается в единицах UTF-16 (`String.length`); при
 *    жёстком делении суррогатная пара не разрывается (кроме maxChars = 1).
 *  - Сетевых ретраев и параллельных запросов нет; ошибки клиента
 *    (`AnamnesisError`) пробрасываются вызывающему.
 */

import { statSync } from "node:fs";
import { lstat, readdir, readFile } from "node:fs/promises";
import path from "node:path";

export const DEFAULT_EXTENSIONS = Object.freeze([
  "py", "js", "jsx", "mjs", "cjs", "ts", "tsx", "go", "rs", "java",
  "c", "h", "cc", "cpp", "cxx", "hpp", "hh", "cs", "kt", "kts", "rb",
  "php", "swift", "sql", "sh", "bash", "zsh", "json", "yml", "yaml", "md",
]);

export const IGNORED_DIRS = Object.freeze(new Set([
  ".git", "node_modules", "vendor", ".venv", "venv", "dist", "build",
  "__pycache__", "target",
]));

const SAFE_ENV_SUFFIXES = new Set(["example", "sample", "template"]);
const SECRET_NAMES = new Set([
  "credentials.json", "secrets.json", ".npmrc", ".pypirc", ".netrc",
  ".git-credentials",
]);
const SECRET_PREFIXES = ["id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"];

function compareStrings(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

/**
 * True, если относительный путь похож на секрет (проверяются компоненты
 * каталогов `.ssh`, пара `.aws/credentials` и имя файла).
 */
export function isSecretPath(relPath) {
  const raw = String(relPath ?? "").replace(/\\/g, "/");
  const parts = raw.split("/").filter((part) => part !== "" && part !== ".");
  if (parts.length === 0) return false;
  const lowered = parts.map((part) => part.toLowerCase());
  if (lowered.includes(".ssh")) return true;
  for (let index = 0; index < lowered.length - 1; index += 1) {
    if (lowered[index] === ".aws" && lowered[index + 1] === "credentials") return true;
  }
  const name = lowered[lowered.length - 1];
  if (name === ".env") return true;
  if (name.startsWith(".env.")) {
    // Разрешены только шаблоны вроде .env.example / .env.local.example.
    const last = name.slice(".env.".length).split(".").pop();
    if (!SAFE_ENV_SUFFIXES.has(last)) return true;
  }
  if (SECRET_NAMES.has(name)) return true;
  if (SECRET_PREFIXES.some((prefix) => name.startsWith(prefix))) return true;
  if (name.endsWith(".pem") || name.endsWith(".key")) return true;
  return false;
}

function globToRegExp(glob) {
  let out = "^";
  for (let index = 0; index < glob.length; index += 1) {
    const ch = glob[index];
    if (ch === "*") {
      out += ".*";
    } else if (ch === "?") {
      out += ".";
    } else if (ch === "[") {
      const end = glob.indexOf("]", index + 1);
      if (end === -1) {
        out += "\\[";
      } else {
        let cls = glob.slice(index + 1, end);
        if (cls.startsWith("!")) cls = "^" + cls.slice(1);
        out += "[" + cls.replace(/\\/g, "\\\\") + "]";
        index = end;
      }
    } else {
      out += ch.replace(/[.+^${}()|[\]\\]/g, "\\$&");
    }
  }
  return new RegExp(out + "$");
}

function normalizeExtensions(extensions, fallback) {
  let raw;
  if (extensions === null || extensions === undefined) raw = fallback;
  else if (typeof extensions === "string") raw = [extensions];
  else raw = Array.from(extensions);
  const result = new Set();
  for (const extension of raw) {
    let value = String(extension).trim().toLowerCase();
    if (value.startsWith(".")) value = value.slice(1);
    result.add(value);
  }
  return result;
}

function normalizeExcludes(excludes) {
  if (excludes === null || excludes === undefined) return [];
  const raw = typeof excludes === "string" ? [excludes] : Array.from(excludes);
  const patterns = [];
  for (const item of raw) {
    let pattern = String(item).replace(/\\/g, "/").trim();
    while (pattern.startsWith("./")) pattern = pattern.slice(2);
    pattern = pattern.replace(/^\/+|\/+$/g, "");
    if (pattern) patterns.push(pattern);
  }
  return patterns;
}

function matchesExcludes(relPosix, name, isDir, excludes) {
  for (const pattern of excludes) {
    if (!pattern.includes("/")) {
      if (name === pattern || globToRegExp(pattern).test(name)) return true;
    } else if (relPosix === pattern || globToRegExp(pattern).test(relPosix)) {
      return true;
    } else if (isDir && relPosix.startsWith(pattern + "/")) {
      return true;
    }
  }
  return false;
}

function assertDirectorySync(root) {
  const resolved = path.resolve(String(root));
  let info;
  try {
    info = statSync(resolved);
  } catch {
    throw new Error(`root is not a directory: ${root}`);
  }
  if (!info.isDirectory()) throw new Error(`root is not a directory: ${root}`);
  return resolved;
}

async function scanFiles(root, extensions, excludes, maxFileBytes) {
  const found = [];
  async function walk(absDir, relPrefix) {
    let entries;
    try {
      entries = await readdir(absDir, { withFileTypes: true });
    } catch {
      return;
    }
    entries.sort((a, b) => compareStrings(a.name, b.name));
    for (const entry of entries) {
      const { name } = entry;
      const rel = relPrefix ? `${relPrefix}/${name}` : name;
      const abs = path.join(absDir, name);
      if (entry.isSymbolicLink()) continue;
      if (entry.isDirectory()) {
        if (IGNORED_DIRS.has(name)) continue;
        if (isSecretPath(rel)) continue;
        if (matchesExcludes(rel, name, true, excludes)) continue;
        await walk(abs, rel);
        continue;
      }
      if (!entry.isFile()) continue;
      if (isSecretPath(rel)) continue;
      if (matchesExcludes(rel, name, false, excludes)) continue;
      const ext = path.extname(name).slice(1).toLowerCase();
      if (!extensions.has(ext)) continue;
      if (maxFileBytes !== null) {
        let info;
        try {
          info = await lstat(abs);
        } catch {
          continue;
        }
        if (!info.isFile() || info.isSymbolicLink() || info.size > maxFileBytes) continue;
      }
      found.push({ path: rel, abs });
    }
  }
  await walk(root, "");
  found.sort((a, b) => compareStrings(a.path, b.path));
  return found;
}

async function readTextFile(absPath, maxFileBytes = null) {
  try {
    if (maxFileBytes !== null) {
      const info = await lstat(absPath);
      if (!info.isFile() || info.isSymbolicLink() || info.size > maxFileBytes) return null;
    }
    const buffer = await readFile(absPath);
    if (buffer.includes(0)) return null;
    return buffer.toString("utf8");
  } catch {
    return null;
  }
}

function validatePositiveInteger(value, name) {
  if (!Number.isInteger(value) || value < 1) {
    throw new RangeError(`${name} must be a positive integer`);
  }
  return value;
}

function validateMaxChars(maxChars) {
  if (!Number.isInteger(maxChars) || maxChars < 1) {
    throw new RangeError("maxChars must be a positive integer");
  }
  return maxChars;
}

// --- CodeRepoConnector -----------------------------------------------------

/**
 * Собрать исходники каталога для `POST /code/index`.
 *
 * new CodeRepoConnector(root, {
 *   repo, extensions, maxFileBytes = 262144, maxFiles = 2000,
 *   excludes, batchFiles = 100,
 * })
 * или позиционно, как в Python:
 * new CodeRepoConnector(root, repo, extensions, maxFileBytes, maxFiles,
 *                       excludes, batchFiles)
 */
export class CodeRepoConnector {
  constructor(root, repoOrOptions = {}, ...rest) {
    let options;
    if (typeof repoOrOptions === "string" || repoOrOptions === null) {
      options = {
        repo: repoOrOptions,
        extensions: rest[0],
        maxFileBytes: rest[1],
        maxFiles: rest[2],
        excludes: rest[3],
        batchFiles: rest[4],
      };
    } else {
      options = repoOrOptions || {};
    }
    const {
      repo = null,
      extensions = null,
      maxFileBytes = 262144,
      maxFiles = 2000,
      excludes = null,
      batchFiles = 100,
    } = options;
    this.root = assertDirectorySync(root);
    this.repo = repo ? String(repo) : (path.basename(this.root) || "repo");
    this.extensions = normalizeExtensions(extensions, DEFAULT_EXTENSIONS);
    this.excludes = normalizeExcludes(excludes);
    if (!Number.isInteger(maxFileBytes) || maxFileBytes < 0) {
      throw new RangeError("maxFileBytes must be an integer >= 0");
    }
    this.maxFileBytes = maxFileBytes;
    this.maxFiles = validatePositiveInteger(maxFiles, "maxFiles");
    this.batchFiles = validatePositiveInteger(batchFiles, "batchFiles");
  }

  /** @returns {Promise<Array<{path: string, text: string}>>} отсортировано по path. */
  async collect() {
    const candidates = await scanFiles(
      this.root, this.extensions, this.excludes, this.maxFileBytes,
    );
    const files = [];
    for (const candidate of candidates) {
      // eslint-disable-next-line no-await-in-loop
      const text = await readTextFile(candidate.abs, this.maxFileBytes);
      if (text === null) continue;
      files.push({ path: candidate.path, text });
      if (files.length > this.maxFiles) {
        throw new Error(
          `too many files to index: more than maxFiles=${this.maxFiles}; `
          + "narrow the repository or raise maxFiles "
          + "(syncBatched(client, false) can send large trees in batches)",
        );
      }
    }
    return files;
  }

  /** Тело запроса /code/index: { repo, files, prune }. */
  async payload(prune = true) {
    return { repo: this.repo, files: await this.collect(), prune: Boolean(prune) };
  }

  /**
   * Отправить ровно один POST /code/index.
   * При числе файлов больше maxFiles бросает Error до запроса.
   */
  async sync(client, prune = true) {
    const files = await this.collect();
    const [method, thisArg] = resolveClientMethod(client, "codeIndex", "code_index");
    return method.call(thisArg, this.repo, files, Boolean(prune));
  }

  /**
   * Необязательный вариант для больших деревьев: батчи по batchFiles.
   * Возвращает массив ответов /code/index.
   * С prune=true допустим только один батч (или пустой набор файлов для
   * очистки индекса); при нескольких батчах бросает Error до запросов.
   */
  async syncBatched(client, prune = false) {
    const files = await this.collect();
    const [method, thisArg] = resolveClientMethod(client, "codeIndex", "code_index");
    const batches = [];
    for (let index = 0; index < files.length; index += this.batchFiles) {
      batches.push(files.slice(index, index + this.batchFiles));
    }
    if (prune && batches.length > 1) {
      throw new Error(
        "prune=true is unsafe with several batches: an early batch would "
        + "prune files indexed by later batches; use prune=false or sync()",
      );
    }
    if (batches.length === 0) {
      if (prune) return [await method.call(thisArg, this.repo, [], true)];
      return [];
    }
    const results = [];
    for (const batch of batches) {
      // eslint-disable-next-line no-await-in-loop
      results.push(await method.call(thisArg, this.repo, batch, Boolean(prune)));
    }
    return results;
  }
}

function resolveClientMethod(client, camelName, snakeName) {
  if (client && typeof client[camelName] === "function") {
    return [client[camelName], client];
  }
  if (client && typeof client[snakeName] === "function") {
    return [client[snakeName], client];
  }
  throw new TypeError(`client must provide ${camelName}() or ${snakeName}()`);
}

// --- MemoryDirectoryConnector ----------------------------------------------

function hardSplitLine(line, maxChars) {
  const pieces = [];
  let start = 0;
  while (start < line.length) {
    let end = Math.min(start + maxChars, line.length);
    if (end < line.length) {
      const code = line.charCodeAt(end - 1);
      // Не разрываем суррогатную пару, если есть место для целого символа.
      if (code >= 0xd800 && code <= 0xdbff) end -= 1;
      if (end <= start) end = Math.min(start + maxChars, line.length);
    }
    pieces.push(line.slice(start, end));
    start = end;
  }
  return pieces;
}

function chunkTextWithLines(text, maxChars) {
  validateMaxChars(maxChars);
  if (typeof text !== "string") throw new TypeError("text must be a string");
  if (!text) return [];
  const normalized = text.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  const lines = normalized.split("\n");

  const units = [];
  let paragraph = [];
  const flushParagraph = () => {
    if (paragraph.length === 0) return;
    const joined = paragraph.map((entry) => entry.line).join("\n");
    if (joined.length <= maxChars) {
      units.push({ line: paragraph[0].no, sep: "\n\n", text: joined });
    } else {
      paragraph.forEach((entry, index) => {
        const sep = index === 0 ? "\n\n" : "\n";
        if (entry.line.length <= maxChars) {
          units.push({ line: entry.no, sep, text: entry.line });
        } else {
          hardSplitLine(entry.line, maxChars).forEach((piece, pieceIndex) => {
            units.push({
              line: entry.no,
              sep: pieceIndex === 0 ? sep : "",
              text: piece,
            });
          });
        }
      });
    }
    paragraph = [];
  };

  lines.forEach((line, index) => {
    if (line.trim() === "") flushParagraph();
    else paragraph.push({ no: index + 1, line });
  });
  flushParagraph();

  const chunks = [];
  let current = "";
  let currentLine = 0;
  for (const unit of units) {
    if (!unit.text) continue;
    if (!current) {
      current = unit.text;
      currentLine = unit.line;
      continue;
    }
    const candidate = current + unit.sep + unit.text;
    if (candidate.length <= maxChars) {
      current = candidate;
    } else {
      const flushed = current.trimEnd();
      if (flushed) chunks.push({ text: flushed, line: currentLine });
      current = unit.text;
      currentLine = unit.line;
    }
  }
  const flushed = current.trimEnd();
  if (flushed) chunks.push({ text: flushed, line: currentLine });
  return chunks;
}

/**
 * Разбить текст на чанки длиной не более maxChars (без перекрытия).
 * Возвращает массив строк. Пустые/пробельные чанки не возвращаются.
 */
export function chunkText(text, maxChars = 1800) {
  return chunkTextWithLines(text, maxChars).map((chunk) => chunk.text);
}

/**
 * Записать markdown/text-файлы каталога в память Anamnesis чанками.
 *
 * new MemoryDirectoryConnector(client, root, {
 *   topic = "docs", extensions = [".md", ".txt"], maxChars = 1800,
 *   source = "connector-files", batchSize = 100, kind = "document",
 * })
 * или позиционно, как в Python:
 * new MemoryDirectoryConnector(client, root, topic, extensions, maxChars,
 *                              source, batchSize, kind)
 *
 * Каждый чанк отправляется как { text, topic, kind, source, source_path,
 * source_line }; source_path — относительный posix-путь, source_line —
 * 1-based номер строки начала чанка. Секретные пути, игнорируемые каталоги,
 * симлинки, бинарные (NUL) и пустые файлы пропускаются.
 */
export class MemoryDirectoryConnector {
  constructor(client, root, options = {}, ...rest) {
    let opts;
    if (typeof options === "string") {
      opts = {
        topic: options,
        extensions: rest[0],
        maxChars: rest[1],
        source: rest[2],
        batchSize: rest[3],
        kind: rest[4],
      };
    } else {
      opts = options || {};
    }
    const {
      topic = "docs",
      extensions = [".md", ".txt"],
      maxChars = 1800,
      source = "connector-files",
      batchSize = 100,
      kind = "document",
    } = opts;
    this.client = client;
    this.root = assertDirectorySync(root);
    this.topic = topic;
    this.extensions = normalizeExtensions(extensions, [".md", ".txt"]);
    validateMaxChars(maxChars);
    this.maxChars = maxChars;
    this.source = source;
    this.batchSize = validatePositiveInteger(batchSize, "batchSize");
    this.kind = kind;
  }

  /** Собрать элементы для remember_bulk без обращения к сети. */
  async collect() {
    const candidates = await scanFiles(this.root, this.extensions, [], null);
    const items = [];
    for (const candidate of candidates) {
      // eslint-disable-next-line no-await-in-loop
      const text = await readTextFile(candidate.abs);
      if (text === null || text.trim() === "") continue;
      for (const chunk of chunkTextWithLines(text, this.maxChars)) {
        items.push({
          text: chunk.text,
          topic: this.topic,
          kind: this.kind,
          source: this.source,
          source_path: candidate.path.slice(0, 512),
          source_line: chunk.line,
        });
      }
    }
    return items;
  }

  /**
   * Собрать чанки и отправить батчами; вернуть сводку:
   * { files, chunks, batches, remembered, topic, source, responses }.
   * Если чанков нет, запросы не отправляются.
   */
  async sync() {
    const items = await this.collect();
    const [method, thisArg] = resolveClientMethod(
      this.client, "rememberBulk", "remember_bulk",
    );
    const batches = [];
    for (let index = 0; index < items.length; index += this.batchSize) {
      batches.push(items.slice(index, index + this.batchSize));
    }
    const responses = [];
    let remembered = 0;
    for (const batch of batches) {
      // eslint-disable-next-line no-await-in-loop
      const response = await method.call(thisArg, batch);
      responses.push(response);
      const count = response && typeof response === "object" ? response.count : undefined;
      remembered += Number.isInteger(count) ? count : batch.length;
    }
    return {
      files: new Set(items.map((item) => item.source_path)).size,
      chunks: items.length,
      batches: batches.length,
      remembered,
      topic: this.topic,
      source: this.source,
      responses,
    };
  }
}
