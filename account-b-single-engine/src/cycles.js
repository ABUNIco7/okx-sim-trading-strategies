// 套利环定义。每个环是一串 mint，首尾相同（闭环）。
// 扫描时会对相邻两两询价，并把上一段的 outAmount 作为下一段的输入。
// amount 是首段投入（以首币种最小单位计，如 WSOL 用 lamports）。
import { TOKENS } from './tokens.js';

const m = (sym) => TOKENS[sym].mint;

export const DEFAULT_CYCLES = [
  // 双币环（经典 circular arb）
  { name: 'WSOL→USDC→WSOL',        mints: [m('WSOL'), m('USDC'), m('WSOL')],            amount: 10_000_000 },
  // 三角环（cross-pool 价差更可能出现）
  { name: 'WSOL→USDC→USDT→WSOL',   mints: [m('WSOL'), m('USDC'), m('USDT'), m('WSOL')], amount: 10_000_000 },
  { name: 'WSOL→JUP→USDC→WSOL',    mints: [m('WSOL'), m('JUP'),  m('USDC'), m('WSOL')], amount: 10_000_000 },
  { name: 'WSOL→BONK→USDC→WSOL',   mints: [m('WSOL'), m('BONK'), m('USDC'), m('WSOL')], amount: 10_000_000 },
];
