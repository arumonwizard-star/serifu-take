// 台本が無いとき：文字起こしから、同じセリフを集めて「自動台本」を作る
import { stripCues, NG_RE } from './organize.js';

const norm = (s) => (s || '').normalize('NFKC').toLowerCase().replace(/[\s、。，．,.！？!?…・「」『』（）()ー〜~]/g, '');
const grams = (s) => { const g = new Map(); for (let i = 0; i < s.length - 1; i++) { const k = s.slice(i, i + 2); g.set(k, (g.get(k) || 0) + 1); } if (s.length === 1) g.set(s, 1); return g; };
function dice(a, b) {
  if (!a.size || !b.size) return 0;
  let inter = 0, ta = 0, tb = 0;
  for (const v of a.values()) ta += v;
  for (const v of b.values()) tb += v;
  for (const [k, v] of a) if (b.has(k)) inter += Math.min(v, b.get(k));
  return 2 * inter / (ta + tb);
}

export function sentencesOf(segs) {
  const out = [];
  for (const sg of stripCues(segs)) {
    const parts = (sg.text || '').split(/(?<=[。！？!?])/).map(x => x.trim()).filter(Boolean);
    const n = parts.length || 1;
    (parts.length ? parts : [sg.text || '']).forEach((t, i) => {
      out.push({ text: t, start: sg.start + (sg.end - sg.start) * i / n, end: sg.start + (sg.end - sg.start) * (i + 1) / n });
    });
  }
  return out;
}

// 戻り値：Scene の配列（parseScript と同じ形）
export function buildAutoScript(groups, transcripts, autoCuts) {
  const items = [];
  groups.forEach((g, gi) => {
    const segs = transcripts[g.rep];
    if (!segs || !segs.length) return;
    let list = sentencesOf(segs);
    // NG の合図以降は使わない
    const ng = list.findIndex(s => NG_RE.test(s.text));
    if (ng >= 0) list = list.slice(0, ng);
    list = list.filter(s => norm(s.text).length >= 2);
    list.forEach((s, i) => items.push({ gi, pos: list.length > 1 ? i / (list.length - 1) : 0, text: s.text, n: norm(s.text), g: grams(norm(s.text)) }));
  });
  const clusters = [];
  for (const it of items) {
    let best = null, bs = 0;
    for (const c of clusters) {
      if (c.groups.has(it.gi)) continue;
      const s = Math.max(dice(it.g, c.rep.g), c.members.some(m => m.n.length >= 4 && it.n.length >= 4 && (m.n.includes(it.n) || it.n.includes(m.n))) ? 0.7 : 0);
      if (s > bs) { bs = s; best = c; }
    }
    if (best && bs >= 0.5) { best.members.push(it); best.groups.add(it.gi); }
    else clusters.push({ members: [it], groups: new Set([it.gi]), rep: it });
  }
  // 代表の文：他と一番近いもの
  for (const c of clusters) {
    let bm = c.members[0], bsum = -1;
    for (const m of c.members) {
      let s = 0; for (const o of c.members) s += dice(m.g, o.g);
      if (s > bsum) { bsum = s; bm = m; }
    }
    c.rep = bm;
    c.order = c.members.reduce((a, m) => a + m.pos, 0) / c.members.length;
    c.first = Math.min(...c.members.map(m => m.gi));
  }
  // 並び：最初のテイクの流れを基準に、他のテイクだけのものは位置で差し込む
  clusters.sort((a, b) => a.order - b.order || a.first - b.first);
  const lines = clusters.map((c, i) => {
    let t = c.rep.text.trim();
    if (!/[。！？!?]$/.test(t)) t += '。';
    return { id: 'S1L' + (i + 1), role: '', text: t, raw: t, cuts: autoCuts ? autoCuts(t) : [], auto: true };
  });
  return lines.length ? [{ id: 'S1', name: '自動台本', lines }] : [];
}
