// Fleet control backend on Cloudflare Workers + one Durable Object.
// It replaced an always-on Render web service + Firebase state mirror (see README).
//
//   POST /fleet/state   {fleet, state}            agent pushes fleet state (every 30 s)
//   GET  /fleet/state?id=fleet1                    mobile app reads fleet state
//   POST /fleet/cmd     {fleet, group, cmd, ...}   mobile app sends a command ("fleet":"all" = every fleet)
//   GET  /fleet/commands?id=fleet1                 agent drains its command queue (HTTP transport)
//   POST /fleet/ping                               agent heartbeat
//
// Command transport: if FB_SA + FB_DB_URL are configured, commands are pushed to
// Firebase RTDB at {fleet}/commands (agent listens there); otherwise they are queued
// in the Durable Object and the agent polls /fleet/commands.
//
// Env:  FLEET_IDS  (var)     comma-separated fleet ids, e.g. "fleet1,fleet2"
//       API_TOKEN  (secret)  optional bearer token required on every /fleet/* call
//       FB_SA      (secret)  optional Firebase service-account JSON
//       FB_DB_URL  (var)     optional https://<project>-default-rtdb.firebaseio.com

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET,POST,OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type, Authorization',
};
const json = (v, status = 200) =>
  new Response(JSON.stringify(v), { status, headers: { 'Content-Type': 'application/json', ...CORS } });
const fleetIds = (env) => (env.FLEET_IDS || 'fleet1,fleet2').split(',').map((s) => s.trim()).filter(Boolean);
const useFirebase = (env) => Boolean(env.FB_SA && env.FB_DB_URL);
const MAX_QUEUE = 100;

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    const path = url.pathname.replace(/\/{2,}/g, '/');
    if (req.method === 'OPTIONS') return new Response(null, { headers: CORS });
    if (path === '/' || path === '/health') return new Response('Fleet Server OK', { headers: CORS });

    if (env.API_TOKEN && req.headers.get('Authorization') !== `Bearer ${env.API_TOKEN}`) {
      return json({ ok: false, error: 'unauthorized' }, 401);
    }
    const known = fleetIds(env);
    const hub = () => env.HUB.get(env.HUB.idFromName('main'));

    if (path === '/fleet/ping') return json({ ok: true });

    if (path === '/fleet/cmd' && req.method === 'POST') {
      let b;
      try { b = await req.json(); } catch (e) { return json({ ok: false, error: 'bad json' }, 400); }
      const { fleet, ...rest } = b || {};
      if (!rest.cmd) return json({ ok: false, error: 'no cmd' }, 400);
      const command = { ...rest, ts: rest.ts || Date.now() };
      const targets = fleet === 'all' ? known : [fleet];
      if (!targets.every((f) => known.includes(f))) return json({ ok: false, error: 'bad fleet' }, 400);
      try {
        if (useFirebase(env)) {
          for (const f of targets) await fbPush(env, `${f}/commands`, command);
        } else {
          const r = await hub().fetch('https://hub/enqueue', {
            method: 'POST', body: JSON.stringify({ targets, command }),
          });
          if (!r.ok) return r;
        }
        return json({ ok: true });
      } catch (e) {
        return json({ ok: false, error: String(e.message || e) }, 500);
      }
    }

    if (path === '/fleet/commands' && req.method === 'GET') {
      const id = url.searchParams.get('id');
      if (!known.includes(id)) return json({ ok: false, error: 'bad fleet' }, 400);
      return hub().fetch(`https://hub/drain?id=${encodeURIComponent(id)}`);
    }

    if (path === '/fleet/state') {
      if (req.method === 'GET' && !known.includes(url.searchParams.get('id'))) {
        return json({ ok: false, error: 'bad fleet' }, 400);
      }
      if (req.method === 'POST') {
        let b;
        try { b = await req.json(); } catch (e) { return json({ ok: false, error: 'bad json' }, 400); }
        if (!known.includes(b && b.fleet)) return json({ ok: false, error: 'bad fleet' }, 400);
        return hub().fetch('https://hub/state', { method: 'POST', body: JSON.stringify(b) });
      }
      return hub().fetch(`https://hub/state?id=${encodeURIComponent(url.searchParams.get('id'))}`);
    }

    return json({ error: 'not found' }, 404);
  },
};

// ---- Durable Object: the single source of truth for fleet state + command queues ----
// One instance worldwide; state lives in memory and is persisted to DO storage,
// so reads are served without touching any external database.
export class FleetHub {
  constructor(state) {
    this.state = state;
    this.mem = null;
  }

  async load() {
    if (!this.mem) this.mem = (await this.state.storage.get('fleets')) || {};
    return this.mem;
  }

  async fetch(req) {
    const url = new URL(req.url);

    if (url.pathname === '/state') {
      const fleets = await this.load();
      if (req.method === 'GET') return json(fleets[url.searchParams.get('id')] || null);
      const b = await req.json();
      fleets[b.fleet] = b.state ?? null;
      await this.state.storage.put('fleets', fleets);
      return json({ ok: true });
    }

    if (url.pathname === '/enqueue') {
      const { targets, command } = await req.json();
      for (const f of targets) {
        const key = `q:${f}`;
        const q = (await this.state.storage.get(key)) || [];
        q.push(command);
        await this.state.storage.put(key, q.slice(-MAX_QUEUE));
      }
      return json({ ok: true });
    }

    if (url.pathname === '/drain') {
      const key = `q:${url.searchParams.get('id')}`;
      const q = (await this.state.storage.get(key)) || [];
      if (q.length) await this.state.storage.delete(key);
      return json({ ok: true, commands: q });
    }

    return json({ error: 'not found' }, 404);
  }
}

// ---- Firebase Realtime Database: write a command with a service account (OAuth2 JWT RS256) ----
let tok = { v: '', exp: 0 };

async function fbToken(env) {
  if (tok.v && Date.now() < tok.exp) return tok.v;
  const sa = JSON.parse(env.FB_SA);
  const now = Math.floor(Date.now() / 1000);
  const b64u = (s) => btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  const head = b64u(JSON.stringify({ alg: 'RS256', typ: 'JWT' }));
  const claim = b64u(JSON.stringify({
    iss: sa.client_email,
    scope: 'https://www.googleapis.com/auth/firebase.database https://www.googleapis.com/auth/userinfo.email',
    aud: 'https://oauth2.googleapis.com/token',
    iat: now,
    exp: now + 3600,
  }));
  const pem = sa.private_key.replace(/-----[^-]+-----/g, '').replace(/\s+/g, '');
  const der = Uint8Array.from(atob(pem), (c) => c.charCodeAt(0));
  const key = await crypto.subtle.importKey('pkcs8', der, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['sign']);
  const sig = new Uint8Array(await crypto.subtle.sign('RSASSA-PKCS1-v1_5', key, new TextEncoder().encode(`${head}.${claim}`)));
  const jwt = `${head}.${claim}.${b64u(String.fromCharCode(...sig))}`;
  const r = await fetch('https://oauth2.googleapis.com/token', {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: `grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer&assertion=${jwt}`,
  });
  const d = await r.json();
  if (!d.access_token) throw new Error('firebase auth: ' + JSON.stringify(d).slice(0, 200));
  tok = { v: d.access_token, exp: Date.now() + 50 * 60e3 };
  return tok.v;
}

async function fbPush(env, path, value) {
  const t = await fbToken(env);
  const base = env.FB_DB_URL.replace(/\/+$/, '');
  const r = await fetch(`${base}/${path}.json`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${t}`, 'Content-Type': 'application/json' },
    body: JSON.stringify(value),
  });
  if (!r.ok) throw new Error('firebase ' + r.status + ' ' + (await r.text()).slice(0, 150));
}
