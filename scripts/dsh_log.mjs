#!/usr/bin/env node
/* 读 .dsh（DeepSeek Harness）会话日志 —— `trellis mem` 的盲区补丁。
 *
 * 为什么需要：`trellis mem` 只索引 claude / codex / opencode / pi / zcode 的
 * 会话存储，**不含 `~/.dsh/sessions/`**。实证（2026-10-14）：
 *   $ trellis mem list --limit 60 --platform all | grep 727c74e8   # 无
 *   $ trellis mem search "审计 Gaussian simulator"                  # no matches
 * 而 2026-10-10 那批高斯审计（4 个并行子代理）恰恰只存在于 .dsh。
 * 本仓库的审计/验证类会话经常跑在 .dsh 下，所以这个读取器是常态需求。
 *
 * 坑：`.dsh/sessions/<id>/session.v4.jsonl.zstd` 是**多帧拼接** zstd，
 * 不是单个 zstd 流。标准 `ZstdDecompressor().decompress()` / Python
 * `zstandard` 一次只能出第一帧（那帧只有 223 字节的 session 头），
 * 表现为"文件 41 KB，解出来 1 行"。必须按 magic 切帧逐帧解。
 * 用 Node 内置 node:zlib（>= 22.15 有 zstdDecompressSync）—— 零依赖，
 * 与 tests/probe_env.mjs 的工具链风格一致；不为此新增 Python 依赖。
 *
 * 用法：
 *   node scripts/dsh_log.mjs list [--project <cwd 子串>]
 *   node scripts/dsh_log.mjs extract <session-id|文件路径> [--grep KW] [--limit N] [--max-chars N] [--json]
 *   node scripts/dsh_log.mjs --self-check
 *
 * session-id 可以给前缀（`727c74e8` 即可），或直接给 .zstd 文件路径。
 */
"use strict";

import { mkdtempSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { zstdCompressSync, zstdDecompressSync } from "node:zlib";

const SESSIONS = join(homedir(), ".dsh", "sessions");
const MAGIC = Buffer.from([0x28, 0xb5, 0x2f, 0xfd]);

/** 逐帧解一个多帧 zstd 文件。帧边界靠 magic 扫描，坏帧跳过不致命。 */
export function decodeFrames(path) {
  const buf = readFileSync(path);
  const cuts = [];
  for (let i = 0; i <= buf.length - 4; i++) {
    if (buf.compare(MAGIC, 0, 4, i, i + 4) === 0) cuts.push(i);
  }
  cuts.push(buf.length);
  const parts = [];
  for (let k = 0; k < cuts.length - 1; k++) {
    try {
      parts.push(zstdDecompressSync(buf.subarray(cuts[k], cuts[k + 1])).toString("utf8"));
    } catch {
      /* 坏帧跳过：宁可少几行，也不要整个读取失败 */
    }
  }
  return parts.join("");
}

/** 一行 JSON → 对话文本。返回 null 表示这行不是对话内容。 */
function turn(line) {
  let o;
  try {
    o = JSON.parse(line);
  } catch {
    return null;
  }
  const t = o.type;
  if (t !== "user/message" && t !== "assistant/message") return null;
  const d = o.data || {};
  const c = (d.message || d).content;
  const text = (Array.isArray(c) ? c : [])
    .filter((x) => x && typeof x === "object")
    .map((x) => x.text || "")
    .join("")
    .trim();
  if (!text) return null;
  // 框架注入的样板（工作区说明 / 运行时快照 / 技能清单）不是对话，滤掉
  if (/^<(system-reminder|skill_content)|^Current runtime context/.test(text)) return null;
  return { role: t === "user/message" ? "Human" : "Assistant", text, time: o.time };
}

export function turns(path) {
  return decodeFrames(path)
    .split("\n")
    .map(turn)
    .filter(Boolean);
}

/** 列出会话目录 → { id, dir, cwd, mtime, file }；非 session.v4 的版本也认。
 *
 * 目录是两层：`~/.dsh/sessions/<project-slug>/<session-id>/session.v4.jsonl.zstd`。
 */
function sessions(projectFilter) {
  const out = [];
  let projects;
  try {
    projects = readdirSync(SESSIONS);
  } catch {
    return out;
  }
  for (const pdir of projects) {
    const projDir = join(SESSIONS, pdir);
    let sessionDirs;
    try {
      sessionDirs = readdirSync(projDir);
    } catch {
      continue;
    }
    for (const sdir of sessionDirs) {
      const dir = join(projDir, sdir);
      let files;
      try {
        files = readdirSync(dir).filter((f) => /^session(\.v\d+)?\.jsonl\.zstd$/.test(f));
      } catch {
        continue;
      }
      for (const f of files) {
        const file = join(dir, f);
        let cwd = "";
        try {
          const head = decodeFrames(file).split("\n")[0];
          cwd = JSON.parse(head).cwd || "";
        } catch {
          /* 头损坏时 cwd 留空，仍列出以免彻底看不见 */
        }
        if (projectFilter && !cwd.replace(/\\/g, "/").includes(projectFilter)) continue;
        out.push({
          id: sdir.replace(/^session-/, ""),
          dir: sdir,
          cwd,
          file,
          mtime: statSync(file).mtimeMs,
        });
      }
    }
  }
  return out.sort((a, b) => b.mtime - a.mtime);
}

// ---------------------------------------------------------------- CLI
const argv = process.argv.slice(2);
const cmd = argv[0] || "list";
const flag = (name, dflt) => {
  const i = argv.indexOf("--" + name);
  return i >= 0 ? argv[i + 1] : dflt;
};
const has = (name) => argv.includes("--" + name);

// ---------------------------------------------------------------- 自检
// 多帧解码是这个脚本存在的全部理由，而它的失败模式是「静默只解一帧」。
// 用 assert 挡住它：单次解压拿 1 行，逐帧解拿全部行。
if (has("self-check")) {
  const dir = mkdtempSync(join(tmpdir(), "dsh-log-"));
  const file = join(dir, "session.v4.jsonl.zstd");
  const rows = [
    { type: "session", version: 4, cwd: "E:\\proj" },
    { type: "user/message", data: { content: [{ text: "第一句" }] } },
    { type: "user/message", data: { content: [{ text: "<system-reminder>样板" }] } },
    { type: "assistant/message", data: { message: { content: [{ text: "第二句" }] } } },
  ];
  writeFileSync(
    file,
    Buffer.concat(rows.map((o) => zstdCompressSync(Buffer.from(JSON.stringify(o) + "\n", "utf8")))),
  );

  const oneShot = zstdDecompressSync(readFileSync(file)).toString("utf8").split("\n").filter(Boolean).length;
  if (oneShot !== 1) throw new Error(`单次解压应只得到第一帧，实际 ${oneShot} 行`);

  const ts = turns(file);
  if (ts.length !== 2) throw new Error(`逐帧解应得 2 条对话（样板行需过滤），实际 ${ts.length}`);
  if (ts[0].text !== "第一句" || ts[1].role !== "Assistant") throw new Error("对话顺序/角色错");
  if (ts.filter((r) => r.text.includes("第一句")).length !== 1) throw new Error("grep 过滤失效");

  rmSync(dir, { recursive: true, force: true });
  console.log("self-check OK");
  process.exit(0);
}

if (cmd === "list") {
  const list = sessions(flag("project", ""));
  for (const s of list.slice(0, Number(flag("limit", 30)))) {
    const ts = new Date(s.mtime).toISOString().slice(0, 16).replace("T", " ");
    console.log(`${ts}  ${s.id.slice(0, 8)}  ${s.cwd}`);
  }
  console.log(`\n${list.length} session(s)`);
} else if (cmd === "extract") {
  const key = argv[1];
  if (!key) {
    console.error("usage: dsh_log.mjs extract <session-id-prefix|file>");
    process.exit(2);
  }
  const target = key.endsWith(".zstd") ? key : sessions().find((s) => s.id.startsWith(key))?.file;
  if (!target) {
    console.error(`no session matching '${key}'`);
    process.exit(1);
  }
  const greps = (flag("grep", "") || "").split(/\s+/).filter(Boolean);
  const maxChars = Number(flag("max-chars", 0));
  let rows = turns(target);
  if (greps.length) rows = rows.filter((r) => greps.every((g) => r.text.includes(g)));
  rows = rows.slice(0, Number(flag("limit", rows.length)));
  let used = 0;
  for (const r of rows) {
    if (maxChars && used >= maxChars) break;
    const text = maxChars ? r.text.slice(0, maxChars - used) : r.text;
    used += text.length;
    console.log(has("json") ? JSON.stringify({ ...r, text }) : `## ${r.role}\n\n${text}\n`);
  }
} else {
  console.error("usage: dsh_log.mjs list|extract ...");
  process.exit(2);
}
