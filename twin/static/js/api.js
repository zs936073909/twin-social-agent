/**
 * Twin 统一 HTTP API 客户端（ES Module，零构建运行时）。
 * 仅使用 X-Twin-Token 请求头鉴权；支持 AbortSignal 与 Blob 下载。
 */
export function createApiClient(getToken) {
  function authHeaders(extra = {}) {
    const h = { 'Content-Type': 'application/json', ...extra };
    const tok = getToken();
    if (tok) h['X-Twin-Token'] = tok;
    return h;
  }

  async function request(path, body, opts = {}) {
    const isPost = body !== undefined;
    const init = {
      method: isPost ? 'POST' : 'GET',
      headers: authHeaders(opts.headers || {}),
      cache: 'no-store',
    };
    if (isPost) init.body = JSON.stringify(body);
    if (opts.keepalive) init.keepalive = true;
    if (opts.signal) init.signal = opts.signal;

    let r;
    try {
      r = await fetch(path, init);
    } catch (e) {
      if (e && e.name === 'AbortError') throw e;
      throw new Error('网络请求失败：' + ((e && e.message) || e));
    }

    if (!r.ok) {
      let detail = '';
      let parsed = null;
      try {
        const t = await r.text();
        if (t) {
          try {
            parsed = JSON.parse(t);
            detail = parsed.error || parsed.message || '';
          } catch (_) {
            detail = t.slice(0, 180);
          }
        }
      } catch (_) { /* ignore body read failure */ }
      if ((r.status === 401 || r.status === 403) && !detail) {
        detail = '鉴权失败（X-Twin-Token 无效或已过期）';
      }
      const err = new Error('HTTP ' + r.status + (detail ? ' · ' + detail : ''));
      err.status = r.status;
      err.code = (parsed && parsed.code) || '';
      err.data = parsed;
      throw err;
    }

    const txt = await r.text();
    if (!txt) return {};
    try {
      return JSON.parse(txt);
    } catch (_) {
      throw new Error('响应不是合法 JSON：' + txt.slice(0, 120));
    }
  }

  async function downloadBlob(path) {
    const r = await fetch(path, {
      method: 'GET',
      headers: authHeaders({ Accept: '*/*' }),
      cache: 'no-store',
    });
    if (!r.ok) throw new Error('下载失败：HTTP ' + r.status);
    const cd = r.headers.get('Content-Disposition') || '';
    const m = cd.match(/filename="?([^";]+)"?/i);
    return { blob: await r.blob(), filename: m ? m[1] : 'twin_backup.zip' };
  }

  return { authHeaders, request, downloadBlob };
}
