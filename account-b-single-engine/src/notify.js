// 微信推送模块 — 基于 PushPlus（pushplus.plus）
// token 从环境变量 PUSHPLUS_TOKEN 读取（已写入 .env，不写死在此处）。
// 用途：交易/风控关键事件发生时，调用 push(title, content) 推送到用户微信。
// 复用项目自带的零依赖 .env 加载器（与 config.js 一致）
import './config.js';

const TOKEN = process.env.PUSHPLUS_TOKEN || '';
const ENDPOINT = 'https://www.pushplus.plus/send';

// 是否在内存里屏蔽推送（极端情况下防刷屏）
let disabled = false;
export function setPushEnabled(on) { disabled = !on; }

/**
 * 推送一条消息到微信（PushPlus）
 * @param {string} title 标题（建议简短）
 * @param {string} content 正文，支持 HTML（PushPlus 默认 content-type=html）
 * @param {object} [opts]
 * @param {string} [opts.level] 等级: 'info'|'warn'|'error' 仅用于本地日志标记
 * @returns {Promise<{ok:boolean, raw?:any, err?:string}>}
 */
export async function push(title, content = '', { level = 'info' } = {}) {
  const tag = level === 'error' ? '❌' : level === 'warn' ? '⚠️' : 'ℹ️';
  if (!TOKEN) {
    console.log(`[PUSH ${tag}] (未配置 token，仅本地打印) ${title}`);
    if (content) console.log(content);
    return { ok: false, err: 'no-token' };
  }
  if (disabled) {
    console.log(`[PUSH ${tag}] (已禁用，跳过) ${title}`);
    return { ok: false, err: 'disabled' };
  }
  try {
    const body = JSON.stringify({
      token: TOKEN,
      title: `${tag} ${title}`,
      content: content || title,
      topic: process.env.PUSHPLUS_TOPIC || '',   // 留空则推默认
      template: 'html',
    });
    const r = await fetch(ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body,
    });
    const data = await r.json();
    if (data.code === 200) {
      console.log(`[PUSH ✓] 已推送: ${title}`);
      return { ok: true, raw: data };
    }
    console.warn(`[PUSH ✗] PushPlus 返回: ${JSON.stringify(data)}`);
    return { ok: false, raw: data };
  } catch (e) {
    console.warn(`[PUSH ✗] 网络错误: ${e.message}`);
    return { ok: false, err: e.message };
  }
}

export default push;
