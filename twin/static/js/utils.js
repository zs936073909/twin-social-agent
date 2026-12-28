/**
 * Twin 前端通用工具：格式化、浏览器 Notification 提醒与轻提示音。
 */
export function fmtTime(ts) {
  if (!ts) return '';
  return new Date(ts * 1000).toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function fmtNum(n) {
  const v = Number(n || 0);
  return v >= 10000 ? (v / 10000).toFixed(1) + 'w' : String(v);
}

export function playChime() {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = 'sine';
    osc.frequency.value = 660;
    gain.gain.setValueAtTime(0.06, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.25);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.26);
  } catch (_) { /* ignore autoplay restrictions */ }
}

export function pushBrowserNotification(title, body, enabled) {
  if (!enabled || typeof Notification === 'undefined') return;
  if (Notification.permission === 'granted') {
    try {
      new Notification(title, { body });
    } catch (_) { /* ignore */ }
  }
}

export function relationLabel(rel) {
  return { dating: '恋爱推进', friend: '普通朋友', work: '工作/客户', family: '家人长辈' }[rel] || '恋爱推进';
}
